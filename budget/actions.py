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
from .rules import ZONE, norm, shift
from .statements import matches, protected

CHOICES = {
    "schedule": {
        "create": "Create schedule",
        "keep": "Ignore",
        "later": "Remind later",
    },
    "missing": {"add": "Import", "keep": "Keep Actual", "later": "Defer"},
    "correction": {
        "correct": "Approve correction",
        "keep": "Keep Actual",
        "later": "Defer",
    },
    "investigate": {"keep": "Reviewed", "later": "Defer"},
    "exception": {},
    "batch": {"bulk": "Approve eligible missing imports"},
}
TITLES = {
    "schedule": "Recurring transaction recommendations",
    "exception": "Recurring transaction exceptions",
    "statement": "Statement discrepancies",
}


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
            or action not in CHOICES[row["kind"]]
            or not hmac.compare_digest(signed(s, row, action), token)
        ):
            return False
        state = {"keep": "ignored", "later": "pending"}.get(action, "queued")
        if action == "bulk":
            state = "accepted"
            members = json.loads(row["payload"])["members"]
            for member, version in members:
                if not db.execute(
                    "select 1 from proposal where id=? and version=? and kind='missing' and state='pending' and issued>?",
                    (member, version, now - s.store.limits.review_days * 86400),
                ).fetchone():
                    return False
            for member, version in members:
                db.execute(
                    "update proposal set state='queued',decision='bulk',decided=?,version=version+1 where id=? and version=?",
                    (now, member, version),
                )
        db.execute(
            "update proposal set state=?,due=?,version=version+1,issued=null,decision=?,decided=? where id=?",
            (state, now + 604800 if action == "later" else now, action, now, key),
        )
    log("proposal_decided", kind=row["kind"], action=action)
    return True


def deliver(s):
    now = time.time()
    for group, title in TITLES.items():
        kinds = (
            ["missing", "correction", "investigate"]
            if group == "statement"
            else [group]
        )
        rows = s.store.run(
            """select * from proposal where state='pending' and due<=? and (issued is null or (kind!='schedule' and issued<=?)) and kind in (select value from json_each(?)) order by id limit 100""",
            (now, now - s.store.limits.review_days * 86400, json.dumps(kinds)),
        )
        if not rows:
            continue
        content = ["<p>Dry run. No changes to Actual.</p>" if not s.live else ""]
        identity = []
        eligible = []
        for row in rows:
            if row["issued"]:
                changed = s.store.run(
                    "update proposal set version=version+1,issued=null where id=? and state='pending' and version=? returning *",
                    (row["id"], row["version"]),
                )
                if not changed:
                    continue
                row = changed[0]
            identity.append((row["id"], row["version"]))
            payload = json.loads(row["payload"])
            bulk = row["kind"] == "missing" and payload.get("bank_id")
            if bulk:
                eligible.append((row["id"], row["version"]))
            content.append(
                "<p>"
                + escape(payload["label"])
                + (" · eligible for bulk import" if bulk else "")
                + "</p>"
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
        if len(eligible) > 1:
            key = digest("bulk/" + str(eligible))
            offer(s.store, key, "batch", dict(members=eligible))
            batch = s.store.run("select * from proposal where id=?", (key,))[0]
            identity.append((key, batch["version"]))
            url = (
                s.api.env["PUBLIC_URL"].rstrip("/")
                + "/webhook/activebudget-review-confirm?token="
                + signed(s, batch, "bulk")
                + "&amp;decision=bulk"
            )
            content.append(
                f'<p><a href="{url}">Approve {len(eligible)} eligible missing imports</a></p>'
            )
        if not identity:
            continue
        s.reviews.message(digest(str(identity)), title, "".join(content))
        with closing(s.store.connect()) as db, db:
            db.executemany(
                "update proposal set issued=?,state=case when kind='exception' then 'sent' else state end where id=? and version=? and state='pending'",
                [(now, *item) for item in identity],
            )
        log("digest_sent", kind=group, count=len(identity))


def apply_schedule(s, p):
    schedule = p["schedule"]
    current = s.api.actual("/schedules")
    if any(overlaps(schedule, x) for x in current):
        return "existing"
    rule = schedule["date"]
    start = date.fromisoformat(rule["start"])
    while start < datetime.now(ZONE).date():
        start = advance(start, rule["frequency"], rule["interval"])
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

    def lookup():
        return [
            x
            for x in s.api.lookup(account, shift(when, -3), shift(when, 3))
            if x.get("account") == account
            and not x.get("tombstone")
            and not x.get("error")
        ]

    ledger = lookup()
    line = (date.fromisoformat(when), p["amount"], p["merchant"], p["bank_id"])
    status, target = next(matches([line], ledger))
    if status == "Matched":
        return (
            "conflict"
            if kind == "correction" and target.get("id") != p["target"]
            else "existing"
        )
    if kind == "correction":
        if (
            status != "Amount differs"
            or target.get("id") != p["target"]
            or target["amount"] != p["before"]
            or protected(target)
        ):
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
        value = p["bank_id"] or "statement:" + digest(json.dumps(line, default=str))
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
                p["label"] += " · Retries exhausted. Verify the result in Actual."
                s.store.run(
                    "update proposal set kind='investigate',state='pending',payload=?,issued=null,attempts=attempts+1 where id=?",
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
            p["label"] += (
                " · Actual changed or may contain a duplicate. Investigate manually."
            )
            s.store.run(
                "update proposal set kind='investigate',state='pending',payload=?,issued=null where id=?",
                (json.dumps(p), row["id"]),
            )
        else:
            s.store.run("update proposal set state=? where id=?", (result, row["id"]))
        log("proposal_processed", kind=row["kind"], outcome=result)
    if failures:
        # Per-proposal due times govern retries. Never delay unrelated approvals.
        log("proposal_retries_scheduled", count=failures)
