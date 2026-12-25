import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from test_processor import TX, build, decision

from budget import statements
from budget.access import issue
from budget.store import sign
from budget.web import create
from budget.work import Queue


@pytest.fixture
def review(tmp_path):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    client = TestClient(
        create(s, wake=s.process), headers={"Origin": s.api.env["PUBLIC_URL"]}
    )
    return s, client


def link(s):
    return re.search(r"/review#([\w-]+)", s.api.sent[-1].get_content())[1]


def redeem(c, token):
    assert c.get("/review").status_code == 200
    response = c.post("/review", data={"token": token})
    assert response.status_code == 200, response.text
    assert c.post("/review", data={"token": token}).status_code == 410
    return re.search('name="session" value="([^"]+)"', response.text)[1]


def test_upload(review):
    s, c = review
    assert (
        c.post("/reconcile", headers={"origin": "https://wrong.invalid"}).status_code
        == 403
    )
    for _ in range(3):
        assert c.post("/reconcile").status_code == 200
    assert len(s.api.sent) == 2 and s.api.sent[-1]["To"] == s.api.env["REVIEW_TO"]
    token = link(s)
    session = redeem(c, token)
    assert all(
        x not in str(s.store.run("select * from access")) for x in (token, session)
    )
    data = {"session": session, "account": "a"}
    files = {
        "files": (
            "test.csv",
            b"Date,Amount,Description\n2026-01-01,-25.99,<script>bad</script>\n",
        )
    }
    assert (
        c.post(
            "/review/submit", data=data, files={"files": ("bad.pdf", b"bad")}
        ).status_code
        == 422
    )
    result = c.post("/review/submit", data=data, files=files)
    assert (
        result.status_code == 200
        and "No match" in result.text
        and "<script>" not in result.text
    )
    assert c.post("/review/submit", data=data, files=files).status_code == 410
    assert not s.api.writes


def test_edit(review):
    s, c = review
    session = redeem(c, link(s))
    data = dict(
        session=session,
        merchant="Updated",
        date=TX["date"],
        amount="-23.423",
        category="c",
        notes="test",
    )
    assert c.post("/review/submit", data=data).status_code == 422
    data["amount"] = "-23.42"
    assert c.post("/review/submit", data=data).status_code == 200
    assert c.post("/review/submit", data=data).status_code == 410
    row = s.store.run("select * from item")[0]
    assert (
        row["decision"] == "approved"
        and json.loads(row["payload"])["amount_cents"] == -2342
    )
    assert (
        json.loads(
            s.store.run("select detail from audit where event='edited'")[0]["detail"]
        )["merchant"]
        == TX["merchant"]
    )
    assert s.api.writes == ["notice-1"] and not s.api.posts


def test_decision_closes_edit(review):
    s, c = review
    session = redeem(c, link(s))
    decision(s)
    assert c.post("/review/submit", data={"session": session}).status_code == 410


def test_expiry(review):
    s, c = review
    token = link(s)
    s.store.run("update access set expires=0")
    assert c.post("/review", data={"token": token}).status_code == 410
    session = redeem(c, issue(s.store, "upload"))
    s.store.run("update access set expires=0")
    assert c.post("/review/submit", data={"session": session}).status_code == 410


def test_queue(review):
    s, c = review
    q = Queue(s)
    q.put("route")
    q.put("decision")
    first = q.claim("writer")
    assert first["kind"] == "decision"
    q.put("decision")
    q.finish(first, False)
    assert q.claim("writer")["kind"] == "decision"
    q.put("extract", "abc")
    with ThreadPoolExecutor(4) as pool:
        claimed = [x for x in pool.map(q.claim, ["extract"] * 4) if x]
    assert len(claimed) == 1
    q.finish(claimed[0], True)
    assert not q.claim("extract")
    assert "budget_processor_live 0" in c.get("/metrics").text


def test_statement():
    lines = statements.parse(
        "a.qfx",
        b"<STMTTRN><DTPOSTED>20260101120000<TRNAMT>-12.50<NAME>Shop<FITID>abc</STMTTRN>",
    )
    tx = dict(amount=-1250, imported_id="abc", date="2026-01-01")
    assert list(statements.compare(lines, [tx])) == ["Matched"]
    assert list(statements.compare(lines * 2, [tx])) == ["Ambiguous"] * 2


