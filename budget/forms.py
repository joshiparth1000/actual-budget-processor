"""Single-use review sessions bound to immutable proposal versions."""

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
from .statement_matching import ledger_rows
from .statement_merchants import alias_key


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
        db.execute(
            "delete from review_form where id like 'inline:%' and expires<=?", (now,)
        )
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


def pending(db, members, *, inline=False):
    now = time.time()
    return {
        r["id"]: r
        for r in db.execute(
            """select p.* from json_each(?) m join proposal p
    on p.id=json_extract(m.value,'$[0]') and p.version=json_extract(m.value,'$[1]')
    and p.kind=json_extract(m.value,'$[2]') where p.state=? and p.due<=? and (? or p.issued is not null) order by m.key""",
            (members, "inline" if inline else "pending", now, inline),
        )
    }


def session_hash(s, session):
    return hmac.digest(
        s.key,
        f"form/{s.store.mode}/{s.api.env['REVIEW_TO']}/{session}".encode(),
        "sha256",
    ).hex()


def render(s, token):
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
    return (
        f"""<h1>{escape(title)}</h1>{dry}<p>Choose only the items you want to act on. The rest stay pending. Save within 15 minutes. {follow_up(group)}</p>"""
        + choice_form(rows, session)
    )


def money(value):
    if value is None:
        return "—"
    return f"{'-' if value < 0 else ''}${abs(value) / 100:,.2f}"


def spending_change(kind, p):
    """Net spending is the negative of the signed ledger change, in cents."""
    if kind == "missing":
        return -p.get("amount", 0)
    if kind == "correction" and p.get("before") is not None:
        return p["before"] - p["amount"]
    return 0


def simulated_changes(db, proposals):
    # Only current proposals can contribute. A posting now in Actual drops out.
    current = {
        key: (kind, p)
        for key, kind, p in proposals
        if kind in ("missing", "correction")
    }
    if not current:
        return []
    saved = db.execute(
        """select id,kind from proposal where state='simulated'
       and ((kind='missing' and decision='add') or (kind='correction' and decision='correct'))
       and id in (select value from json_each(?))""",
        (json.dumps(list(current)),),
    )
    return [
        (current[key][1], spending_change(kind, current[key][1]))
        for key, kind in saved
        if current[key][0] == kind
    ]


def projection(statement, actual, changes, late, cutoff):
    def details(title, entries):
        if not entries:
            return ""
        items = "".join(
            f"<li>{escape(date)} · {escape(name)} <strong>{money(amount)}</strong></li>"
            for date, name, amount in sorted(entries, reverse=True)
        )
        return f"<details><summary>{title} ({len(entries)}) · {money(sum(row[2] for row in entries))}</summary><ul>{items}</ul></details>"

    saved = sum(change for _, change in changes)
    timing = sum(-x["amount"] for x in late)
    breakdown = details(
        "Saved dry-run changes",
        [(p["date"], p["merchant"], delta) for p, delta in changes],
    )
    if late:
        breakdown += details(
            "Possible cutoff charges",
            [
                (
                    x["date"],
                    x.get("statement_payee")
                    or x.get("imported_payee")
                    or "Actual purchase",
                    -x["amount"],
                )
                for x in late
            ],
        )
        breakdown += f'<p class="hint">The estimate excludes unpaired purchases after {cutoff}, the last transaction date in the file. They may appear on the next statement. Actual stays unchanged.</p>'
    adjusted = (
        '<tr><th scope="row">After possible cutoff</th><td id="adjusted-net"></td><td id="adjusted-gap"></td></tr>'
        if late
        else ""
    )
    return f"""<div id="projection" data-statement="{statement}" data-actual="{actual}" data-saved="{saved}" data-cutoff="{timing}" data-submitted="0">
    <h3>Net spending</h3><p class="hint">Purchases minus payments and refunds for this period. The statement shows <strong>{money(statement)}</strong>.</p>
    <div class="table-scroll"><table aria-label="Spending projection"><thead><tr><th>Actual</th><th>Net spending</th><th>vs. statement</th></tr></thead>
    <tbody><tr><th scope="row">Current</th><td>{money(actual)}</td><td id="current-gap"></td></tr>
    <tr><th scope="row">Projected</th><td id="projected-net"></td><td id="projected-gap"></td></tr>{adjusted}</tbody></table></div>
    <p id="projection-note" class="hint"></p>{breakdown}</div>"""


