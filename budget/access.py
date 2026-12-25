"""Bearer links travel in fragments. GET never redeems a capability."""

import csv
import hashlib
import hmac
import html
import json
import re
import secrets
import time
from contextlib import closing
from datetime import timedelta

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from . import forms, rules, statement_merchants, statements
from .log import log
from .models import Transaction
from .patterns import digest as proposal_digest


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issue(store, purpose, item=None):
    now = time.time()
    token = secrets.token_urlsafe(32)
    with closing(store.connect()) as db, db:
        db.execute("begin immediate")
        db.execute(
            "delete from access where created<?",
            (now - (store.limits.review_days + 1) * 86400,),
        )
        count, last = db.execute(
            "select count(*),max(created) from access where purpose=? and item is ? and created>?",
            (purpose, item, now - 3600),
        ).fetchone()
        if count >= 5 or (last and now - last < 60):
            return None
        db.execute(
            "insert into access values(?,?,?,?,?,null)",
            (
                digest(token),
                purpose,
                item,
                now,
                now
                + (
                    900
                    if purpose in ("upload", "receipt")
                    else store.limits.review_days * 86400
                ),
            ),
        )
        if purpose == "receipt":
            db.execute(
                "insert into receipt_mail(hash,expires) select hash,expires from access where hash=?",
                (digest(token),),
            )
    return token


def email_link(s, purpose, subject, label):
    token = issue(s.store, purpose)
    if not token:
        return False
    path = "receipts" if purpose == "receipt" else "review"
    origin = s.api.env["PUBLIC_URL"].rstrip("/")
    try:
        sent = s.reviews.message(
            digest(token),
            subject,
            f'<p><a href="{origin}/{path}#{token}">{label}</a></p><p>Open once within 15 minutes. If you did not request this, ignore this message.</p>',
        )
    except Exception:
        s.store.run(
            "delete from access where purpose=? and hash=? and expires>0 and session is null",
            (purpose, digest(token)),
        )
        raise
    if purpose == "receipt":
        s.store.run(
            "update receipt_mail set message=? where hash=?",
            (sent["id"], digest(token)),
        )
    log("receipt_access_sent" if purpose == "receipt" else "upload_link_sent")
    return True


def check(store, session):
    result = store.run(
        """select a.*,i.payload,i.mid,i.idx from access a left join item i on i.id=a.item
        where session=? and expires>? and (a.purpose='upload' or (i.state='pending' and not exists(
        select 1 from audit where item=i.id and stamp>=a.created and event in ('day','two_days','week','statement'))))""",
        (digest(session), time.time()),
    )
    if not result:
        raise HTTPException(410, "Expired or already used. Request a fresh link.")
    return result[0]


def consume(db, session):
    if not db.execute(
        "update access set session=null,expires=0 where session=? and expires>?",
        (digest(session), time.time()),
    ).rowcount:
        raise HTTPException(410, "Session expired")


def options(values, selected=None):
    return "".join(
        f'<option value="{html.escape(x["id"])}" {"selected" if x["id"] == selected else ""}>{html.escape(x.get("name") or x["id"])}</option>'
        for x in values
        if not x.get("closed") and not x.get("hidden")
    )


def column_picker(index, choice):
    prefix = f"csv{index}_"

    def select(role, label):
        choices = "".join(
            f'<option value="{i}" {"selected" if choice.selected.get(role) == i else ""}>{i + 1} · {html.escape(name)}</option>'
            for i, name in enumerate(choice.headers)
        )
        return f'<label>{label}<select name="{prefix}{role}"><option value="">Unused</option>{choices}</select></label>'

    return f"""<section id="columns-{index}" data-columns>
        <h2>Choose columns for file {index + 1}</h2>
        <p>Use the purchase date and merchant description. Select one signed amount or both money columns. Leave unused columns blank.</p>
        <div class="grid">{select("date", "Purchase date")}{select("posted", "Posted date (optional)")}{select("description", "Description")}</div>
        {select("amount", "Signed amount")}
        <label class="check"><input type="checkbox" name="{prefix}reverse" value="yes">Spending is positive in the signed amount column</label>
        <div class="grid">{select("debit", "Debit (money out)")}{select("credit", "Credit (money in)")}</div>
        </section>"""


