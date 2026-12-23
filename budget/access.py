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

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from . import forms, rules, statements
from .log import log
from .models import Transaction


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
    return token


def email_link(s, purpose, subject, label):
    token = issue(s.store, purpose)
    if not token:
        return False
    path = "receipts" if purpose == "receipt" else "access"
    origin = s.api.env["PUBLIC_URL"].rstrip("/")
    try:
        s.reviews.message(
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


def mount(app, s, wake):
    store = s.store
    origin = s.api.env["PUBLIC_URL"].rstrip("/")

    def guard(request, limit):
        length = request.headers.get("content-length", "")
        if request.headers.get("origin") != origin:
            raise HTTPException(403)
        if not length.isdecimal() or len(length) > 9 or int(length) > limit:
            raise HTTPException(413)

    @app.get("/upload", response_class=HTMLResponse)
    def upload():
        return '<h2>Statement upload</h2><form method="post"><button>Request upload link</button></form>'

    @app.post("/upload", response_class=HTMLResponse)
    async def request_link(request: Request):
        guard(request, 512)
        try:
            await run_in_threadpool(
                email_link, s, "upload", "Statement upload link", "Upload statements"
            )
        except Exception as exc:
            raise HTTPException(503, "Delivery failed. Try again.") from exc
        return "Check the review mailbox. Requests are limited to one per minute and five per hour."

    @app.get("/access", response_class=HTMLResponse)
    def landing(request: Request):
        return f"""<form method="post"><input type="hidden" name="token"><button>Continue securely</button></form>
        <script nonce="{request.state.nonce}">const form=document.forms[0];form.elements.token.value=location.hash.slice(1);history.replaceState(null,'','/access');if(form.elements.token.value.startsWith('review_')) form.submit();</script>"""

    @app.post("/access", response_class=HTMLResponse)
    async def exchange(request: Request):
        guard(request, 512)
        async with request.form(max_fields=1, max_files=0) as form:
            token = form.get("token", "")
            if token.startswith("review_"):
                return await run_in_threadpool(
                    forms.render, s, token, request.state.nonce
                )
            return await run_in_threadpool(open_form, token)

    def open_form(token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise HTTPException(410)
        now = time.time()
        refs = (
            s.api.references()
            if store.run(
                "select 1 from access where hash=? and purpose in ('upload','edit') and session is null and expires>?",
                (digest(token), now),
            )
            else None
        )
        if not refs:
            raise HTTPException(410)
        session = secrets.token_urlsafe(32)
        now = time.time()
        store.run(
            "update access set session=?,expires=? where hash=? and purpose in ('upload','edit') and session is null and expires>?",
            (digest(session), now + 900, digest(token), now),
        )
        row = check(store, session)
        prefix = f'<form method="post" action="/access/submit" enctype="multipart/form-data"><input type="hidden" name="session" value="{session}">'
        if row["purpose"] == "upload":
            return (
                prefix
                + f"""<h2>Compare statements</h2><label>Account <select name="account"><option value="">Use previously confirmed OFX/QFX account</option>{options(refs["accounts"])}</select></label>
            <p>Select an account for CSV or the first upload from a bank account. This confirms the mapping. Choose up to five files from this account, each under 1 MB. Use OFX, QFX or CSV with Date, Amount and Description columns. Expenses must be negative.</p>
            <p>Optional for a complete statement only. Enter both coverage dates to flag unmatched Actual entries. Enter the signed net total to validate the file.</p>
            <label>From <input type="date" name="start"></label><label>Through <input type="date" name="end"></label><label>Net total <input name="net"></label>
            <input required multiple type="file" name="files" accept=".csv,.ofx,.qfx"><button>Compare with Actual</button></form>"""
            )
        t = json.loads(row["payload"])
        amount = "" if t["amount_cents"] is None else f"{t['amount_cents'] / 100:.2f}"
        return (
            prefix
            + f"""<h2>Edit transaction</h2>
        <label>Merchant <input required name="merchant" maxlength="180" value="{html.escape(t["merchant"])}"></label>
        <label>Signed amount <input required name="amount" value="{amount}"></label>
        <label>Date <input required type="date" name="date" value="{html.escape(t["date"] or "")}"></label>
        <label>Category <select name="category"><option value="">Uncategorized</option>{options(refs["categories"], t["category"])}</select></label>
        <label>Notes <input name="notes" maxlength="500"></label><button>Edit &amp; Approve{" (dry run)" if not s.live else ""}</button></form>"""
        )

    @app.post("/access/submit", response_class=HTMLResponse)
    async def submit(request: Request):
        if "review" in request.query_params:
            guard(request, 32768)
            async with request.form(max_fields=101, max_files=0) as form:
                if len(form.multi_items()) != len(form):
                    raise HTTPException(400)
                return await run_in_threadpool(forms.save, s, dict(form), wake)
        guard(request, 5100000)
        async with request.form(max_files=5, max_fields=8, max_part_size=2048) as form:
            session = form.get("session", "")
            if not isinstance(session, str):
                raise HTTPException(400)
            row = await run_in_threadpool(check, store, session)
            try:
                if row["purpose"] == "upload":
                    if not isinstance(form.get("account"), str):
                        raise ValueError
                    files = []
                    for f in form.getlist("files"):
                        if not getattr(f, "filename", None) or f.size > 1000000:
                            raise ValueError
                        files.append((f.filename, await f.read()))
                    return await run_in_threadpool(
                        report,
                        session,
                        form["account"],
                        files,
                        form.get("start", ""),
                        form.get("end", ""),
                        form.get("net", ""),
                    )
                if any(not isinstance(v, str) for _, v in form.multi_items()):
                    raise ValueError
                return await run_in_threadpool(edit, row, session, form)
            except (ValueError, KeyError, csv.Error, OverflowError) as exc:
                raise HTTPException(
                    422, "Check the fields or statement format and try again."
                ) from exc

    def report(session, account, files, start, end, net):
        accounts = {
            a["id"]: a["name"]
            for a in s.api.references()["accounts"]
            if not a.get("closed")
        }
        if not files:
            raise ValueError
        all_identified = True
        lines = []
        hashes = set()
        account_ids = set()
        for name, data in files:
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
            lines.extend(statements.parse(name, data))
        binding = next(iter(account_ids), None)
        mapped = store.run(
            "select account from statement_account where binding=?", (binding,)
        )
        if mapped and all_identified and not account:
            account = mapped[0]["account"]
        if account not in accounts or (mapped and mapped[0]["account"] != account):
            raise HTTPException(422, "Select the correct account for these files.")
        account_name = accounts[account]
        days = [x[0] for x in lines]
        if len(lines) > 3000 or (max(days) - min(days)).days > 730:
            raise ValueError
        if not all(isinstance(v, str) for v in (start, end, net)):
            raise ValueError
        if net and statements.cents(net) != sum(x[1] for x in lines):
            raise ValueError
        complete = None
        if start or end:
            first, last = statements.day(start), statements.day(end)
            if first > min(days) or last < max(days) or (last - first).days > 730:
                raise ValueError
            complete = (first.isoformat(), last.isoformat())
            days.extend([first, last])
        ledger = s.api.lookup(
            account,
            (min(days) - timedelta(days=3)).isoformat(),
            (max(days) + timedelta(days=3)).isoformat(),
        )
        ledger = [x for x in ledger if x.get("account") == account]
        comparison = list(statements.matches(lines, ledger))
        results = [status for status, _ in comparison]
        proposals = list(
            statements.discrepancies(
                account, lines, ledger, complete, comparison=comparison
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
            if fresh:
                for key, kind, payload in proposals:
                    payload["label"] = account_name + " · " + payload["label"]
                    db.execute(
                        "insert or ignore into proposal(id,kind,payload) values(?,?,?)",
                        (key, kind, json.dumps(payload)),
                    )
            if complete:
                db.execute(
                    """update pause set until=unixepoch() where until is null and item in (select id from item where account=? and state='pending' and json_extract(payload,'$.date') between ? and ?)""",
                    (account, *complete),
                )
        if wake and (fresh or complete):
            wake()
        log("statements_compared", count=len(lines), matched=results.count("Matched"))
        return (
            f"<h2>{html.escape(account_name)} · {results.count('Matched')} of {len(lines)} matched</h2><p>No changes made to Actual.</p><p>{len(proposals)} discrepancies. {'New exceptions will be emailed for review.' if fresh else 'Already processed.'}</p>"
            + "".join(
                f"<p>{day} · {html.escape(name)} · {amount / 100:.2f} · {status}</p>"
                for (day, amount, name, _), status in zip(lines, results, strict=True)
                if status != "Matched"
            )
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
        t.update(
            merchant=merchant,
            amount_cents=statements.cents(form["amount"]),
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
            "Edited and queued for approval."
            if s.live
            else "Dry run. Edited approval recorded. Your budget is unchanged."
        )
