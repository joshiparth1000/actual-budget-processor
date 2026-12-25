"""Durable recommendations. All mutations run on the sole financial writer."""

import hmac
import json
import time
from contextlib import closing
from datetime import date, datetime
from html import escape

from .integrations.http import segment
from .log import log
from .patterns import digest
from .recurring import advance, overlaps
from .rules import ZONE, norm, protected, shift
from .statement_matching import ledger_rows, matches, target_version
from .statement_parser import WINDOW_DAYS, Line

CHOICES = {
    "schedule": {
        "create": "Create schedule",
        "keep": "Ignore",
        "later": "Remind later",
    },
    "missing": {"add": "Import", "keep": "Keep Actual", "later": "Defer"},
    "correction": {
        "correct": "Update amount",
        "different": "Different transactions",
        "keep": "Keep Actual",
        "later": "Defer",
    },
    "investigate": {"keep": "Reviewed", "later": "Defer"},
    "exception": {},
}
TITLES = {
    "schedule": "Recurring transaction recommendations",
    "exception": "Recurring transaction exceptions",
    "statement": "Statement discrepancies",
}


def review_choices(kind, payload, inline):
    choices = CHOICES[kind]
    if not inline:
        return choices
    choices = {**choices, "later": "Defer for 7 days", "discard": "Discard from review"}
    if kind == "investigate" and payload.get("alias_payee"):
        choices = {"alias": "Same merchant · remember", **choices}
    return choices


def offer(store, key, kind, payload):
    store.run(
        "insert or ignore into proposal(id,kind,payload) values(?,?,?)",
        (key, kind, json.dumps(payload)),
    )


def signed(s, row, action):
    text = f"{row['id']}.{action}.{row['version']}"
    bound = f"{s.store.mode}/{s.api.env['REVIEW_TO']}/{text}"
    return text + "." + hmac.digest(s.key, bound.encode(), "sha256").hex()


def decide(s, token, action):
    if len(token) > 256 or not token.isascii():
        return False
    key = token.split(".")[0]
    now = time.time()
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        row = db.execute(
            "select * from proposal where id=? and state='pending' and due<=? and issued>?",
            (key, now, now - s.store.limits.review_days * 86400),
        ).fetchone()
        if (
            not row
            or action not in CHOICES.get(row["kind"], {})
            or not hmac.compare_digest(signed(s, row, action), token)
        ):
            return False
        record(db, row, action, now)
    log("proposal_decided", kind=row["kind"], action=action)
    return True


def record(db, row, action, now):
    state = {
        "different": "ignored",
        "alias": "ignored",
        "keep": "ignored",
        "later": row["state"],
    }.get(action, "queued")
    db.execute(
        """update proposal set state=?,due=?,version=version+1,issued=null,decision=?,decided=?,
        attempts=case when ?='create' then 0 else attempts end,payload=case when state='inline' then json_set(payload,'$.inline',1) else payload end where id=?""",
        (
            state,
            now + 604800 if action == "later" else now,
            action,
            now,
            action,
            row["id"],
        ),
    )


def reserve_delivery(s, group):
    """Publish the exact versions and their retry record before any mail I/O."""
    now = time.time()
    cutoff = now - s.store.limits.review_days * 86400
    kinds = (
        ["missing", "correction", "investigate"] if group == "statement" else [group]
    )
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        previous = db.execute(
            "select * from digest_delivery where kind=?", (group,)
        ).fetchone()
        if previous:
            return dict(previous)
        if group == "schedule":
            db.execute(
                """update proposal set state='expired' where state='pending' and kind='schedule'
              and issued<=? and not exists(select 1 from review_form f, json_each(f.members) m
              where json_extract(m.value,'$[0]')=proposal.id and json_extract(m.value,'$[1]')=proposal.version)""",
                (cutoff,),
            )
        rows = db.execute(
            """select * from proposal where state='pending' and due<=? and
            (issued is null or (kind!='schedule' and issued<=?)) and kind in (select value from json_each(?)) order by id limit 100""",
            (now, cutoff, json.dumps(kinds)),
        ).fetchall()
        if not rows:
            return None
        members = json.dumps(
            [
                [r["id"], r["version"] + int(r["issued"] is not None), r["kind"]]
                for r in rows
            ]
        )
        key = digest(group + members)
        db.executemany(
            "update proposal set version=?,issued=? where id=?",
            [(version, now, i) for i, version, _ in json.loads(members)],
        )
        if len(rows) > 1 and group != "exception":
            db.execute(
                "insert into review_form(id,members,expires) values(?,?,?)",
                (key, members, now + 86400),
            )
        return dict(
            db.execute(
                "insert into digest_delivery values(?,?,?,?) returning *",
                (key, group, members, now),
            ).fetchone()
        )