def comparison_table(lines, ledger, comparison, complete, changes=()):
    """Use the export span plus linked entries, never the entire lookup buffer."""
    ledger = ledger_rows(ledger)
    start, end = complete or (
        min(line.date for line in lines).isoformat(),
        max(line.posted or line.date for line in lines).isoformat(),
    )
    linked = {target["id"] for _, target in comparison if target is not None}
    extra = [x for x in ledger if start <= x["date"] <= end and x["id"] not in linked]
    actual = [x["amount"] for x in ledger if x["id"] in linked] + [
        x["amount"] for x in extra
    ]
    statement = [line.amount for line in lines]

    def totals(values):
        return (
            sum(v for v in values if v < 0),
            sum(v for v in values if v > 0),
            sum(values),
        )

    rows = "".join(
        f'<tr><th scope="row">{label}</th><td>{money(left)}</td><td>{money(right)}</td><td>{money(left - right)}</td></tr>'
        for label, left, right in zip(
            ("Debits", "Credits", "Net"), totals(statement), totals(actual), strict=True
        )
    )
    unpaired = [
        line.amount
        for line, (_, target) in zip(lines, comparison, strict=True)
        if target is None
    ]
    paired_delta = sum(
        line.amount - target["amount"]
        for line, (_, target) in zip(lines, comparison, strict=True)
        if target is not None
    )
    drivers = []
    if any(
        target is not None and target["amount"] != line.amount
        for line, (_, target) in zip(lines, comparison, strict=True)
    ):
        drivers.append(
            f"Amount differences on paired transactions contribute <strong>{money(paired_delta)}</strong>. Check these first."
        )
    if unpaired or extra:
        delta = sum(unpaired) - sum(x["amount"] for x in extra)
        drivers.append(
            f"Unpaired entries ({len(unpaired)} statement, {len(extra)} Actual) contribute <strong>{money(delta)}</strong>. Compare payee names and posting dates before importing."
        )
    gap = sum(statement) - sum(actual)
    if not gap and (drivers or any(status != "Matched" for status, _ in comparison)):
        drivers.append(
            "The net totals balance, but individual transactions still need review."
        )
    if gap:
        candidates = [
            line.name
            for line, (_, target) in zip(lines, comparison, strict=True)
            if line.amount - (target["amount"] if target else 0) == gap
        ]
        candidates.extend(
            x.get("imported_payee") or "Actual entry"
            for x in extra
            if -x["amount"] == gap
        )
        if len(candidates) == 1:
            drivers.append(
                f"Check <strong>{escape(candidates[0])}</strong>. Its difference equals the net gap. Other differences may cancel out."
            )
    analysis = (
        "<h3>What to check</h3><ul>"
        + "".join(f"<li>{msg}</li>" for msg in drivers)
        + "</ul>"
        if drivers
        else ""
    )
    detail = ""
    if extra and not complete:
        entries = "".join(
            f"<tr><td>{escape(x['date'])}</td><td>{escape(x.get('imported_payee') or 'Actual transaction')}</td><td>{money(x['amount'])}</td></tr>"
            for x in sorted(extra, key=lambda x: x["date"], reverse=True)
        )
        detail = f"""<details><summary>Unpaired Actual entries · {len(extra)}</summary>
        <p>These may include ambiguous matches or entries outside a partial export.</p>
        <div class="table-scroll"><table><thead><tr><th>Date</th><th>Merchant</th><th>Actual</th></tr></thead><tbody>{entries}</tbody></table></div></details>"""
    cutoff = max(line.date for line in lines).isoformat()
    late = (
        []
        if complete
        else [
            x
            for x in extra
            if x["date"] > cutoff
            and x["amount"] < 0
            and not (x.get("transfer_id") or x.get("transfer"))
        ]
    )
    preview = projection(-sum(statement), -sum(actual), changes, late, cutoff)
    return f"""<p>{start} to {end} · {len(statement)} statement entries · {len(actual)} in Actual</p>
    <div class="table-scroll"><table class="compare"><thead><tr><th>USD</th><th>Statement</th><th>Actual</th><th>Difference</th></tr></thead>
    <tbody>{rows}</tbody></table></div>
    <p class="hint">Difference = statement minus Actual. Includes Actual entries in this period and matches just outside it. A partial export can leave a difference.</p>{preview}{analysis}{detail}"""