def test_race(review):
    s, c = review
    token = link(s)
    with ThreadPoolExecutor(4) as pool:
        codes = list(
            pool.map(
                lambda _: c.post("/review", data={"token": token}).status_code, range(4)
            )
        )
    assert sorted(codes) == [200, 410, 410, 410]


def test_hourly_limit(review, monkeypatch):
    s, c = review
    for i in range(6):
        monkeypatch.setattr("budget.access.time.time", lambda i=i: 1800000000 + 61 * i)
        assert c.post("/reconcile").status_code == 200
    assert len(s.api.sent) == 6


def test_block_duplicate_edit(review):
    s, c = review
    session = redeem(c, link(s))
    s.api.existing = [
        dict(
            account="a",
            id="another",
            amount=-2599,
            date=TX["date"],
            imported_id=TX["imported_id"],
        )
    ]
    response = c.post(
        "/review/submit",
        data=dict(session=session, merchant="Shop", date=TX["date"], amount="-25.99"),
    )
    assert response.status_code == 409
    assert s.store.pending(1) and not s.api.writes


def legacy_statement(s):
    s.store.run("insert into pause select item,null,max(id) from notice group by item")
    s.store.run(
        "insert into audit(item,stamp,event) select item,created+1,'statement' from notice"
    )
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    assert not s.store.decide(s.key, sign(s.key, nonce, "statement"))


def test_pause_invalidates_all_links(review):
    s, c = review
    token = link(s)
    legacy_statement(s)
    assert c.post("/review", data={"token": token}).status_code == 410
    assert s.store.pending(1)
    assert not s.api.writes


def test_background_processing(tmp_path):
    from threading import Event

    from test_processor import KEY, Fake

    from budget.processor import Service
    from budget.store import Store

    api = Fake(False, [dict(TX, requires_review=True)])
    sent = Event()
    original = api.send_review

    def deliver(message):
        result = original(message)
        sent.set()
        return result

    api.send_review = deliver
    service = Service(Store(tmp_path / "queue.sqlite"), api, KEY)
    q = Queue(service)
    q.start()
    try:
        assert sent.wait(5)
    finally:
        q.close()
    assert len(api.sent) == 1 and not api.writes
    assert (
        service.store.run("select count(*) n from notice where sent is not null")[0][
            "n"
        ]
        == 1
    )


def test_confirmed_statement_account(review):
    s, c = review
    data = b"<ACCTID>12345678<STMTTRN><DTPOSTED>20260101120000<TRNAMT>-12.50<NAME>Shop<FITID>abc</STMTTRN>"
    files = {"files": ("a.qfx", data)}

    def send(session, account, net="-12.50"):
        return c.post(
            "/review/submit",
            data={"account": account, "session": session, "net": net},
            files=files,
        )

    session = redeem(c, issue(s.store, "upload"))
    assert send(session, "").status_code == 422
    assert send(session, "a", "-11.00").status_code == 422
    assert send(session, "a").status_code == 200
    assert "12345678" not in str(s.store.run("select * from statement_account"))
    s.store.run("update access set created=created-61")
    session = redeem(c, issue(s.store, "upload"))
    result = send(session, "")
    assert result.status_code == 200 and "Already processed" in result.text
    assert len(s.store.run("select id from proposal")) == 1


def test_foreign_post_and_prefetch(review):
    s, c = review
    assert (
        c.post(
            "/webhook/activebudget-review-decision",
            headers={"origin": "https://wrong.invalid"},
        ).status_code
        == 403
    )
    assert c.get("/review", headers={"Sec-Purpose": "prefetch"}).status_code == 403
    assert c.get("/review").headers["referrer-policy"] == "strict-origin"
    assert s.store.pending(1)


