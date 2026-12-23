"""One email capability per immutable set of recommendation versions."""

import hmac
import json
import secrets
import time
from contextlib import closing
from datetime import datetime, timedelta
from html import escape

from fastapi import HTTPException
from fastapi.responses import HTMLResponse

from . import actions
from .log import log
from .rules import ZONE


def token_for(s, key):
    bound = f"review/{s.store.mode}/{s.api.env['REVIEW_TO']}/{key}"
    return "review_" + key + "_" + hmac.digest(s.key, bound.encode(), "sha256").hex()


def follow_up(group):
    if group == "schedule":
        return "Skipped recommendations return at the next Monday review at 8:15 a.m. Phoenix time."
    return "Skipped statement items will be emailed separately."


def send(s, group, rows, key):
    url = escape(s.api.env["PUBLIC_URL"].rstrip("/") + "/access#" + token_for(s, key))
    labels = "".join(
        "<li>" + escape(json.loads(r["payload"])["label"]) + "</li>" for r in rows
    )
    intro = "" if s.live else "<p>Dry run. No changes to Actual.</p>"
    sent = s.reviews.message(
        "review_" + key,
        actions.TITLES[group],
        f'{intro}<p><a href="{url}">Review {len(rows)} items together</a></p><p>Open once within 24 hours. Save within 15 minutes. {follow_up(group)}</p><ol>{labels}</ol>',
    )
    s.store.run("update review_form set message_id=? where id=?", (sent["id"], key))


def monday_review(expires):
    expired = datetime.fromtimestamp(expires, ZONE)
    monday = expired.replace(hour=8, minute=15, second=0, microsecond=0) + timedelta(
        days=(-expired.weekday()) % 7
    )
    if monday <= expired:
        monday += timedelta(days=7)
    return monday.timestamp()


def requeue(db, members, stamp, *, unopened=False):
    members = json.loads(members)
    group = "schedule" if members[0][2] == "schedule" else "statement"
    if unopened and group == "statement":
        return group
    due = monday_review(stamp) if group == "schedule" else 0
    # Only untouched versions from this form can receive a fresh link.
    db.executemany(
        """update proposal set version=version+1,issued=null,due=?
        where id=? and version=? and kind=? and state='pending' and issued is not null""",
        ((due, *member) for member in members),
    )
    return group


def expire(s):
    # Recovery after Gmail accepted a grouped email but the worker lost its response.
    for row in s.store.run("""select id from review_form join digest_delivery using(id)
        where expires<=unixepoch() and message_id is null and session is null"""):
        sent = s.reviews.sent_copy("review_" + row["id"])
        if sent:
            s.store.run(
                "update review_form set message_id=? where id=? and message_id is null",
                (sent["id"], row["id"]),
            )
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        now = time.time()
        for row in db.execute(
            "select members,session,expires from review_form where expires<=?",
            (now,),
        ):
            members, session, expires = row
            requeue(db, members, expires, unopened=session is None)
        db.execute(
            "delete from digest_delivery where id in (select id from review_form where expires<=?)",
            (now,),
        )
        db.execute(
            "delete from review_form where expires<=? and (session is not null or message_id is null)",
            (now,),
        )
        expired = db.execute(
            "select id,message_id,members from review_form where expires<=? and session is null",
            (now,),
        ).fetchall()
    for key, mid, members in expired:
        try:
            group = (
                "schedule" if json.loads(members)[0][2] == "schedule" else "statement"
            )
            subject = ("" if s.live else "[DRY RUN] ") + actions.TITLES[group]
            result = s.api.trash_expired_form(mid, subject, token_for(s, key))
            s.store.run(
                "delete from review_form where id=? and message_id=? and session is null and expires<=?",
                (key, mid, now),
            )
            log("expired_form_cleaned", kind=group, result=result)
        except Exception as exc:
            log("expired_form_cleanup_failed", error=type(exc).__name__)


def pending(db, members):
    now = time.time()
    return {
        r["id"]: r
        for r in db.execute(
            """select p.* from json_each(?) m join proposal p
    on p.id=json_extract(m.value,'$[0]') and p.version=json_extract(m.value,'$[1]')
    and p.kind=json_extract(m.value,'$[2]') where p.state='pending' and p.due<=? and p.issued is not null order by m.key""",
            (members, now),
        )
    }


