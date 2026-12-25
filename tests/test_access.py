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
    return re.search(r"/access#([\w-]+)", s.api.sent[-1].get_content())[1]


def redeem(c, token):
    assert c.get("/access").status_code == 200
    response = c.post("/access", data={"token": token})
    assert response.status_code == 200, response.text
    assert c.post("/access", data={"token": token}).status_code == 410
    return re.search('name="session" value="([^"]+)"', response.text)[1]


def test_upload(review):
    s, c = review
    assert (
        c.post("/upload", headers={"origin": "https://wrong.invalid"}).status_code
        == 403
    )
    for _ in range(3):
        assert c.post("/upload").status_code == 200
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
            "/access/submit", data=data, files={"files": ("bad.pdf", b"bad")}
        ).status_code
        == 422
    )
    result = c.post("/access/submit", data=data, files=files)
    assert (
        result.status_code == 200
        and "No match" in result.text
        and "<script>" not in result.text
    )
    assert c.post("/access/submit", data=data, files=files).status_code == 410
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
    assert c.post("/access/submit", data=data).status_code == 422
    data["amount"] = "-23.42"
    assert c.post("/access/submit", data=data).status_code == 200
    assert c.post("/access/submit", data=data).status_code == 410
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
    assert c.post("/access/submit", data={"session": session}).status_code == 410


def test_expiry(review):
    s, c = review
    token = link(s)
    s.store.run("update access set expires=0")
    assert c.post("/access", data={"token": token}).status_code == 410
    session = redeem(c, issue(s.store, "upload"))
    s.store.run("update access set expires=0")
    assert c.post("/access/submit", data={"session": session}).status_code == 410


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
                lambda _: c.post("/access", data={"token": token}).status_code, range(4)
            )
        )
    assert sorted(codes) == [200, 410, 410, 410]


def test_hourly_limit(review, monkeypatch):
    s, c = review
    for i in range(6):
        monkeypatch.setattr("budget.access.time.time", lambda i=i: 1800000000 + 61 * i)
        assert c.post("/upload").status_code == 200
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
        "/access/submit",
        data=dict(session=session, merchant="Shop", date=TX["date"], amount="-25.99"),
    )
    assert response.status_code == 409
    assert s.store.pending(1) and not s.api.writes


def legacy_statement(s):
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    data = dict(token=sign(s.key, nonce, "statement"), decision="statement")
    c = TestClient(create(s, wake=s.process))
    assert c.post("/webhook/activebudget-review-decision", data=data).status_code == 200
    assert c.post("/webhook/activebudget-review-decision", data=data).status_code == 409


def test_pause_invalidates_all_links(review):
    s, c = review
    token = link(s)
    legacy_statement(s)
    assert c.post("/access", data={"token": token}).status_code == 410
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
            "/access/submit",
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
    assert c.get("/access", headers={"Sec-Purpose": "prefetch"}).status_code == 403
    assert c.get("/access").headers["referrer-policy"] == "strict-origin"
    assert s.store.pending(1)


@pytest.mark.parametrize(
    ("direction", "expected"), [("income", 1234), ("expense", -1234)]
)
def test_mobile_edit(review, direction, expected):
    s, c = review
    token = link(s)
    landing = c.get("/access")
    assert "Continue securely" not in landing.text
    assert "history.replaceState" in landing.text
    page = c.post("/access", data={"token": token})
    assert s.store.pending(1)
    assert "Original transaction" in page.text and 'inputmode="decimal"' in page.text
    assert 'value="expense" checked' in page.text and 'value="25.99"' in page.text
    session = re.search('name="session" value="([^"]+)"', page.text)[1]
    fields = dict(
        session=session, merchant="Store", date=TX["date"], direction=direction
    )
    invalid = c.post("/access/submit", data=dict(fields, amount="-12.34"))
    assert invalid.status_code == 422 and s.store.pending(1)
    success = c.post("/access/submit", data=dict(fields, amount="12.34"))
    assert success.status_code == 200
    assert (
        json.loads(s.store.run("select payload from item")[0]["payload"])[
            "amount_cents"
        ]
        == expected
    )
    expired = c.post("/access", data={"token": token})
    assert expired.status_code == 410
    for response in [
        landing,
        page,
        invalid,
        success,
        expired,
        c.get("/upload"),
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
    assert [(d.isoformat(), amt, name, ref) for d, amt, name, ref in rows] == [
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
    assert statements.parse("sample.CSV", data.encode("utf-8-sig"))[0][1:] == (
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
    c.post("/upload")
    data = {"session": redeem(c, link(s)), "account": "a"}
    files = {
        "files": (
            "bank.csv",
            b"Day,Vendor,Value,<script>\n2025-01-01,Store,10.00,extra\n",
        )
    }

    def send():
        return c.post("/access/submit", data=data, files=files)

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
    assert r.status_code == 200 and "-10.00" in r.text
    assert not s.api.writes


def test_ambiguous_columns():
    csv = b"Date,Payee,Amount,Debit,Credit\n2025-01-01,Example,1,1,"
    with pytest.raises(statements.ColumnChoice):
        statements.parse("test.csv", csv)
    with pytest.raises(statements.StatementError, match="different columns"):
        statements.parse(
            "test.csv", csv, {"date": "0", "description": "0", "amount": "2"}
        )