@pytest.mark.parametrize(
    ("direction", "expected"), [("income", 1234), ("expense", -1234)]
)
def test_mobile_edit(review, direction, expected):
    s, c = review
    token = link(s)
    landing = c.get("/review")
    assert "Continue securely" not in landing.text
    assert "history.replaceState" in landing.text
    page = c.post("/review", data={"token": token})
    assert s.store.pending(1)
    assert "Original transaction" in page.text and 'inputmode="decimal"' in page.text
    assert 'value="expense" checked' in page.text and 'value="25.99"' in page.text
    session = re.search('name="session" value="([^"]+)"', page.text)[1]
    fields = dict(
        session=session, merchant="Store", date=TX["date"], direction=direction
    )
    invalid = c.post("/review/submit", data=dict(fields, amount="-12.34"))
    assert invalid.status_code == 422 and s.store.pending(1)
    success = c.post("/review/submit", data=dict(fields, amount="12.34"))
    assert success.status_code == 200
    assert (
        json.loads(s.store.run("select payload from item")[0]["payload"])[
            "amount_cents"
        ]
        == expected
    )
    expired = c.post("/review", data={"token": token})
    assert expired.status_code == 410
    for response in [
        landing,
        page,
        invalid,
        success,
        expired,
        c.get("/reconcile"),
        c.get("/webhook/activebudget-review-confirm"),
    ]:
        assert '<meta name="viewport"' in response.text and "<header>" in response.text
        assert "#006e60" in response.text and token not in response.text
        nonce = re.search('<style nonce="([^"]+)"', response.text)[1]
        assert (
            f"style-src 'nonce-{nonce}'" in response.headers["Content-Security-Policy"]
        )
        assert response.headers["Cache-Control"] == "no-store"


def test_split_statement_csv():
    data = b"Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\r\n2025-02-01,2025-02-03,0000,Example,Other,12.34,\r\n2025-02-02,2025-02-04,0000,Payment,Payment,,45.67\r\n"
    rows = statements.parse("bank.csv", data)
    assert [(d.isoformat(), amt, name, ref) for d, amt, name, ref, _ in rows] == [
        ("2025-02-01", -1234, "Example", ""),
        ("2025-02-02", 4567, "Payment", ""),
    ]


@pytest.mark.parametrize("sep", [",", ";", "\t", "|"])
def test_csv_aliases(sep):
    data = (
        sep.join(["Money_In", "Merchant Name", "Money-Out", "Txn Date"])
        + "\n"
        + sep.join(["0", '"Store, Inc."', "45.67", "02/03/2025"])
    )
    assert statements.parse("sample.CSV", data.encode("utf-8-sig"))[0][1:4] == (
        -4567,
        "Store, Inc.",
        "",
    )


@pytest.mark.parametrize("values", ["1,2", ",", "-1,", "x,", "0,0"])
def test_invalid_split_row(values):
    with pytest.raises(statements.StatementError, match="row 2"):
        statements.parse(
            "a.csv", f"Date,Payee,Debit,Credit\n2025-01-01,Example,{values}".encode()
        )


def test_csv_picker_and_retry(review, monkeypatch):
    import httpx

    s, c = review
    c.post("/reconcile")
    data = {"session": redeem(c, link(s)), "account": "a"}
    files = {
        "files": (
            "bank.csv",
            b"Day,Vendor,Value,<script>\n2025-01-01,Store,10.00,extra\n",
        )
    }

    def send():
        return c.post("/review/submit", data=data, files=files)

    r = send()
    assert (
        r.status_code == 422
        and 'name="csv0_date"' in r.text
        and "&lt;script&gt;" in r.text
    )
    data.update(
        csv0_date="0", csv0_description="1", csv0_amount="2", csv0_reverse="yes"
    )
    with monkeypatch.context() as m:

        def offline(*args):
            raise httpx.ConnectError("offline")

        m.setattr(s.api, "lookup", offline)
        r = send()
        assert r.status_code == 503 and "Nothing was saved" in r.text
    assert not s.store.run("select 1 from statement_file")
    r = send()
    assert r.status_code == 200 and "-$10.00" in r.text
    assert not s.api.writes


def test_ambiguous_columns():
    csv = b"Date,Payee,Amount,Debit,Credit\n2025-01-01,Example,1,1,"
    with pytest.raises(statements.ColumnChoice):
        statements.parse("test.csv", csv)
    with pytest.raises(statements.StatementError, match="different columns"):
        statements.parse(
            "test.csv", csv, {"date": "0", "description": "0", "amount": "2"}
        )


def statement_page(s, c, raw):
    s.store.run("update access set created=0")
    session = redeem(c, issue(s.store, "upload"))
    result = c.post(
        "/review/submit",
        data={"account": "a", "session": session},
        files={"files": ("sample.csv", raw)},
    )
    assert result.status_code == 200, result.text
    return result.text


def choices(page):
    return re.search('name="session" value="([^"]+)"', page)[1], re.findall(
        'name="(pick_[^"]+)"', page
    )


