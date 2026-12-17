import hashlib
import html
import json
import re
import time
from collections import defaultdict
from datetime import datetime
from email.message import EmailMessage
from itertools import groupby

import httpx

from . import rules
from .clients import CONTRACT, segment
from .log import log
from .store import sign


def error_name(exc):
    return type(exc).__name__ + (
        "-" + str(exc.response.status_code)
        if isinstance(exc, httpx.HTTPStatusError)
        else ""
    )


def body(group):
    txs = []
    for row in group:
        t = row["t"]
        notes = f"Gmail message ID: {row['mid']}; Gmail thread ID: {row['thread']}; transaction index: {t['index']}"
        if t.get("auto_clear_on"):
            notes += "; Auto clear on: " + t["auto_clear_on"]
        tx = dict(
            account=t["account"],
            date=t["date"],
            amount=t["amount_cents"],
            payee_name=t["merchant"],
            imported_id=t["imported_id"],
            notes=notes,
            cleared=t.get("import_cleared", True),
        )
        if t.get("category"):
            tx["category"] = t["category"]
        txs.append(tx)
    return dict(
        transactions=txs,
        defaultCleared=all(x["cleared"] for x in txs),
        dryRun=False,
        reimportDeleted=False,
        payeeNameNormalization="original",
    )


def summary(t):
    amount = t["amount_cents"]
    return f"{t['date']} · {t['merchant']} · " + (
        f"${amount / 100:,.2f}" if amount is not None else "unknown amount"
    )