def aliases_panel(s, session, accounts):
    rows = s.store.run(
        "select * from statement_alias left join statement_alias_label using(source) order by merchant,account"
    )
    if not rows:
        return ""
    labels = {}
    if any(not row["merchant"] for row in rows):
        for row in s.store.run(
            "select payload from proposal where decision='alias' and payload!='{}'"
        ):
            p = json.loads(row["payload"])
            labels[
                statement_merchants.alias_key(s.key, p["account"], p["merchant"])
            ] = (p["account"], p["merchant"])
    names = {a["id"]: a["name"] for a in accounts}
    try:
        payees = {x["id"]: x.get("name") for x in s.api.actual("/payees")}
    except (httpx.HTTPError, ValueError):
        payees = {}
    buttons = []
    for row in rows:
        source = row["source"]
        account, merchant = labels.get(source, (row["account"], row["merchant"]))
        description = f"{names.get(account, 'Earlier mapping')} · {merchant or source[:8]} → {payees.get(row['payee']) or 'Unavailable payee'}"
        proof = forms.session_hash(s, f"forget/{session}/{source}/{row['payee']}")
        buttons.append(
            f'<p>{html.escape(description)} <button name="forget" value="{source}.{proof}">Forget</button></p>'
        )
    return f'<details id="aliases"><summary>Remembered merchants ({len(rows)})</summary><form method="post" action="/review/submit"><input type="hidden" name="session" value="{session}">{"".join(buttons)}</form></details>'


def forget_alias(s, session, value):
    source, _, proof = value.partition(".")
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        row = db.execute(
            "select payee from statement_alias where source=?", (source,)
        ).fetchone()
        if (
            not row
            or not proof.isascii()
            or not hmac.compare_digest(
                proof, forms.session_hash(s, f"forget/{session}/{source}/{row[0]}")
            )
        ):
            raise HTTPException(409, "This mapping changed. Reopen statement access.")
        if not db.execute(
            "select 1 from access where purpose='upload' and session=? and expires>?",
            (digest(session), time.time()),
        ).fetchone():
            raise HTTPException(410)
        db.execute("delete from statement_alias where source=?", (source,))
    log("statement_alias_forgotten")
    return (
        '<p id="forgotten">Mapping forgotten. Compare again to refresh the matches.</p>'
    )