def test_inline_partial_save_resume_and_expiry(review):
    from budget import actions, forms

    s, c = review
    initial = len(s.api.sent)
    data = b"Date,Description,Amount\n2026-01-01,Sample,-40\n2026-01-03,Example,-20\n"
    page = statement_page(s, c, data)
    assert "Missing from Actual" in page and "without email" in page
    session, fields = choices(page)
    assert len(fields) == 2
    actions.deliver(s)
    assert len(s.api.sent) == initial
    endpoint = "/review/submit?review=1"
    bad = {"session": session, fields[0]: "keep", fields[1]: "correct"}
    assert c.post(endpoint, data=bad).status_code == 409
    response = c.post(endpoint, data={"session": session, fields[0]: "keep"})
    assert response.status_code == 200
    assert c.post(endpoint, data=bad).status_code == 410
    another, left = choices(response.text)
    assert left == fields[1:]
    s.store.run("update review_form set expires=0")
    forms.expire(s)
    assert (
        c.post(endpoint, data={"session": another, fields[1]: "add"}).status_code == 410
    )
    actions.deliver(s)
    assert len(s.api.sent) == initial
    s.store.run("update access set created=0")
    upload = redeem(c, issue(s.store, "upload"))
    resume = c.post("/review/submit", data={"resume": "1", "session": upload})
    session, left = choices(resume.text)
    assert left == fields[1:]
    saved = c.post(endpoint, data={"session": session, left[0]: "later"})
    assert "deferred for 7 days" in saved.text
    s.store.run("update proposal set due=0")
    actions.deliver(s)
    assert len(s.api.sent) == initial and not s.api.writes
    assert choices(statement_page(s, c, data))[1] == left


def test_dual_date_match_and_recheck(review):
    from budget import actions

    s, c = review
    data = b"Transaction Date,Posted Date,Description,Amount\n2026-01-01,2026-01-09,Sample,-40\n"
    lines = statements.parse("bank.csv", data)
    session, items = choices(statement_page(s, c, data))
    row = s.store.run("select * from proposal where kind='missing'")[0]
    ledger = dict(
        id="target",
        account="a",
        imported_payee="Sample",
        date="2026-01-12",
        amount=-4000,
    )
    assert list(statements.compare(lines, [ledger])) == ["Matched"]
    assert list(statements.compare(lines, [dict(ledger, date="2026-01-13")])) == [
        "No match"
    ]
    second = dict(ledger, id="second", date="2026-01-01")
    assert list(statements.matches(lines, [ledger, second])) == [("Matched", second)]
    assert list(statements.compare(lines, [ledger, dict(ledger, id="tie")])) == [
        "Ambiguous"
    ]
    s.api.existing = [ledger]
    assert (
        actions.apply_statement(s, "missing", json.loads(row["payload"])) == "existing"
    )
    assert "1 of 1 matched" in statement_page(s, c, data)
    assert (
        c.post(
            "/review/submit?review=1", data={"session": session, items[0]: "add"}
        ).status_code
        == 409
    )
    assert not s.store.run("select id from proposal where state='inline'")
    assert not s.api.writes


def test_large_inline_selection(review):
    s, c = review
    data = "Date,Description,Amount\n" + "".join(
        f"2026-01-01,Shop {i},-{i + 1}\n" for i in range(112)
    )
    session, items = choices(statement_page(s, c, data.encode()))
    assert len(items) == 112
    files = [("session", (None, session))] + [(item, (None, "keep")) for item in items]
    saved = c.post("/review/submit?review=1", files=files)
    assert saved.status_code == 200 and "Decisions saved · 112" in saved.text
    assert len(s.store.run("select id from proposal where state='ignored'")) == 112


def test_resume_previously_emailed_statement(review):
    from budget import actions

    s, c = review
    actions.offer(s.store, "pending", "missing", dict(label="Example", bank_id="a"))
    actions.deliver(s)
    row = s.store.run("select * from proposal where id='pending'")[0]
    token = actions.signed(s, row, "add")
    upload = redeem(c, issue(s.store, "upload"))
    response = c.post("/review/submit", data={"resume": "1", "session": upload})
    assert "pick_pending" in response.text
    assert not actions.decide(s, token, "add")