def discrepancy_row(p, kind, control):
    name = escape(p.get("merchant") or p["label"])
    when = escape(p.get("date") or p.get("actual_date", ""))
    if p.get("posted") and p["posted"] != p.get("date"):
        when += f" · Posted {escape(p['posted'])}"
    if p.get("actual_date") and p["actual_date"] != p.get("date") and p.get("date"):
        when += f" · Actual {escape(p['actual_date'])}"
    amount = p.get("amount")
    actual = p.get("actual_amount", p.get("before"))
    reason = p.get("reason") or p["label"]
    if "reason" not in p and " · " in reason:
        reason = reason.rsplit(" · ", 1)[-1]
    difference = None
    if actual is not None:
        difference = (amount or 0) - actual
    elif kind == "missing":
        difference = amount
    cells = "".join(
        f'<td data-label="{title}">{money(value)}</td>'
        for title, value in (
            ("Statement", amount),
            ("Actual", actual),
            ("Difference", difference),
        )
    )
    hint = (
        f'<span class="advice">{escape(p["suggestion"])}</span>'
        if p.get("suggestion")
        else ""
    )
    return f"""<tr class="choice" data-kind="{kind}"><th scope="row"><strong>{name}</strong>
    <span>{when}</span><span>{escape(p.get("account_name", ""))}</span><span class="reason">{escape(reason)}</span>{hint}</th>
    {cells}<td>{control}</td></tr>"""


