"""One email capability per immutable set of recommendation versions."""

import hmac
import json
import time
from contextlib import closing
from html import escape

from fastapi import HTTPException
from fastapi.responses import HTMLResponse

from . import actions
from .log import log
from .patterns import digest


def token_for(s, key):
    bound = f"review/{s.store.mode}/{s.api.env['REVIEW_TO']}/{key}"
    return "review_" + key + "_" + hmac.digest(s.key, bound.encode(), "sha256").hex()


def send(s, group, rows):
    members = json.dumps([[r["id"], r["version"], r["kind"]] for r in rows])
    key = digest(group + members)
    s.store.run(
        "insert or ignore into review_form values(?,?,?)",
        (key, members, time.time() + 86400 * s.store.limits.review_days),
    )
    url = escape(s.api.env["PUBLIC_URL"].rstrip("/") + "/access#" + token_for(s, key))
    labels = "".join(
        "<li>" + escape(json.loads(r["payload"])["label"]) + "</li>" for r in rows
    )
    intro = "" if s.live else "<p>Dry run. No changes to Actual.</p>"
    s.reviews.message(
        "review_" + key,
        actions.TITLES[group],
        f'{intro}<p><a href="{url}">Review {len(rows)} items together</a></p><p>Choose actions and save once. You can return to skipped items until the link expires in {s.store.limits.review_days} days.</p><ol>{labels}</ol>',
    )


def pending(s, db, token):
    key = token[7:31]
    if not token.isascii() or not hmac.compare_digest(token, token_for(s, key)):
        raise HTTPException(403, "Invalid review link.")
    now = time.time()
    form = db.execute(
        "select members from review_form where id=? and expires>?", (key, now)
    ).fetchone()
    if not form:
        raise HTTPException(410, "This review link has expired.")
    return {
        r["id"]: r
        for r in db.execute(
            """select p.* from json_each(?) m join proposal p
    on p.id=json_extract(m.value,'$[0]') and p.version=json_extract(m.value,'$[1]')
    and p.kind=json_extract(m.value,'$[2]') where p.state='pending' and p.due<=? and p.issued is not null order by m.key""",
            (form[0], now),
        )
    }


def render(s, token, nonce):
    with closing(s.store.connect()) as db:
        rows = pending(s, db, token)
    if not rows:
        return "<h2>No decisions left on this link.</h2>"
    title = actions.TITLES[
        "schedule" if next(iter(rows.values()))["kind"] == "schedule" else "statement"
    ]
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
    </style><h1>{title}</h1>{dry}<p>Choose an action for each item you want to resolve. Reopen the email link to finish later.</p>
    <form method="post" action="/access/submit?review=1">
    <input type="hidden" name="token" value="{token}">{bulk}{"".join(fields)}
    <footer><button>Save selections</button></footer></form>"""


def save(s, data, wake):
    token = data.pop("token", "")
    selected = []
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        rows = pending(s, db, token)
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
                    "Nothing saved. An item changed or a choice was invalid. Reopen the email link.",
                    409,
                )
            selected.append((row, action))
        now = time.time()
        for row, action in selected:
            actions.record(db, row, action, now)
    for row, action in selected:
        log("proposal_decided", kind=row["kind"], action=action)
    if selected and wake:
        wake()
    dry = "" if s.live else "<p>Dry run. Actual remains unchanged.</p>"
    return f"<h2>Decisions saved · {len(selected)}</h2>{dry}<p>{len(rows) - len(selected)} left on this link. Reopen the email to return.</p>"