def test_inline_conflict_stays_on_statement_page(review):
    from budget import actions

    s, c = review
    initial = len(s.api.sent)
    page = statement_page(s, c, b"Date,Description,Amount\n2026-01-01,Sample,-40\n")
    session, items = choices(page)
    assert c.post(
        "/review/submit?review=1", data={"session": session, items[0]: "add"}
    ).is_success
    s.api.existing = [
        dict(
            id="other",
            date="2026-01-02",
            amount=-4000,
            account="a",
            imported_payee="Other",
        )
    ]
    actions.process(s)
    actions.deliver(s)
    assert s.store.run("select state,kind from proposal") == [
        dict(state="inline", kind="investigate")
    ]
    assert len(s.api.sent) == initial and not s.api.writes


def test_posted_date_coverage_and_optional_fields(review):
    s, c = review
    s.api.existing = [
        dict(
            id="tx", date="2026-01-09", amount=-4000, account="a", imported_payee="Shop"
        )
    ]
    raw = b"Transaction Date,Posted Date,Description,Amount\n2025-12-30,2026-01-09,Shop,-40\n"
    session = redeem(c, issue(s.store, "upload"))
    r = c.post(
        "/review/submit",
        data=dict(session=session, account="a", start="2026-01-01", end="2026-01-31"),
        files={"files": ("sample.csv", raw)},
    )
    assert (
        r.is_success
        and "All statement transactions match" in r.text
        and 'name="pick_' not in r.text
    )
    assert not s.store.run("select * from proposal")


def test_comparison_table_totals_and_padding(review):
    s, c = review

    def entry(key, when, value, **kwargs):
        return dict(
            account="a", id=key, imported_payee=key, date=when, amount=value, **kwargs
        )

    s.api.existing = [
        entry("Shop", "2026-01-01", -2500),
        entry("Refund", "2026-01-07", 500),
        entry("Extra", "2026-01-06", -300),
        entry("Outside", "2026-01-02", -9000),
        entry("Child", "2026-01-06", -1000, is_child=True),
        entry("Removed", "2026-01-06", -900, tombstone=True),
    ]
    page = statement_page(
        s, c, b"Date,Description,Amount\n2026-01-04,Shop,-25\n2026-01-07,Refund,6\n"
    )
    assert "2 statement entries · 3 in Actual" in page
    assert "Unpaired Actual entries · 1" in page
    assert "Net</th><td>-$19.00</td><td>-$23.00</td><td>$4.00</td>" in page
    assert 'data-label="Difference">$1.00' in page
    assert 'class="reconcile"' in page and 'name="pick_' in page


def test_ambiguous_total_counts_ledger_once(review):
    s, c = review
    s.api.existing = [
        dict(
            account="a",
            id="id",
            date="2026-01-01",
            imported_payee="Example",
            amount=-400,
        )
    ]
    page = statement_page(
        s, c, b"Date,Description,Amount\n2026-01-01,Example,-4\n2026-01-02,Example,-4\n"
    )
    assert "2 statement entries · 1 in Actual" in page
    assert "Net</th><td>-$8.00</td><td>-$4.00</td><td>-$4.00</td>" in page
    assert 'data-label="Difference">—' in page


def test_variance_explains_offsetting_payee_difference(review):
    s, c = review
    s.api.existing = [
        dict(
            account="a",
            id="x",
            date="2026-01-02",
            amount=-1250,
            imported_payee="<Vendor>",
        )
    ]
    page = statement_page(
        s,
        c,
        b"Date,Description,Amount\n2026-01-01,Store,-12.50\n2026-01-03,Other,10.00\n",
    )
    assert "Possible merchant name difference" in page and "&lt;Vendor&gt;" in page
    assert "Check <strong>Other</strong>" in page
    assert "Unpaired entries (2 statement, 1 Actual)" in page
    assert "<Vendor>" not in page


def test_variance_does_not_suggest_already_matched_entry(review):
    s, c = review
    s.api.existing = [
        dict(
            account="a", id="x", date="2026-01-02", amount=-1250, imported_payee="Store"
        )
    ]
    page = statement_page(
        s,
        c,
        b"Date,Description,Amount\n2026-01-01,Other,-12.50\n2026-01-03,Store,-12.50\n",
    )
    assert "already paired" in page and "Possible merchant name difference" not in page
    assert 'value="add"' not in page