def mount(app, s, wake):
    store = s.store
    origin = s.api.env["PUBLIC_URL"].rstrip("/")

    def guard(request, limit):
        length = request.headers.get("content-length", "")
        if request.headers.get("origin") != origin:
            raise HTTPException(403)
        if not length.isdecimal() or len(length) > 9 or int(length) > limit:
            raise HTTPException(413)

    # Browser redirects preserve the fragment without sending it to the server.
    @app.get("/upload")
    def old_upload():
        return RedirectResponse("/reconcile")

    @app.get("/access")
    def old_access():
        return RedirectResponse("/review")

    @app.get("/reconcile", response_class=HTMLResponse)
    def upload():
        return '<h1>Compare statements</h1><section><h2>Open a private session</h2><p>Get a single-use link to upload a statement or resume a review. Review discrepancies on the same page.</p><form method="post"><button class="primary">Email me a link</button></form></section>'

    @app.post("/upload", include_in_schema=False, response_class=HTMLResponse)
    @app.post("/reconcile", response_class=HTMLResponse)
    async def request_link(request: Request):
        guard(request, 512)
        try:
            await run_in_threadpool(
                email_link,
                s,
                "upload",
                "Statement reconciliation link",
                "Reconcile statements",
            )
        except Exception as exc:
            raise HTTPException(503, "Delivery failed. Try again.") from exc
        return "Check the review mailbox. Requests are limited to one per minute and five per hour."

    @app.get("/review", response_class=HTMLResponse)
    def landing():
        return '<section id="opening" role="status"><h2>Opening your review…</h2><noscript>Enable JavaScript and reopen the email link.</noscript></section>'

    @app.post("/access", include_in_schema=False, response_class=HTMLResponse)
    @app.post("/review", response_class=HTMLResponse)
    async def exchange(request: Request):
        guard(request, 512)
        async with request.form(max_fields=1, max_files=0) as form:
            token = form.get("token", "")
            if token.startswith("review_"):
                return await run_in_threadpool(forms.render, s, token)
            return await run_in_threadpool(open_form, token)

    def open_form(token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise HTTPException(410)
        now = time.time()
        links = store.run(
            "select purpose from access where hash=? and purpose in ('upload','edit') and session is null and expires>?",
            (digest(token), now),
        )
        if not links:
            raise HTTPException(410)
        try:
            refs = (
                {"accounts": s.api.actual("/accounts")}
                if links[0]["purpose"] == "upload"
                else s.api.references()
            )
        except httpx.HTTPError as exc:
            raise HTTPException(
                503, "Could not reach Actual. Reopen the email link to retry."
            ) from exc
        session = secrets.token_urlsafe(32)
        now = time.time()
        store.run(
            "update access set session=?,expires=? where hash=? and purpose in ('upload','edit') and session is null and expires>?",
            (digest(session), now + 900, digest(token), now),
        )
        row = check(store, session)
        prefix = f'<form method="post" action="/review/submit" enctype="multipart/form-data"><input type="hidden" name="session" value="{session}">'
        if row["purpose"] == "upload":
            with closing(store.connect()) as db:
                pending, proof = forms.discard_snapshot(db, s, session)
            count = len(pending)
            resume = (
                (
                    prefix
                    + f"""<section id="unfinished"><h2>Unfinished statement review</h2>
                <input type="hidden" name="resume" value="1">
                <div class="row"><button>Resume review · {count} pending</button>
                <button type="submit" id="discard-pending" value="{proof}" data-count="{count}">Discard all pending</button></div>
                <p class="hint">Discard clears pending discrepancies across all accounts. Saved decisions and Actual stay unchanged. Compare a file again to start over.</p></section></form>"""
                )
                if count
                else ""
            )
            return (
                resume
                + aliases_panel(s, session, refs["accounts"])
                + prefix
                + f"""<h1>Compare statements</h1><p>Upload your statement within 15 minutes. Known OFX/QFX accounts are matched automatically.</p>
            <section><h2>Statement details</h2>
            <label>Account<select name="account"><option value="">Use previously confirmed OFX/QFX account</option>{options(refs["accounts"])}</select></label>
            <p class="hint">For CSV files, select an account. This confirms the account mapping.</p>
            <label>Statement files<input required multiple type="file" name="files" accept=".csv,.ofx,.qfx"></label>
            <p class="hint">Choose up to five files under 1 MB each. CSV columns are detected automatically. Spending should be negative in a single amount column or positive in a debit column.</p>
            <label class="check"><input type="checkbox" name="manual_csv">Choose CSV columns or change the spending sign</label></section><div id="mappings"></div>
            <section><details><summary>Check a complete statement (optional)</summary>
            <div class="grid"><label>Start date<input type="date" name="start"></label><label>End date<input type="date" name="end"></label></div>
            <label>Signed net total (optional)<input name="net" placeholder="Example -42.50"></label>
            <p class="hint">Use the statement period based on posting dates to flag unmatched entries. Add a total to verify the file.</p></details></section>
            <button class="primary">Compare with Actual</button></form>"""
            )
        return edit_form(prefix, json.loads(row["payload"]), refs, s.live)

    @app.post("/access/submit", include_in_schema=False, response_class=HTMLResponse)
    @app.post("/review/submit", response_class=HTMLResponse)
    async def submit(request: Request):
        if "review" in request.query_params:
            guard(request, 1000000)
            async with request.form(
                max_fields=3001, max_files=0, max_part_size=256
            ) as form:
                if len(form.multi_items()) != len(form):
                    raise HTTPException(400)
                return await run_in_threadpool(forms.save, s, dict(form), wake)
        guard(request, 5100000)
        async with request.form(max_files=5, max_fields=41, max_part_size=2048) as form:
            session = form.get("session", "")
            if not isinstance(session, str):
                raise HTTPException(400)
            row = await run_in_threadpool(check, store, session)
            try:
                if row["purpose"] == "upload":
                    if isinstance(form.get("forget"), str):
                        return await run_in_threadpool(
                            forget_alias, s, session, form["forget"]
                        )
                    if "discard" in form:
                        return await run_in_threadpool(
                            discard_pending, session, form["discard"]
                        )
                    if form.get("resume") == "1":
                        return await run_in_threadpool(resume_statement, session)
                    if not isinstance(form.get("account"), str):
                        raise ValueError
                    files = []
                    for f in form.getlist("files"):
                        if not getattr(f, "filename", None) or f.size > 1000000:
                            raise ValueError
                        prefix = f"csv{len(files)}_"
                        mapping = {
                            k.removeprefix(prefix): v
                            for k, v in form.items()
                            if k.startswith(prefix)
                        }
                        if any(not isinstance(v, str) for v in mapping.values()):
                            raise ValueError
                        files.append(
                            (
                                f.filename,
                                await f.read(),
                                mapping if mapping or form.get("manual_csv") else None,
                            )
                        )
                    return await run_in_threadpool(
                        report,
                        session,
                        form["account"],
                        files,
                        form.get("start", ""),
                        form.get("end", ""),
                        form.get("net", ""),
                    )
                if len(form.multi_items()) != len(form) or any(
                    not isinstance(v, str) for _, v in form.multi_items()
                ):
                    raise ValueError
                return await run_in_threadpool(edit, row, session, form)
            except statements.StatementError as exc:
                raise HTTPException(422, str(exc)) from exc
            except (ValueError, KeyError, csv.Error, OverflowError) as exc:
                raise HTTPException(
                    422, "Check the fields or statement format and try again."
                ) from exc

    def discard_pending(session, proof):
        with closing(store.connect()) as db, db:
            db.execute("begin immediate")
            if not db.execute(
                "select 1 from access where purpose='upload' and session=? and expires>?",
                (digest(session), time.time()),
            ).fetchone():
                raise HTTPException(410)
            rows, expected = forms.discard_snapshot(db, s, session)
            if (
                not rows
                or not isinstance(proof, str)
                or not proof.isascii()
                or not hmac.compare_digest(expected, proof)
            ):
                raise HTTPException(
                    409,
                    "Pending items changed. Resume review to check the current list.",
                )
            forms.discard_rows(db, rows)
        log("statement_review_discarded", count=len(rows))
        return f'<section id="discarded" role="status">Discarded {len(rows)} pending items. You can upload a statement below.</section>'

    def resume_statement(session):
        with closing(store.connect()) as db, db:
            consume(db, session)
            result = forms.statement_review(db, s)
            if not result:
                raise HTTPException(
                    409, "No pending statements. You can upload another file."
                )
        return (
            '<h1>Statement review</h1><p class="hint">To see the spending projection, compare the file again. Uploaded statements are not retained.</p>'
            + result
        )

    def report(session, account, files, start, end, net):
        if not files:
            raise ValueError
        all_identified = True
        lines = []
        hashes = set()
        account_ids = set()
        pickers = []
        for index, (name, data, mapping) in enumerate(files):
            fingerprint = hashlib.sha256(data).digest()
            if fingerprint in hashes:
                continue
            hashes.add(fingerprint)
            if name.lower().endswith((".ofx", ".qfx")):
                fields = []
                for tag in (b"BANKID", b"ACCTID"):
                    matches = re.findall(b"<" + tag + rb">([^<\r\n]+)", data, re.I)
                    fields.append(matches[0].strip() if len(matches) == 1 else b"")
                if fields[1]:
                    account_ids.add(
                        hmac.digest(
                            s.key, b"mapping/" + b"/".join(fields), "sha256"
                        ).hex()
                    )
                else:
                    all_identified = False
                if len(account_ids) > 1:
                    raise ValueError
            else:
                all_identified = False
            try:
                lines.extend(statements.parse(name, data, mapping))
            except statements.ColumnChoice as choice:
                pickers.append(column_picker(index, choice))
        if pickers:
            return HTMLResponse(
                "Choose the CSV columns below and compare again." + "".join(pickers),
                422,
            )
        binding = next(iter(account_ids), None)
        mapped = store.run(
            "select account from statement_account where binding=?", (binding,)
        )
        if mapped and all_identified and not account:
            account = mapped[0]["account"]
        try:
            refs = s.api.references()
            accounts = {
                a["id"]: a["name"] for a in refs["accounts"] if not a.get("closed")
            }
        except httpx.HTTPError as exc:
            raise HTTPException(
                503,
                "Could not load accounts from Actual. Nothing was saved. Try Compare with Actual again.",
            ) from exc
        if account not in accounts or (mapped and mapped[0]["account"] != account):
            raise HTTPException(422, "Select the correct account for these files.")
        account_name = accounts[account]
        coverage = [line.posted or line.date for line in lines]
        days = [line.date for line in lines] + coverage
        if len(lines) > 3000 or (max(days) - min(days)).days > 730:
            raise ValueError
        if not all(isinstance(v, str) for v in (start, end, net)):
            raise ValueError
        if net and statements.cents(net) != sum(x[1] for x in lines):
            raise ValueError
        complete = None
        if start or end:
            first, last = statements.day(start), statements.day(end)
            if (
                first > min(coverage)
                or last < max(coverage)
                or (last - first).days > 730
            ):
                raise ValueError
            complete = (first.isoformat(), last.isoformat())
            days.extend([first, last])
        try:
            ledger = s.api.lookup(
                account,
                (min(days) - timedelta(days=statements.WINDOW_DAYS)).isoformat(),
                (max(days) + timedelta(days=statements.WINDOW_DAYS)).isoformat(),
            )
        except httpx.HTTPError as exc:
            raise HTTPException(
                503,
                "Could not load transactions from Actual. Nothing was saved. Try Compare with Actual again.",
            ) from exc
        try:
            ledger = statements.ledger_rows(
                dict(x) for x in ledger if x.get("account") == account
            )
        except ValueError as exc:
            raise HTTPException(
                409,
                "Actual returned conflicting versions of a transaction. Refresh and compare again.",
            ) from exc
        aliases = statement_merchants.bindings(s, account, lines, ledger, refs)
        comparison = list(
            statements.matches(
                lines,
                ledger,
                aliases=aliases,
                account=account,
                rejected=store.rejected_pairs(),
            )
        )
        results = [status for status, _ in comparison]
        proposals = list(
            statements.discrepancies(
                account, lines, ledger, complete, comparison=comparison, aliases=aliases
            )
        )
        with closing(store.connect()) as db, db:
            consume(db, session)
            if binding:
                db.execute(
                    "insert or ignore into statement_account values(?,?)",
                    (binding, account),
                )
                if (
                    db.execute(
                        "select account from statement_account where binding=?",
                        (binding,),
                    ).fetchone()[0]
                    != account
                ):
                    raise HTTPException(409, "The account mapping changed.")
            fresh = 0
            for h in hashes:
                fresh += db.execute(
                    "insert or ignore into statement_file values(?,?,unixepoch())",
                    (account, h),
                ).rowcount
            ids = {key for key, _, _ in proposals}
            # Retire only rechecked lines and Actual-only rows for this complete period.
            checked = {
                (line.date.isoformat(), line.amount, line.name, line.bank_id)
                for line in lines
            }
            legacy = (
                {proposal_digest(str((account, x["id"], *complete))) for x in ledger}
                if complete
                else set()
            )
            for old in db.execute(
                """select id,payload from proposal where state in ('pending','inline')
                 and kind in ('missing','correction','investigate') and (json_extract(payload,'$.account')=? or json_extract(payload,'$.account') is null)""",
                (account,),
            ).fetchall():
                if old["id"] in ids:
                    continue
                prior = json.loads(old["payload"])
                identity = tuple(
                    prior.get(field)
                    for field in ("date", "amount", "merchant", "bank_id")
                )
                if (
                    identity in checked
                    or old["id"] in legacy
                    or (
                        complete
                        and prior.get("coverage") == list(complete)
                        and prior.get("actual_id")
                    )
                ):
                    db.execute(
                        "update proposal set state='superseded',version=version+1,issued=null,payload='{}' where id=?",
                        (old["id"],),
                    )
            for key, kind, payload in proposals:
                payload["account_name"] = account_name
                payload["label"] = account_name + " · " + payload["label"]
                db.execute(
                    """insert into proposal(id,kind,payload,state) values(?,?,?,'inline')
                    on conflict(id) do update set kind=excluded.kind,version=version+1,payload=excluded.payload,state='inline',issued=null
                    where proposal.state='superseded' or (proposal.decision='alias' and proposal.state='ignored' and json_extract(excluded.payload,'$.alias_payee') is not null) or (proposal.state in ('inline','pending') and proposal.payload!=excluded.payload
                    and (excluded.kind='investigate' or proposal.kind=excluded.kind))""",
                    (key, kind, json.dumps(payload)),
                )
            changes = forms.simulated_changes(db, proposals) if not s.live else []
            review = forms.statement_review(db, s, sorted(ids))
            if complete:
                db.execute(
                    """update pause set until=unixepoch() where until is null and item in (select id from item where account=? and state='pending' and json_extract(payload,'$.date') between ? and ?)""",
                    (account, *complete),
                )
        if wake and complete:
            wake()
        matched = results.count("Matched")
        log(
            "statements_compared",
            count=len(lines),
            matched=matched,
            discrepancies=len(proposals),
        )
        repeat = (
            "" if fresh else "<p>Already processed · showing the latest comparison.</p>"
        )
        summary = f"""<h1>Statement comparison</h1><section id="comparison" class="summary"><strong>{html.escape(account_name)}</strong>
        <h2>{matched} of {len(lines)} matched</h2>{forms.comparison_table(lines, ledger, comparison, complete, changes)}<p>No changes made to Actual.</p>{repeat}</section>"""
        if not proposals:
            return summary + "<p>All statement transactions match.</p>"
        return summary + (
            review
            or "<p>These discrepancies have already been reviewed or deferred.</p>"
        )

    def edit(row, session, form):
        t = json.loads(row["payload"])
        merchant = form["merchant"].strip()
        notes = form.get("notes", "").strip()
        if (
            not merchant
            or len(merchant) > 180
            or len(notes) > 500
            or re.search(
                r"auto clear on:|gmail (message|thread) id:|transaction index:",
                notes,
                re.I,
            )
            or re.search(r"[\x00-\x1f]", merchant + notes)
        ):
            raise ValueError
        t["imported_payee"] = t.get("imported_payee") or t["merchant"]
        amount = statements.cents(form["amount"])
        if "direction" in form:
            if form["direction"] not in ("expense", "income") or amount <= 0:
                raise HTTPException(
                    422,
                    "Choose Expense or Income and enter an amount greater than zero without a sign.",
                )
            if form["direction"] == "expense":
                amount = -amount
        t.update(
            merchant=merchant,
            amount_cents=amount,
            date=form["date"],
            category=form.get("category") or None,
            user_notes=notes,
        )
        original = json.loads(row["payload"])
        t["imported_id"] = rules.canonical_id(t, row["mid"])
        refs = s.api.references()
        if (
            not rules.valid(t, refs)
            or not t["amount_cents"]
            or (
                t["category"]
                and t["category"]
                not in {c["id"] for c in refs["categories"] if not c.get("hidden")}
            )
        ):
            raise ValueError
        existing = s.api.lookup(
            t["account"], rules.shift(t["date"], -3), rules.shift(t["date"], 3)
        )
        if original.get("date") and original["date"] != t["date"]:
            try:
                window = (
                    rules.shift(original["date"], -3),
                    rules.shift(original["date"], 3),
                )
            except ValueError:
                window = None
            if window and any(
                x.get("imported_id") == original["imported_id"]
                for x in s.api.lookup(t["account"], *window)
            ):
                raise HTTPException(409, "Original transaction already exists.")
        if (
            any(
                x.get("imported_id") in (t["imported_id"], original["imported_id"])
                for x in existing
            )
            or rules.match(t, row["mid"], existing, refs, False)[0] != "import"
        ):
            raise HTTPException(
                409, "Possible duplicate. Review in Actual before approving."
            )
        payload = Transaction.model_validate(t).model_dump_json()
        now = time.time()
        with closing(store.connect()) as db, db:
            db.execute("begin immediate")
            check(store, session)
            consume(db, session)
            db.execute(
                "insert into audit(item,stamp,event,detail) values(?,?,'edited',?)",
                (row["item"], now, row["payload"]),
            )
            db.execute("delete from exemption where scope=?", (t.get("scope"),))
            if not db.execute(
                "update item set payload=?,merchant=? where id=? and state='pending' and payload=?",
                (payload, rules.norm(merchant), row["item"], row["payload"]),
            ).rowcount or not store.record_decision(db, row["item"], "approved", now):
                raise HTTPException(409)
        log("review_edited", item=row["item"])
        if wake:
            wake()
        return (
            "<h2>Transaction approved</h2><p>Your edited transaction is queued for processing.</p>"
            if s.live
            else "<h2>Edited approval recorded</h2><p>Your budget is unchanged. You can close this tab.</p>"
        )


def edit_form(prefix, t, refs, live):
    escape = html.escape
    account = next(
        (a["name"] for a in refs["accounts"] if a["id"] == t["account"]),
        "Unknown account",
    )
    cents = t["amount_cents"]
    amount = "" if cents is None else f"{abs(cents) / 100:.2f}"
    display = (
        "Amount missing"
        if cents is None
        else f"{'−' if cents < 0 else '+'}${abs(cents) / 100:,.2f}"
    )
    reason = escape(t.get("review_reason") or "")
    reason = f'<p class="notice">{reason}</p>' if reason else ""
    choices = options(
        sorted(refs["categories"], key=lambda x: (x.get("name") or x["id"]).casefold()),
        t["category"],
    )
    day = escape(t["date"] or "")
    merchant = escape(t["merchant"])
    dry = "" if live else " Your budget will stay unchanged."
    return (
        prefix
        + f"""<h1>Edit transaction</h1>
    <p>Check the details and approve within 15 minutes.{dry}</p>
    <section class="summary"><p>Original transaction · {escape(account)}</p>
    <h2>{merchant or "Unknown merchant"}</h2><div class="pair"><strong>{display}</strong><span>{day}</span></div></section>
    {reason}
    <section><h2>Transaction details</h2>
    <label>Merchant<input name="merchant" required maxlength="180" value="{merchant}" autocomplete="off"></label>
    <fieldset class="direction"><legend>Transaction type</legend><div>
    <label><input type="radio" name="direction" required value="expense" {"checked" if cents and cents < 0 else ""}><span>Expense</span></label>
    <label><input type="radio" name="direction" required value="income" {"checked" if cents and cents > 0 else ""}><span>Income</span></label>
    </div></fieldset>
    <div class="grid">
    <label>Amount<span class="amount"><b aria-hidden="true">$</b><input name="amount" required inputmode="decimal" pattern="[0-9]{{1,10}}([.][0-9]{{1,2}})?" title="Enter a positive amount with up to two decimal places" value="{amount}"></span></label>
    <label>Date<input name="date" type="date" required value="{day}"></label></div>
    <label>Category<select name="category"><option value="">Uncategorized</option>{choices}</select></label>
    <details {"open" if t.get("user_notes") else ""}><summary>Notes (optional)</summary><label>Notes<input name="notes" maxlength="500" value="{escape(t.get("user_notes") or "")}" placeholder="Add a note"></label></details>
    </section><button class="primary">{"Approve changes" if live else "Approve changes · Dry run"}</button>
    <p class="hint">To leave this transaction pending, close this tab without approving.</p></form>"""
    )
