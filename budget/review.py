import hashlib
import json
import re
import time
from email.message import EmailMessage

import httpx

from . import access, rules
from .integrations.http import segment
from .log import context, log, ref, traced_rows
from .models import Outcome, State
from .store import sign
from .templates import render_review


class Reviews:
    def __init__(self, store, api, key):
        self.store = store
        self.api = api
        self.key = key
        self.live = api.live
        self.env = api.env

    def message_id(self, identifier):
        domain = self.env["PUBLIC_URL"].split("/")[2].split(":")[0]
        mid = (
            hashlib.sha256((str(self.live) + identifier).encode()).hexdigest()
            + "@"
            + domain
        )
        return mid

    def sent_copy(self, identifier):
        mid = self.message_id(identifier)
        found = next(iter(self.api.search("in:sent rfc822msgid:" + mid)), None)
        if found:
            return self.api.gmail(
                "messages/" + segment(found), params={"format": "minimal"}
            )
        return None

    def message(self, identifier, subject, content):
        msg = EmailMessage()
        msg["To"] = self.env["REVIEW_TO"]
        msg["Subject"] = ("" if self.live else "[DRY RUN] ") + re.sub(
            r"[\r\n]+", " ", subject
        )[:180]
        mid = self.message_id(identifier)
        msg["Message-ID"] = "<" + mid + ">"
        msg.set_content(content, subtype="html")
        return self.sent_copy(identifier) or self.api.send_review(msg)

    def recover_notice(self, row):
        """Reconcile a lost Gmail response before replacing an expiring link."""
        outstanding = self.store.run(
            "select * from notice where item=? and sent is null order by id desc limit 1",
            (row["id"],),
        )
        if not outstanding:
            return
        old = outstanding[0]
        found = self.sent_copy(old["nonce"])
        if found:
            self.store.sent(old["id"], found)
        elif old["created"] < time.time() - 60:
            self.store.run(
                "delete from notice where id=? and sent is null", (old["id"],)
            )
            self.store.run("delete from recipient where nonce=?", (old["nonce"],))

    def evidence(self, row, t):
        if row["evidence"]:
            return row["evidence"]
        history = []
        try:
            if t["account"]:
                history = self.api.lookup(
                    t["account"],
                    rules.shift(t["date"], -365),
                    rules.shift(t["date"], 1),
                )
        except (ValueError, TypeError, httpx.HTTPError):
            log("history_unavailable", item=row["id"])
        value = rules.recommend(t, history, self.store.history(row))
        self.store.save_evidence(row["id"], value)
        return value

    def send(self, row):
        item = row["id"]
        self.recover_notice(row)
        t = json.loads(row["payload"])
        # Only suppress a review when the original Gmail row is independently verified.
        if t.get("account") and t.get("date") and t.get("amount_cents"):
            try:
                ledger = self.api.lookup(
                    t["account"], rules.shift(t["date"], -3), rules.shift(t["date"], 3)
                )
                exact = rules.exact_rows(t, ledger)
                if (
                    len(exact) == 1
                    and exact[0].get("date") == t["date"]
                    and not row["reason"]
                    and rules.verified_source(t, row["mid"], exact[0])
                    and rules.match(t, row["mid"], ledger, {"payees": []}, True)[0]
                    == "matched"
                ):
                    if not self.live:
                        self.store.predict(
                            dict(row, t=t), "review", t.get("review_reason")
                        )
                    self.store.transition(
                        row,
                        State.VERIFIED if self.live else State.DONE,
                        "Verified posting before review",
                        Outcome.DUPLICATE,
                    )
                    return
            except (ValueError, TypeError, httpx.HTTPError):
                log("review_lookup_unavailable", item=item)
        if self.live and not row["reminder"]:
            self.api.modify(row["mid"], ["review"], ["queued", "processing"])
        notice = self.store.notice(item, self.env["REVIEW_TO"])
        if not notice:
            return
        t["link_days"] = self.store.limits.review_days
        reason = row["reason"] or t.get("review_reason") or t.get("message")
        title, content = render_review(
            row,
            t,
            reason,
            self.evidence(row, t),
            notice["nonce"],
            self.key,
            self.env["PUBLIC_URL"],
            self.live,
        )
        if not self.store.pending(item):
            return
        edit = access.issue(self.store, "edit", item)
        if edit:
            origin = self.env["PUBLIC_URL"].rstrip("/")
            content += f'<p><a href="{origin}/access#{edit}">Edit &amp; Approve</a></p>'
        sent = self.message(notice["nonce"], title, content)
        self.store.sent(notice["id"], sent)
        self.store.event(
            item,
            "reminder sent" if row["reminder"] else "review requested",
            str(reason),
        )

    def cleanup_receipt_links(self):
        # Exchange atomically swaps the link deadline for the sliding session deadline.
        rows = self.store.run(
            """select m.hash,m.message from receipt_mail m
            left join receipt_session r on r.id=m.session
            where case when m.session is null then m.expires else coalesce(r.expires,0) end<=?""",
            (time.time(),),
        )
        for row in rows:
            try:
                key = row["hash"]
                mid = row["message"]
                if not mid:
                    # Gmail may have accepted the message before the send response was lost.
                    sent = self.sent_copy(key)
                    mid = sent["id"] if sent else None
                result = self.api.trash_receipt_link(mid, key) if mid else "not_sent"
                self.store.run("delete from receipt_mail where hash=?", (key,))
                log("receipt_link_cleaned", result=result)
            except Exception as exc:
                log("receipt_link_cleanup_failed", error=type(exc).__name__)

    def cleanup(self):
        self.cleanup_receipt_links()
        # A decision can arrive after Gmail accepts the send but before we save its ID.
        for item in self.store.run("""select distinct i.id from item i join notice n on n.item=i.id
            where n.sent is null and i.state in ('verified','completed')"""):
            try:
                self.recover_notice(item)
            except Exception as exc:
                log("notice_recovery_failed", item=item["id"], error=type(exc).__name__)
        for row in traced_rows(self.store.outstanding_notices(), "cleanup"):
            try:
                if self.live:
                    self.api.trash_message(row["message"])
                    result = "cleaned"
                else:
                    result = self.api.trash_dry_review(
                        row["message"],
                        row["mid"],
                        sign(self.key, row["nonce"], "approved"),
                        sign(self.key, row["nonce"], "ignored"),
                    )
                self.store.notice_clean(row["notice"])
                log("review_message_cleaned", notice=row["notice"], result=result)
            except Exception as exc:
                if self.live:
                    self.store.cleanup_error(row["mid"], type(exc).__name__)
                log(
                    "notice_cleanup_failed",
                    notice=row["notice"],
                    error=type(exc).__name__,
                    status=exc.response.status_code
                    if isinstance(exc, httpx.HTTPStatusError)
                    else None,
                )
        if not self.live:
            return
        for source in self.store.sources_to_clean():
            mid = source["mid"]
            with context(mail_ref=ref(mid), stage="cleanup"):
                try:
                    self.api.modify(
                        mid,
                        ["processed"],
                        ["review", "queued", "processing"],
                        cleanup=True,
                    )
                    self.api.trash_message(mid)
                    self.store.complete(mid)
                except Exception as exc:
                    self.store.cleanup_error(mid, type(exc).__name__)
                    log("source_cleanup_failed", error=type(exc).__name__)