def discard_form(s, c):
    s.store.run("update access set created=0")
    page = c.post("/review", data={"token": issue(s.store, "upload")}).text
    return dict(
        session=choices(page)[0],
        discard=re.search('id="discard-pending" value="([^"]+)"', page)[1],
    )


def test_discard_all_keeps_upload_and_invalidates_earlier_forms(review):
    from budget import actions

    s, c = review
    data = b"Date,Description,Amount\n2026-01-01,Sample,-40\n2026-01-03,Example,-20\n"
    session, fields = choices(statement_page(s, c, data))
    actions.offer(s.store, "schedule", "schedule", dict(label="unrelated"))
    s.store.run(
        "insert into proposal(id,kind,payload,state,due) values('future','missing','{}','inline',unixepoch()+86400)"
    )
    s.store.run(
        "insert into proposal(id,kind,payload,state) values('saved','missing','{}','queued')"
    )
    form = discard_form(s, c)
    assert c.post("/review/submit", data=dict(form, discard="bad")).status_code == 409
    response = c.post("/review/submit", data=form)
    assert "Discarded 2 pending" in response.text
    assert c.post("/review/submit", data=form).status_code == 409
    assert (
        len(
            s.store.run(
                "select id from proposal where state='superseded' and payload='{}'"
            )
        )
        == 2
    )
    assert [
        r["state"]
        for r in s.store.run(
            "select state from proposal where id in ('future','saved','schedule') order by id"
        )
    ] == ["inline", "queued", "pending"]
    fresh = c.post(
        "/review/submit",
        data=dict(session=form["session"], account="a"),
        files={"files": ("a.csv", data)},
    )
    assert fresh.is_success and set(choices(fresh.text)[1]) == set(fields)
    assert (
        c.post(
            "/review/submit?review=1", data={"session": session, fields[0]: "add"}
        ).status_code
        == 409
    )
    assert not s.api.writes


def test_partial_discard_and_stale_snapshot(review):
    s, c = review
    session, fields = choices(
        statement_page(
            s,
            c,
            b"Date,Description,Amount\n2026-01-01,Sample,-40\n2026-01-03,Example,-20\n",
        )
    )
    form = discard_form(s, c)
    result = c.post(
        "/review/submit?review=1", data={"session": session, fields[0]: "discard"}
    )
    assert (
        "Discarded 1 from review" in result.text
        and choices(result.text)[1] == fields[1:]
    )
    assert c.post("/review/submit", data=form).status_code == 409
    assert len(s.store.run("select id from proposal where state='inline'")) == 1
    assert not s.api.writes


def test_statement_remember_recommendation(review):
    s, c = review
    refs = dict(s.api.references(), payees=[dict(id="p", name="Blue River")])
    s.api.references = lambda: refs
    s.api.existing = [
        dict(
            id=str(i),
            account="a",
            date=f"2026-01-0{i}",
            amount=-100 * i,
            payee="p",
            imported_payee="Unfamiliar",
        )
        for i in range(1, 5)
    ]
    data = b"Date,Description,Amount\n2026-01-01,BR 123,-1\n2026-01-02,BR 123,-2\n2026-01-03,BR 123,-3\n2026-01-04,Other,-4\n"
    page = statement_page(s, c, data)
    assert page.count('value="alias" selected') == 3
    assert page.count('value="alias">') == 1
    assert "Leave pending unless" in page
    assert not s.store.run("select * from statement_alias")
    session, _ = choices(page)
    fields = re.findall(
        'name="(pick_[^"]+)"><option value="">Leave pending</option><option value="alias" selected',
        page,
    )
    assert len(fields) == 3
    response = c.post(
        "/review/submit?review=1",
        data={"session": session, **{field: "alias" for field in fields}},
    )
    assert response.status_code == 200
    assert len(s.store.run("select * from statement_alias")) == 1
    assert "3 of 4 matched" in statement_page(s, c, data)
    assert not s.api.writes


def test_statement_combined_charges_review_only():
    lines = statements.parse(
        "bank.csv",
        b"Date,Description,Amount\n2026-01-01,Store,-1\n2026-01-02,Store,-1\n",
    )
    ledger = [dict(id="a", date="2026-01-01", amount=-200, imported_payee="Store")]
    props = list(statements.discrepancies("a", lines, ledger))
    assert len(props) == 2
    assert all(
        k == "investigate" and "combined purchase" in p["suggestion"]
        for _, k, p in props
    )
    entries = [dict(ledger[0], id=str(i), amount=-50) for i in range(2)]
    assert (
        "Possible split"
        in next(statements.discrepancies("a", lines[:1], entries))[2]["suggestion"]
    )


