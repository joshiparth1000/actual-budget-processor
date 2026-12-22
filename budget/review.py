import hashlib
import json
import re
from email.message import EmailMessage

import httpx

from . import access, rules
from .integrations.http import segment
from .log import context, log, ref, traced_rows
from .store import sign
from .templates import render_review


class Reviews:
    def __init__(self, store, api, key):
        self.store = store
        self.api = api
        self.key = key
        self.live = api.live
        self.env = api.env

    def message(self, identifier, subject, content):
        msg = EmailMessage()
        msg["To"] = self.env["REVIEW_TO"]
        msg["Subject"] = ("" if self.live else "[DRY RUN] ") + re.sub(
            r"[\r\n]+", " ", subject
        )[:180]
        domain = self.env["PUBLIC_URL"].split("/")[2].split(":")[0]
        mid = (
            hashlib.sha256((str(self.live) + identifier).encode()).hexdigest()
            + "@"
            + domain
        )
        msg["Message-ID"] = "<" + mid + ">"
        msg.set_content(content, subtype="html")
        found = next(iter(self.api.search("in:sent rfc822msgid:" + mid)), None)
        return (
            self.api.gmail("messages/" + segment(found), params={"format": "minimal"})
            if found
            else self.api.send_review(msg)
        )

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
        if self.live and not row["reminder"]:
            self.api.modify(row["mid"], ["review"], ["queued", "processing"])
        notice = self.store.notice(item, self.env["REVIEW_TO"])
        if not notice:
            return
        t = json.loads(row["payload"])
        t["statement_enabled"] = True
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

    def cleanup(self):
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