def deliver(s):
    from . import forms

    forms.expire(s)
    for group, title in TITLES.items():
        job = reserve_delivery(s, group)
        if not job:
            continue
        key = job["id"]
        members = json.loads(job["members"])
        with closing(s.store.connect()) as db:
            ready = list(forms.pending(db, job["members"]).values())
        grouped = len(members) > 1 and group != "exception"
        if len(ready) != len(members):
            # A decision proves delivery even if the sender crashed before acknowledgement.
            s.store.run("delete from digest_delivery where id=?", (key,))
            continue
        if grouped:
            forms.send(s, group, ready, key)
        else:
            identifier = digest(str([(i, v) for i, v, _ in members]))
            if (
                job["created"] <= time.time() - s.store.limits.review_days * 86400
                and not s.reviews.sent_copy(identifier)
            ):
                with closing(s.store.connect()) as db, db:
                    db.executemany(
                        "update proposal set issued=null,version=version+1 where id=? and version=? and state='pending'",
                        [(i, v) for i, v, _ in members],
                    )
                    db.execute("delete from digest_delivery where id=?", (key,))
                continue
            content = ["<p>Dry run. No changes to Actual.</p>" if not s.live else ""]
            for row in ready:
                content.append(
                    "<p>" + escape(json.loads(row["payload"])["label"]) + "</p>"
                )
                for action, label in CHOICES[row["kind"]].items():
                    url = (
                        s.api.env["PUBLIC_URL"].rstrip("/")
                        + "/webhook/activebudget-review-confirm?token="
                        + signed(s, row, action)
                        + "&amp;decision="
                        + action
                    )
                    content.append(f'<a href="{url}">{label}</a> ')
            s.reviews.message(identifier, title, "".join(content))
        with closing(s.store.connect()) as db, db:
            if group == "exception":
                db.executemany(
                    "update proposal set state='sent' where id=? and version=? and state='pending'",
                    [(i, v) for i, v, _ in members],
                )
            db.execute("delete from digest_delivery where id=?", (key,))
        log("digest_sent", kind=group, count=len(ready))


def apply_schedule(s, p):
    schedule = p["schedule"]
    current = s.api.actual("/schedules")
    if any(overlaps(schedule, x) for x in current):
        return "existing"
    rule = schedule["date"]
    start = date.fromisoformat(rule["start"])
    anchor = p.get("anchor", start.day)
    while start < datetime.now(ZONE).date():
        start = advance(start, rule["frequency"], rule["interval"], anchor)
    rule["start"] = start.isoformat()
    schedule["posts_transaction"] = False
    if not s.live:
        return "simulated"
    s.api.actual("/schedules", "POST", json={"schedule": schedule})
    if not any(
        x.get("name") == schedule["name"]
        and not x.get("posts_transaction")
        and overlaps(schedule, x)
        for x in s.api.actual("/schedules")
    ):
        raise RuntimeError("Unverified schedule")
    return "verified"