def test_statement_priority_and_payment():
    lines = statements.parse(
        "bank.csv",
        b"Date,Description,Amount\n2026-01-01,Store,-1\n2026-01-02,Store,-1\n2026-01-03,Card Autopay,100\n",
    )
    entry = dict(
        id="a",
        date="2026-01-01",
        amount=-100,
        imported_payee="Store",
        imported_id="bankref",
    )
    transfer = dict(id="b", date="2026-01-04", amount=10000, transfer_id="link")
    lines = list(lines)
    lines[1] = lines[1]._replace(bank_id="bankref")
    assert list(statements.compare(lines, [entry, transfer])) == [
        "Ambiguous",
        "Matched",
        "Matched",
    ]
    assert list(statements.compare(lines[2:], [dict(transfer, transfer_id=None)])) == [
        "No match"
    ]
    assert list(statements.compare([lines[0]._replace(bank_id="wrong")], [entry])) == [
        "Conflicting bank identifiers"
    ]


def test_truncated_adjustment(review):
    from budget import actions

    s, c = review
    entry = dict(
        id="one",
        account="a",
        date="2026-01-01",
        amount=-1200,
        imported_payee="SQ *Example Downtown P",
    )
    s.api.existing = [entry]
    data = b"Transaction Date,Posted Date,Description,Amount\n2026-01-02,2026-01-03,SQ *Example Downtown PHX -,-14\n"
    page = statement_page(s, c, data)
    assert "Possible amount adjustment" in page and "Update amount" in page
    assert 'value="correct" selected>Update amount' in page
    assert "Preselected — Update amount (1)" in page
    assert "Different transactions" in page and 'value="add"' not in page
    session, fields = choices(page)
    p = json.loads(
        s.store.run("select payload from proposal where kind='correction'")[0][
            "payload"
        ]
    )
    assert actions.apply_statement(s, "correction", p) == "simulated"
    s.api.existing.append(dict(entry, id="two"))
    assert actions.apply_statement(s, "correction", p) == "conflict"
    lines = statements.parse("sample.csv", data)
    assert list(statements.compare(lines, s.api.existing)) == ["Ambiguous"]
    assert list(
        statements.compare(
            lines, [dict(entry, imported_payee="SQ *Example Downtown NY")]
        )
    ) == ["No match"]
    assert list(statements.compare(lines, [dict(entry, date="2026-01-07")])) == [
        "No match"
    ]
    response = c.post(
        "/review/submit?review=1", data={"session": session, fields[0]: "different"}
    )
    assert response.status_code == 200
    assert s.store.run("select state from proposal where decision='different'") == [
        dict(state="ignored")
    ]
    assert not s.api.writes


def test_statement_newest_first_across_kinds(review):
    from budget import actions

    s, c = review
    for key, kind, dates in [
        ("old", "correction", dict(date="2026-01-01", posted="2026-01-06")),
        ("recent", "missing", dict(date="2026-01-03")),
        ("middle", "investigate", dict(actual_date="2026-01-02")),
        ("latest", "investigate", dict(date="2026-01-04")),
    ]:
        actions.offer(s.store, key, kind, dict(label=key, **dates))

    def resume():
        s.store.run("update access set created=0")
        upload = redeem(c, issue(s.store, "upload"))
        return choices(
            c.post("/review/submit", data={"resume": "1", "session": upload}).text
        )

    session, fields = resume()
    assert fields == ["pick_latest", "pick_recent", "pick_middle", "pick_old"]
    saved = c.post(
        "/review/submit?review=1", data={"session": session, "pick_latest": "keep"}
    )
    assert choices(saved.text)[1] == fields[1:]
    assert resume()[1] == fields[1:]


def test_previous_statement_bookmark_and_review_link(review):
    s, c = review
    assert c.get("/upload").url.path == "/reconcile"
    assert c.get("/access").url.path == "/review"
    opened = c.post("/access", data={"token": issue(s.store, "upload")})
    assert opened.status_code == 200
    assert 'action="/review/submit"' in opened.text