class Service:
    def __init__(self, store, api, key):
        self.store = store
        self.sql = store.run
        self.api = api
        self.live = api.live
        self.key = key
        self.env = api.env

    def event(self, item, event, detail=None):
        self.sql(
            "insert into audit(item,stamp,event,detail) values(?,?,?,?)",
            (item, time.time(), event, detail),
        )
        log(event, item=item)

    def fail(self, row, e):
        name = error_name(e)
        self.sql("update item set error=? where id=?", (name, row["id"]))
        self.event(row["id"], "retry needed", name)
        log("item_failure", item=row["id"], error=name)

    def discover(self):
        for query in CONTRACT["queries"]:
            try:
                for mid in list(self.api.search(query)):
                    self.sql("insert or ignore into mail(mid) values(?)", (mid,))
            except Exception as e:
                log("discovery_failure", error=error_name(e))
        if self.live:
            for row in self.sql("select mid from mail where state='queued'"):
                try:
                    self.api.modify(row["mid"], ["queued"])
                except Exception as e:
                    log("queue_label_failure", error=error_name(e))

    def ingest(self):
        for mid in self.api.search(CONTRACT["queued"] + " label:activebudget/queued"):
            self.sql("insert or ignore into mail(mid) values(?)", (mid,))
        for row in self.sql(
            "select mid from mail where state='queued' order by created"
        ):
            mid = row["mid"]
            try:
                if self.live:
                    self.api.modify(mid, ["processing"])
                mail = self.api.read(mid)
                refs = self.api.references()
                output = self.api.extract(mail, refs)
                rows = rules.prepare(mail, output, refs)
                self.store.save(mail, rows)
            except Exception as e:
                self.sql("update mail set error=? where mid=?", (error_name(e), mid))
                log("ingest_failure", error=error_name(e))
                if self.live:
                    try:
                        self.api.modify(mid, ["queued"], ["processing"])
                    except Exception as retry:
                        log("requeue_failure", error=error_name(retry))
        self.process(False)

    def predict(self, row, verdict, detail):
        self.sql(
            "insert or ignore into prediction values(?,?,?,?,?)",
            (
                row["id"],
                time.time(),
                row["t"]["review_classification"],
                verdict,
                detail,
            ),
        )
        log("prediction", item=row["id"], verdict=verdict)

    def process(self, decisions=True):
        if decisions and not self.live:
            return
        states = (
            ("approved", "ignored") if decisions else ("ready", "skipped", "pending")
        )
        placeholders = ",".join("?" for _ in states)
        rows = self.sql(
            f"""select i.*,m.thread from item i join mail m using(mid)
             where i.state in ({placeholders}) order by m.created,i.mid,i.idx""",
            states,
        )
        # Finish writes for one email before checking the next alert for duplicates.
        for _, batch in groupby(rows, key=lambda row: row["mid"]):
            self.process_mail(batch)
        self.notify(initial=True)
        if self.live:
            self.cleanup()

    def process_mail(self, rows):
        groups = defaultdict(list)
        refs = None
        for row in rows:
            try:
                t = row["t"] = json.loads(row["payload"])
                state = row["state"]
                if state in ("skipped", "pending", "ignored"):
                    if not self.live and not self.sql(
                        "select 1 from prediction where item=?", (row["id"],)
                    ):
                        self.predict(
                            row,
                            {
                                "skipped": "defer",
                                "pending": "review",
                            }[state],
                            t.get("review_reason"),
                        )
                    if state != "pending":
                        self.store.transition(
                            row, "resolved" if self.live else "simulated", state
                        )
                    continue
                approved = state == "approved"
                if approved:
                    self.api.read(row["mid"])
                refs = refs or self.api.references()
                if not rules.valid(t, refs):
                    raise ValueError("Invalid approved transaction")
                if t["category"] not in {c["id"] for c in refs["categories"]}:
                    t["category"] = None
                try:
                    existing = self.api.lookup(
                        t["account"],
                        rules.shift(t["date"], -3),
                        rules.shift(t["date"], 3),
                    )
                except (httpx.HTTPError, ValueError):
                    if approved:
                        raise
                    verdict, detail = "review", "Existing transaction lookup failed"
                else:
                    verdict, detail = rules.match(
                        t, row["mid"], existing, refs, approved
                    )
                if not self.live:
                    self.predict(row, verdict, detail)
                if verdict == "review":
                    if approved:
                        raise ValueError("Unresolved collision")
                    self.store.transition(row, "pending", detail)
                elif not self.live:
                    self.store.transition(row, "simulated", verdict)
                elif verdict == "matched":
                    self.store.transition(
                        row, "resolved", "Matched existing transaction " + detail
                    )
                else:
                    groups[t["account"]].append(row)
            except Exception as e:
                self.fail(row, e)
        for account, group in groups.items():
            try:
                self.import_group(account, group)
            except Exception as e:
                for row in group:
                    self.fail(row, e)

    def import_group(self, account, group):
        path = "/accounts/" + segment(account) + "/transactions/import"
        for attempt in range(1, 4):
            if not group:
                return
            for r in group:
                self.event(r["id"], "import requested", str(attempt))
            try:
                result = self.api.actual(path, "POST", json=body(group)) or {}
            except (httpx.HTTPError, ValueError):
                result = {}
            dates = [r["t"]["date"] for r in group]
            saved = self.api.lookup(account, min(dates), max(dates))
            missing = []
            for row in group:
                t = row["t"]
                hits = [
                    x
                    for x in saved
                    if x.get("imported_id") == t["imported_id"]
                    and x.get("account") == account
                    and x.get("date") == t["date"]
                    and x.get("amount") == t["amount_cents"]
                    and not x.get("tombstone")
                    and not x.get("error")
                ]
                if len(hits) == 1:
                    tid = hits[0]["id"]
                    kind = (
                        "created"
                        if tid in (result.get("added") or [])
                        else "updated"
                        if tid in (result.get("updated") or [])
                        else "found"
                    )
                    self.store.transition(
                        row, "resolved", f"Verified {kind} transaction {tid}"
                    )
                elif hits:
                    if row["decision"]:
                        self.fail(row, ValueError("Multiple verification matches"))
                    else:
                        self.store.transition(
                            row, "pending", "Multiple verification matches"
                        )
                else:
                    missing.append(row)
            group[:] = missing
        for row in group:
            if row["decision"]:
                self.fail(row, ValueError("Approved import unverified"))
            else:
                self.store.transition(
                    row, "pending", "Import unverified after three attempts"
                )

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

    def notify(self, initial=False):
        for row in self.sql("select * from item where state='pending'"):
            try:
                item = row["id"]
                reminder = bool(
                    self.sql(
                        "select 1 from notice where item=? and sent is not null",
                        (item,),
                    )
                )
                if initial and reminder:
                    continue
                if self.live and not reminder:
                    self.api.modify(row["mid"], ["review"], ["queued", "processing"])
                notice = self.store.notice(item)
                if not notice:
                    continue
                t = json.loads(row["payload"])
                reason = self.sql(
                    "select detail from audit where item=? and event='pending' order by id desc limit 1",
                    (item,),
                )
                reason = (
                    reason[0]["detail"]
                    if reason
                    else t.get("review_reason") or t.get("message")
                )
                evidence = row["evidence"]
                if not evidence:
                    history = []
                    try:
                        if t["account"]:
                            history = self.api.lookup(
                                t["account"],
                                rules.shift(t["date"], -365),
                                rules.shift(t["date"], 1),
                            )
                    except (ValueError, TypeError, httpx.HTTPError):
                        log("history_unavailable", item=item)
                    past = self.sql(
                        """select decision from item where account=? and merchant=? and state in ('approved','ignored') and decision is not null""",
                        (row["account"], row["merchant"]),
                    )
                    evidence = rules.recommend(
                        t, history, [x["decision"] for x in past]
                    )
                    self.sql("update item set evidence=? where id=?", (evidence, item))
                title = (
                    ("Reminder: " if reminder else "")
                    + f"Review Active Budget transaction: {row['merchant']} {t['amount_cents']} [{item:012d}]"
                )
                content = (
                    ""
                    if self.live
                    else "<b>Dry run. Your decision is recorded only in the simulation.</b>"
                )
                if not reminder:
                    content += f"<p>Assistant recommendation (history-based): {html.escape(evidence)}</p>"
                else:
                    content += "<p>This is a reminder for a bank alert transaction still waiting for your review.</p>"
                content += f"<p>Reason: {html.escape(str(reason))}</p><pre>{html.escape(summary(t))} {html.escape(t['imported_id'])}</pre>"
                for action, label, color in [
                    ("approved", "Approve", "#166534"),
                    ("ignored", "Deny", "#991b1b"),
                ]:
                    token = sign(self.key, notice["nonce"], action)
                    url = (
                        self.env["PUBLIC_URL"].rstrip("/")
                        + "/webhook/activebudget-review-confirm?token="
                        + token
                        + "&amp;decision="
                        + action
                    )
                    content += f'<a href="{url}" style="display:inline-block;background:{color};padding:12px;color:white">{label}</a> '
                if not self.sql(
                    "select 1 from item where id=? and state='pending'", (item,)
                ):
                    continue
                sent = self.message(
                    notice["nonce"],
                    title,
                    content + "<p>One click records this decision.</p>",
                )
                self.sql(
                    "update notice set sent=?,mid=?,thread=? where id=?",
                    (time.time(), sent["id"], sent["threadId"], notice["id"]),
                )
                self.event(
                    item,
                    "reminder sent" if reminder else "review requested",
                    str(reason),
                )
            except Exception as e:
                self.fail(row, e)

    def cleanup(self):
        for row in self.sql(
            "select i.*,m.thread from item i join mail m using(mid) where i.state='resolved'"
        ):
            try:
                if row["decision"] or not self.sql(
                    "select 1 from item where mid=? and state in ('pending','approved','ignored','ready')",
                    (row["mid"],),
                ):
                    self.api.modify(
                        row["mid"],
                        ["processed"],
                        ["review"] if row["decision"] else ["queued", "processing"],
                        cleanup=True,
                    )
                    self.api.trash_thread(row["thread"])
                if row["decision"]:
                    notices = self.sql(
                        "select thread from notice where item=? and sent is not null order by id desc limit 1",
                        (row["id"],),
                    )
                    if notices and notices[0]["thread"]:
                        self.api.trash_thread(notices[0]["thread"])
                self.store.transition(row, "done")
                log("completed", item=row["id"])
            except Exception as e:
                self.fail(row, e)

    def clear(self):
        today = datetime.now(rules.ZONE).date().isoformat()
        for acc in self.api.actual("/accounts"):
            if acc.get("closed"):
                continue
            try:
                for x in self.api.lookup(acc["id"], rules.shift(today, -45), today):
                    if rules.due(x, today):
                        if self.live:
                            self.api.actual(
                                "/transactions/" + segment(x["id"]),
                                "PATCH",
                                json={"cleared": True},
                            )
                        log("cleared" if self.live else "would_clear")
            except Exception as e:
                log("clear_failure", error=error_name(e))