def apply_statement(s, kind, p):
    account = p["account"]
    when = p["date"]
    posted = p.get("posted") or when

    def lookup():
        return [
            x
            for x in s.api.lookup(
                account,
                shift(min(when, posted), -WINDOW_DAYS),
                shift(max(when, posted), WINDOW_DAYS),
            )
            if x.get("account") == account
            and not x.get("tombstone")
            and not x.get("error")
        ]

    line = Line(
        date.fromisoformat(when),
        p["amount"],
        p["merchant"],
        p["bank_id"],
        date.fromisoformat(posted),
    )
    ledger = ledger_rows(lookup())
    if kind == "correction":
        current = next((x for x in ledger if x.get("id") == p["target"]), None)
        if not current or protected(current):
            return "conflict"
        if current["amount"] == p["amount"]:
            return "existing"
        if target_version(current) != p.get("target_version"):
            return "conflict"
        if current["amount"] != p["before"] or current["amount"] * p["amount"] <= 0:
            return "conflict"
        if not line.near(date.fromisoformat(current["date"])):
            return "conflict"

    rejected = s.store.rejected_pairs() if kind == "correction" else set()
    status, target = next(matches([line], ledger, account=account, rejected=rejected))
    if status == "Matched":
        return (
            "conflict"
            if kind == "correction" and target.get("id") != p["target"]
            else "existing"
        )
    if kind == "correction":
        if status != "Amount differs" or target.get("id") != p["target"]:
            return "conflict"
        if not s.live:
            return "simulated"
        s.api.actual(
            "/transactions/" + segment(p["target"]),
            "PATCH",
            json={"transaction": {"amount": p["amount"]}},
        )
        key = "id"
        value = p["target"]
    else:
        key = "imported_id"
        value = p["bank_id"] or "statement:" + digest(json.dumps(line[:4], default=str))
        if status != "No match" or any(
            x.get("imported_id") == value or x.get("amount") == p["amount"]
            for x in ledger
        ):
            return "conflict"
        if not s.live:
            return "simulated"
        tx = dict(
            date=when,
            amount=p["amount"],
            payee_name=p["merchant"],
            imported_payee=p["merchant"],
            imported_id=value,
            cleared=True,
        )
        s.api.actual(
            "/accounts/" + segment(account) + "/transactions",
            "POST",
            json={"transaction": tx, "learnCategories": False, "runTransfers": False},
        )
    if (
        len(
            [
                x
                for x in lookup()
                if x.get(key) == value and x.get("amount") == p["amount"]
            ]
        )
        != 1
    ):
        raise RuntimeError("Unverified statement change")
    return "verified"


def process(s):
    failures = 0
    for row in s.store.run(
        "select * from proposal where state='queued' and due<=? order by decided limit 25",
        (time.time(),),
    ):
        p = json.loads(row["payload"])
        p.setdefault("label", "Review this failed recommendation")
        try:
            result = (
                apply_schedule(s, p)
                if row["kind"] == "schedule"
                else apply_statement(s, row["kind"], p)
            )
        except Exception as exc:
            failures += 1
            log("proposal_failed", kind=row["kind"], error=type(exc).__name__)
            if row["attempts"] + 1 >= s.store.limits.attempts:
                if row["kind"] == "schedule":
                    p.setdefault("original_label", p["label"])
                    p["label"] = (
                        p["original_label"]
                        + " · Creation could not be verified. Check Actual before retrying or choose Ignore."
                    )
                    s.store.run(
                        """update proposal set state='pending',issued=null,version=version+1,
                        payload=?,attempts=attempts+1 where id=?""",
                        (json.dumps(p), row["id"]),
                    )
                    continue
                p.pop("suggestion", None)
                p.pop("reason", None)
                p["label"] += " · Retries exhausted. Verify the result in Actual."
                s.store.run(
                    "update proposal set kind='investigate',state=case when json_extract(payload,'$.inline')=1 then 'inline' else 'pending' end,payload=?,issued=null,attempts=attempts+1 where id=?",
                    (json.dumps(p), row["id"]),
                )
                continue
            s.store.run(
                "update proposal set attempts=attempts+1,due=unixepoch()+min(3600,30*(1<<min(attempts,7))) where id=?",
                (row["id"],),
            )
            continue
        if row["kind"] == "correction" and result in (
            "verified",
            "simulated",
            "existing",
        ):
            s.store.run(
                """delete from exemption where scope in (select json_extract(payload,'$.scope') from item
            where account=? and merchant=? and json_extract(payload,'$.date') between ? and ?)""",
                (
                    p["account"],
                    norm(p["merchant"]),
                    shift(p["date"], -3),
                    shift(p["date"], 3),
                ),
            )
        if result == "conflict":
            p.pop("suggestion", None)
            p.pop("reason", None)
            p["label"] += (
                " · Actual changed or may contain a duplicate. Investigate manually."
            )
            s.store.run(
                "update proposal set kind='investigate',state=case when json_extract(payload,'$.inline')=1 then 'inline' else 'pending' end,payload=?,issued=null where id=?",
                (json.dumps(p), row["id"]),
            )
        else:
            s.store.run("update proposal set state=? where id=?", (result, row["id"]))
        log("proposal_processed", kind=row["kind"], outcome=result)
    if failures:
        # Per-proposal due times govern retries. Never delay unrelated approvals.
        log("proposal_retries_scheduled", count=failures)