def session_hash(s, session):
    return hmac.digest(
        s.key,
        f"form/{s.store.mode}/{s.api.env['REVIEW_TO']}/{session}".encode(),
        "sha256",
    ).hex()


def render(s, token, nonce):
    key = token[7:31]
    if not token.isascii() or not hmac.compare_digest(token, token_for(s, key)):
        raise HTTPException(403, "Invalid review link.")
    session = secrets.token_urlsafe(32)
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        now = time.time()
        form = db.execute(
            "select members from review_form where id=? and expires>? and session is null",
            (key, now),
        ).fetchone()
        if not form:
            raise HTTPException(
                410, "This one-time link was already opened or expired."
            )
        rows = pending(db, form[0])
        if not rows:
            raise HTTPException(409, "No items are ready on this link.")
        db.execute(
            "update review_form set session=?,expires=? where id=?",
            (session_hash(s, session), now + 900, key),
        )
    group = (
        "schedule" if next(iter(rows.values()))["kind"] == "schedule" else "statement"
    )
    title = actions.TITLES[group]
    dry = "" if s.live else "<strong>Dry run · Actual will stay unchanged.</strong>"
    fields = []
    count = 0
    for row in rows.values():
        p = json.loads(row["payload"])
        eligible = row["kind"] == "missing" and p.get("bank_id")
        attr = "data-import" if eligible else ""
        count += bool(eligible)
        options = "".join(
            f'<option value="{a}">{label}</option>'
            for a, label in actions.CHOICES[row["kind"]].items()
        )
        fields.append(
            f'<label>{escape(p["label"])}<select {attr} name="pick_{escape(row["id"])}"><option value="">Leave pending</option>{options}</select></label>'
        )
    bulk = (
        ""
        if count < 2
        else f"""<button type="button" id="bulk">Select {count} eligible imports</button>
    <script nonce="{nonce}">document.getElementById('bulk').onclick=()=>document.querySelectorAll('[data-import]').forEach(x=>x.value='add')</script>"""
    )
    return f"""<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title><style nonce="{nonce}">
    body{{max-width:42rem;margin:auto;padding:1rem;font:16px/1.5 system-ui;color:#152e43;background:#f3f6fa}}
    h1{{font-size:1.5rem}} label{{display:block;background:white;padding:1rem;margin:.75rem 0;border-radius:.7rem;overflow-wrap:anywhere}}
    select,button{{font:inherit;padding:.65rem;border:1px solid #8295aa;border-radius:.5rem;width:100%;margin-top:.5rem}}
    button{{cursor:pointer;background:#164f65;color:white}}footer{{position:sticky;bottom:0;background:#f3f6fa;padding-bottom:.6rem}}
    </style><h1>{title}</h1>{dry}<p>Choose an action for each item you want to resolve. Save within 15 minutes. {follow_up(group)}</p>
    <form method="post" action="/access/submit?review=1">
    <input type="hidden" name="session" value="{session}">{bulk}{"".join(fields)}
    <footer><button>Save selections</button></footer></form>"""


def save(s, data, wake):
    session = data.pop("session", "")
    selected = []
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        form = db.execute(
            "select id,members from review_form where session=? and expires>?",
            (session_hash(s, session), time.time()),
        ).fetchone()
        if not form:
            raise HTTPException(410, "This session has expired or was already used.")
        rows = pending(db, form[1])
        for field, action in data.items():
            if not action:
                continue
            row = rows.get(field.removeprefix("pick_"))
            if (
                not field.startswith("pick_")
                or not row
                or action not in actions.CHOICES[row["kind"]]
            ):
                return HTMLResponse(
                    "Nothing saved. An item changed or a choice was invalid. Go back and leave changed items pending.",
                    409,
                )
            selected.append((row, action))
        now = time.time()
        for row, action in selected:
            actions.record(db, row, action, now)
        group = requeue(db, form[1], now)
        db.execute("delete from review_form where id=?", (form[0],))
    for row, action in selected:
        log("proposal_decided", kind=row["kind"], action=action)
    if wake:
        wake()
    dry = "" if s.live else "<p>Dry run. Actual remains unchanged.</p>"
    note = follow_up(group) if len(rows) > len(selected) else ""
    return f"<h2>Decisions saved · {len(selected)}</h2>{dry}<p>{len(rows) - len(selected)} left pending. {note}</p>"