def choice_form(rows, session, *, inline=False):
    fields = []
    count = 0
    recommended = 0
    updates = 0
    for row in rows.values():
        p = json.loads(row["payload"])
        eligible = row["kind"] == "missing" and p.get("bank_id")
        attr = "data-import" if eligible else ""
        if inline and row["kind"] in ("missing", "correction"):
            attr += f' data-spending="{spending_change(row["kind"], p)}"'
        count += bool(eligible)
        choices = actions.review_choices(row["kind"], p, inline)
        default = None
        if (
            inline
            and row["kind"] == "correction"
            and p.get("target_version")
            and p.get("target")
            and p.get("before") is not None
        ):
            default = "correct"
            updates += 1
        if "alias" in choices:
            if p.get("recommend_alias"):
                default = "alias"
                recommended += 1
        options = "".join(
            f'<option value="{a}"{" selected" if a == default else ""}>{label}</option>'
            for a, label in choices.items()
        )
        label = escape(p["label"])
        control = f'<select {attr} aria-label="{label}" name="pick_{escape(row["id"])}"><option value="">Leave pending</option>{options}</select>'
        fields.append(
            discrepancy_row(p, row["kind"], control)
            if inline
            else f'<section class="choice"><label>{label}{control}</label></section>'
        )
    body = "".join(fields)
    if inline:
        filters = "".join(
            f'<option value="{kind}">{title} ({size})</option>'
            for kind, title in (
                ("correction", "Amount differences"),
                ("missing", "Missing from Actual"),
                ("investigate", "Check manually"),
            )
            if (size := sum(r["kind"] == kind for r in rows.values()))
        )
        body = f"""<div class="grid"><label>Find a transaction<input id="find-row" type="search" placeholder="Merchant, date or amount"></label>
        <label>Show<select id="row-filter"><option value="">All discrepancies ({len(rows)})</option>{filters}</select></label></div>
        <p class="hint">A dash means no confirmed counterpart. Reviewed leaves Actual unchanged. Different transactions rules out this pairing on the next comparison without importing or editing either entry.</p>
        <table class="reconcile"><thead><tr><th>Transaction</th><th>Statement</th><th>Actual</th><th>Difference</th><th>Action</th></tr></thead><tbody>{body}</tbody></table>
        <p hidden id="no-rows">No matching discrepancies. Try another search or filter.</p>"""
    if updates or recommended:
        summary = " · ".join(
            f"{label} ({size})"
            for label, size in (("Update amount", updates), ("Remember", recommended))
            if size
        )
        body = (
            f"<p><strong>Preselected — {summary}</strong></p><p>Check these choices before saving. Choose Leave pending to skip a row. Save includes filtered rows.</p>"
            + body
        )
    bulk = (
        ""
        if count < 2
        else f'<button type="button" id="bulk">Select {count} eligible imports</button>'
    )
    counter = (
        '<div aria-live="polite"><span id="selected-count">0 selected</span><span id="live-gap"></span></div>'
        if inline
        else ""
    )
    return f"""<form method="post" action="/access/submit?review=1">
    <input type="hidden" name="session" value="{session}">{bulk}{body}
    <footer>{counter}<button class="primary">Save selections</button></footer></form>"""


STATEMENT_PENDING = """kind in ('missing','correction','investigate') and state in ('pending','inline') and due<=unixepoch()"""


def discard_snapshot(db, s, session):
    rows = db.execute(
        f"select id,version,kind,state from proposal where {STATEMENT_PENDING} order by id"
    ).fetchall()
    proof = session_hash(
        s, "discard/" + session + "/" + json.dumps([tuple(r) for r in rows])
    )
    return rows, proof


def discard_rows(db, rows):
    # Keep version tombstones so old decisions cannot apply to a new comparison.
    db.executemany(
        """update proposal set state='superseded',payload='{}',version=version+1,
        issued=null,due=0,attempts=0,decision=null,decided=null where id=? and version=?
        and state in ('pending','inline') and kind in ('missing','correction','investigate')""",
        [(row["id"], row["version"]) for row in rows],
    )


def statement_review(db, s, ids=None):
    """Claim only the compared rows, or all outstanding statement rows on explicit resume."""
    if ids is not None and not ids:
        return ""
    clause = " and id in (select value from json_each(?))" if ids is not None else ""
    args = (json.dumps(ids),) if ids is not None else ()
    db.execute(
        f"""update proposal set state='inline',issued=null,version=version+1
        where {STATEMENT_PENDING}{clause} and state='pending'""",
        args,
    )
    rows = {
        row["id"]: row
        for row in db.execute(
            f"""select * from proposal where {STATEMENT_PENDING}{clause}
        order by coalesce(json_extract(payload,'$.date'),json_extract(payload,'$.actual_date')) desc,
        case kind when 'correction' then 0 when 'missing' then 1 else 2 end,id limit 3001""",
            args,
        )
    }
    notice = ""
    if len(rows) > 3000:
        rows.popitem()
        notice = "<p>Showing 3,000 items. Use Resume review after saving to see additional items.</p>"
    return notice + inline_form(db, s, rows)


def inline_form(db, s, rows):
    if not rows:
        return ""
    session = secrets.token_urlsafe(32)
    members = json.dumps([[r["id"], r["version"], r["kind"]] for r in rows.values()])
    db.execute(
        "insert into review_form(id,members,expires,session) values(?,?,?,?)",
        (
            "inline:" + secrets.token_hex(12),
            members,
            time.time() + 900,
            session_hash(s, session),
        ),
    )
    return f"""<h2>Review discrepancies · {len(rows)}</h2>
    <p>Choose actions and save within 15 minutes. Unselected items stay pending without email. Return through statement access and choose Resume review.</p>""" + choice_form(
        rows, session, inline=True
    )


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
            raise HTTPException(
                410,
                "This session has expired or was already used. For statements, request a new upload link and select Resume review.",
            )
        inline = form[0].startswith("inline:")
        rows = pending(db, form[1], inline=inline)
        for field, action in data.items():
            if not action:
                continue
            row = rows.get(field.removeprefix("pick_"))
            if (
                not field.startswith("pick_")
                or not row
                or action
                not in actions.review_choices(
                    row["kind"], json.loads(row["payload"]), inline
                )
            ):
                return HTMLResponse(
                    "Nothing saved. An item changed or a choice was invalid. Leave changed items pending and try again.",
                    409,
                )
            selected.append((row, action))
        if inline and not selected:
            raise HTTPException(
                422,
                "Choose at least one action to save. Leave the page to resume later.",
            )
        now = time.time()
        discarded = [row for row, action in selected if action == "discard"]
        learned = {}
        labels = {}
        for row, action in selected:
            if action != "alias":
                continue
            p = json.loads(row["payload"])
            source = alias_key(s.key, p["account"], p["merchant"])
            labels[source] = (p["account"], p["merchant"])
            if learned.setdefault(source, p["alias_payee"]) != p["alias_payee"]:
                return HTMLResponse(
                    "Nothing saved. Choose only one payee for each merchant.", 409
                )
        if learned:
            db.executemany(
                "insert or replace into statement_alias values(?,?)", learned.items()
            )
            db.executemany(
                "insert or replace into statement_alias_label values(?,?,?)",
                [(k, *v) for k, v in labels.items()],
            )
            db.execute(
                "delete from statement_alias where rowid in (select rowid from statement_alias order by rowid desc limit -1 offset 2000)"
            )
        discard_rows(db, discarded)
        for row, action in selected:
            if action != "discard":
                actions.record(db, row, action, now)
        if inline:
            remaining = pending(db, form[1], inline=True)
            next_form = inline_form(db, s, remaining)
        else:
            group = requeue(db, form[1], now)
        db.execute("delete from review_form where id=?", (form[0],))
    for row, action in selected:
        log("proposal_decided", kind=row["kind"], action=action)
    if wake and len(selected) > len(discarded):
        try:
            wake()
        except Exception as exc:
            log("proposal_wake_failed", error=type(exc).__name__)
    dry = "" if s.live else "<p>Dry run. Actual remains unchanged.</p>"
    if inline:
        deferred = sum(action == "later" for _, action in selected)
        note = f"<p>{deferred} deferred for 7 days.</p>" if deferred else ""
        if any(action == "different" for _, action in selected):
            note += "<p>Pairing ruled out. Compare the file again to check other candidates. Nothing was imported for this choice.</p>"
        if learned:
            note += f"<p>Remembered {len(learned)} merchant names for future comparisons.</p>"
        if discarded:
            note += f"<p>Discarded {len(discarded)} from review. Comparing the file again can bring them back.</p>"
        title = (
            f"Decisions saved · {len(selected) - len(discarded)}"
            if len(selected) > len(discarded)
            else "Review updated"
        )
        submitted = sum(
            spending_change(row["kind"], json.loads(row["payload"]))
            for row, action in selected
            if action in ("add", "correct")
        )
        return f'<h2 data-submitted-change="{submitted}">{title}</h2>{dry}{note}' + (
            next_form or "<p>No more items to review in this comparison.</p>"
        )
    note = follow_up(group) if len(rows) > len(selected) else ""
    return f"<h2>Decisions saved · {len(selected)}</h2>{dry}<p>{len(rows) - len(selected)} left pending. {note}</p>"
