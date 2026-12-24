import base64
import io
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_processor import REFS, build

from budget import receipt as rc
from budget.access import issue
from budget.store import Store
from budget.web import create


@pytest.fixture
def service(tmp_path):
    s = build(tmp_path)
    s.api.env = dict(
        s.api.env,
        RECEIPT_MODE="dry-run",
        LITELLM_URL="https://models.test/v1",
        RECEIPT_LITELLM_KEY="synthetic",
    )
    s.api.references = lambda: dict(
        REFS,
        categories=[
            dict(id="a", name="Food"),
            dict(id="b", name="Home"),
            dict(id="bad", hidden=True),
        ],
    )
    s.api.actual = lambda path: s.api.references()[path.lstrip("/")]
    s.api.existing = [
        dict(
            id="tx",
            account="a",
            date=rc.today().isoformat(),
            amount=-1234,
            cleared=True,
            notes="original",
            category="b",
            imported_payee="Shop",
        )
    ]
    return s


def client(s):
    return TestClient(create(s), headers={"Origin": s.api.env["PUBLIC_URL"]})


def opened(s):
    c = client(s)
    token = issue(s.store, "receipt")
    r = c.post("/receipts/open", json=dict(token=token))
    c.headers["x-receipt-session"] = r.json()["session"]
    return c


def sample(c):
    r = c.post("/receipts/search", json={}).json()
    x = r["matches"][0]
    return dict(
        target={k: x[k] for k in ("id", "account", "version", "date")},
        draft=dict(
            merchant="Shop",
            date=x["date"],
            total=1234,
            items=[
                dict(name="secretproduct", cents=1000, category="a"),
                dict(name="Towels", cents=234, category="b"),
            ],
        ),
    )


def preview(c, p):
    r = c.post("/receipts/preview", json=p)
    assert r.status_code == 200, r.text
    p["proof"] = r.json()["proof"]
    return r.json()


def test_access(service):
    s = service
    c = client(s)
    assert "Receipt review" in c.get("/receipts").text
    assert c.get("/receipts/receipt.js").is_success
    assert (
        c.post(
            "/receipts/request", json={}, headers={"origin": "https://bad.example"}
        ).status_code
        == 403
    )
    for _ in range(2):
        assert c.post("/receipts/request", json={}).is_success
    assert len(s.api.sent) == 1
    t = re.search("/receipts#([\\w-]+)", s.api.sent[0].get_content())[1]
    assert c.post("/access", data={"token": t}).status_code == 410
    assert (
        c.post("/receipts/open", json={"token": issue(s.store, "upload")}).status_code
        == 410
    )
    with ThreadPoolExecutor(2) as pool:
        assert sorted(
            pool.map(
                lambda _: c.post("/receipts/open", json={"token": t}).status_code,
                range(2),
            )
        ) == [200, 410]
    assert c.post("/receipts/extract", json={}).status_code == 410
    s.api.env["RECEIPT_MODE"] = "disabled"
    assert client(s).get("/receipts").status_code == 404


def test_timers(service, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    token = issue(service.store, "receipt")
    now += 901
    assert (
        client(service).post("/receipts/open", json=dict(token=token)).status_code
        == 410
    )
    c = opened(service)
    for _ in range(4):
        now += 850
        assert c.post("/receipts/touch", json={}).is_success
    now += 201
    assert c.post("/receipts/touch", json={}).status_code == 410
    c = opened(service)
    now += 901
    assert c.post("/receipts/touch", json={}).status_code == 410


def test_dry_run(service):
    c = opened(service)
    p = sample(c)
    p["notes"] = "detailed"
    r = preview(c, p)
    assert r["operation"] == "split" and sum(x["amount"] for x in r["lines"]) == -1234
    assert "secretproduct" in str(r)
    assert c.post("/receipts/approve", json=dict(p, notes="minimal")).status_code == 409
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(
            pool.map(
                lambda _: c.post("/receipts/approve", json=p).status_code, range(2)
            )
        )
    # An in-flight request can observe the first commit at proof validation
    # (409) or when consuming the session (410). Only one may commit.
    assert codes in ([200, 409], [200, 410])
    assert len(service.store.run("select id from receipt_audit")) == 1
    assert c.post("/receipts/approve", json=p).status_code == 410
    assert not service.api.posts and not service.api.writes
    assert service.api.existing[0]["notes"] == "original"
    for table in (
        "receipt_audit",
        "receipt_seen",
        "receipt_learning",
        "receipt_session",
    ):
        assert "secretproduct" not in str(service.store.run("select * from " + table))
    service.store.run("update access set created=0")
    c = opened(service)
    p = sample(c)
    assert preview(c, p)["previous"]
    assert c.post("/receipts/approve", json=p).status_code == 409
    assert c.post("/receipts/approve", json=dict(p, revision=True)).is_success
    service.store.run("update access set created=0")
    c = opened(service)
    service.api.existing[0]["id"] = "other"
    assert c.post("/receipts/preview", json=sample(c)).status_code == 409


@pytest.mark.parametrize(
    "fields",
    [
        dict(amount=1),
        dict(cleared=False),
        dict(is_parent=True),
        dict(reconciled=True),
        dict(locked=True),
        dict(transfer_id="x"),
        dict(parent_id="tx"),
        dict(tombstone=True),
        dict(error=True),
        dict(starting_balance_flag=True),
    ],
)
def test_protected(service, fields):
    c = opened(service)
    p = sample(c)
    preview(c, p)
    service.api.existing[0].update(fields)
    assert c.post("/receipts/search", json={}).json()["matches"] == []
    assert c.post("/receipts/approve", json=p).status_code == 409
    assert not service.store.run("select * from receipt_audit")


def test_refuse_changed(service):
    c = opened(service)
    p = sample(c)
    p["draft"]["total"] = 1233
    assert c.post("/receipts/preview", json=p).status_code == 422
    p["draft"]["total"] = 1234
    preview(c, p)
    service.api.existing[0]["notes"] = "changed"
    assert c.post("/receipts/approve", json=p).status_code == 409
    assert c.post("/receipts/cancel", json={}).is_success
    assert c.post("/receipts/search", json={}).status_code == 410


def test_allocation(service):
    c = opened(service)
    p = sample(c)
    d = p["draft"]
    d["items"][0]["taxable"] = False
    d.update(
        total=1334,
        adjustments=[
            dict(kind="discount", item=0, cents=-20),
            dict(kind="tax", cents=120),
            dict(kind="payment", category="a", cents=-100),
        ],
    )
    r = preview(c, p)
    assert {x["category"]: x["amount"] for x in r["lines"]} == dict(a=-880, b=-354)
    assert rc.allocate(-2, [1, 1, 1]) == [-1, -1, 0]


@pytest.mark.parametrize(
    "category,notes,expected",
    [
        ("b", "minimal", "confirm"),
        ("b", "summary", "notes"),
        ("a", "detailed", "recategorize"),
    ],
)
def test_single(service, category, notes, expected):
    c = opened(service)
    p = sample(c)
    p["notes"] = notes
    for item in p["draft"]["items"]:
        item["category"] = category
    assert preview(c, p)["operation"] == expected


def page(color):
    b = io.BytesIO()
    Image.new("RGB", (100, 100), color).save(
        b, "JPEG", comment=b"private", exif=b"Exif\x00\x00private-exif"
    )
    return base64.b64encode(b.getvalue()).decode()


@pytest.mark.parametrize(
    "code,reason,status",
    [
        (429, "budget_exceeded", 422),
        (422, "budget_exceeded", 422),
        (429, "rate_limit", 429),
        (200, "ok", 200),
    ],
)
def test_vision(service, code, reason, status):
    c = opened(service)
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert req.headers["authorization"] == "Bearer synthetic"
        body = json.loads(req.content)
        assert body["model"] == "receipt-vision" and not body["store"]
        pages = body["messages"][0]["content"][1:]
        assert len(pages) == 2
        assert b"private" not in base64.b64decode(
            pages[0]["image_url"]["url"].split(",")[1]
        )
        if code != 200:
            return httpx.Response(code, json=dict(error=dict(type=reason)))
        items = [
            dict(name="Milk", cents=100, confidence="high", category="1", page=1),
            dict(name="Milk", cents=100, category="2", page=2),
        ]
        return httpx.Response(
            200,
            json=dict(
                usage=dict(prompt_tokens=100, completion_tokens=20),
                choices=[dict(message=dict(content=json.dumps(dict(items=items))))],
            ),
        )

    service.api.http = httpx.Client(transport=httpx.MockTransport(respond))
    assert c.post("/receipts/extract", json={"pages": ["invalid"]}).status_code == 422
    payload = dict(pages=[page("red"), page("blue")])
    r = c.post("/receipts/extract", json=payload)
    assert r.status_code == status, r.text
    assert calls == ["/v1/chat/completions"]
    if status == 200:
        data = r.json()
        assert data["overlap"] == [1]
        assert [i["category"] for i in data["draft"]["items"]] == ["a", ""]
        p = sample(c)
        p["fingerprint"] = data["fingerprint"]
        preview(c, p)
        assert c.post("/receipts/approve", json=p).is_success
        service.store.run("update access set created=0")
        assert (
            opened(service).post("/receipts/extract", json=payload).json()["duplicate"]
            == "tx"
        )
        assert len(calls) == 1
    elif reason == "budget_exceeded":
        assert "budget" in r.text
    else:
        assert "limited" in r.text


def test_local_totals_and_learning_revisions(service):
    c = opened(service)
    draft = sample(c)["draft"]
    service.api.references = lambda: pytest.fail("totals fetched Actual")
    assert len(c.post("/receipts/totals", json=draft).json()["lines"]) == 2
    d = rc.Draft.model_validate(draft)
    with service.store.connect() as db:
        rc.learn(db, service, d)
        rc.learn(db, service, d, revision=True)
    assert {
        r["streak"] for r in service.store.run("select streak from receipt_learning")
    } == {1}
    d.items[0].category = ""
    rc.suggest(service, d, {"a", "b"})
    assert d.items[0].category == "a"


def fresh(service):
    service.store.run("update access set created=0")
    return opened(service)


def test_revision_releases_old_receipt_and_rolls_back_on_failure(service):
    c = opened(service)
    p = sample(c)
    p["draft"]["number"] = "old"
    p["draft"]["items"][0]["universal"] = True
    preview(c, p)
    assert c.post("/receipts/approve", json=p).is_success
    old = service.store.run("select * from receipt_seen")
    assert len(old) == 1
    basket = service.store.run("select * from receipt_basket")
    assert len(basket) == 1
    c = fresh(service)
    p = sample(c)
    p["draft"].update(
        merchant="New store", items=[dict(name="new", cents=1234, category="b")]
    )
    preview(c, p)
    p["revision"] = True
    service.store.run(
        "create trigger fail_cache before insert on receipt_learning begin select raise(abort,'fail'); end"
    )
    assert c.post("/receipts/approve", json=p).status_code == 503
    assert service.store.run("select * from receipt_seen") == old
    assert service.store.run("select * from receipt_basket") == basket
    assert len(service.store.run("select * from receipt_learning")) == 3
    service.store.run("drop trigger fail_cache")
    assert c.post("/receipts/approve", json=p).is_success
    assert len(service.store.run("select * from receipt_audit")) == 2
    assert len(service.store.run("select * from receipt_learning")) == 4
    assert not service.store.run("select * from receipt_seen")
    assert len(service.store.run("select * from receipt_basket")) == 1
    service.api.existing[0]["id"] = "other"
    c = fresh(service)
    p = sample(c)
    p["draft"]["number"] = "old"
    preview(c, p)
    assert not service.api.posts and not service.api.writes


def test_revision_preserves_other_purchases(service):
    c = opened(service)
    d = rc.Draft.model_validate(sample(c)["draft"])
    with service.store.connect() as db:
        rc.learn(db, service, d)
        d.items[0].category = "b"
        rc.learn(db, service, d)
        d.items.pop(0)
        rc.learn(db, service, d, revision=True)
    assert sorted(
        (r["category"], r["streak"])
        for r in service.store.run("select * from receipt_learning")
    ) == [("b", 1), ("b", 2)]


def test_reordered_adjustments(service):
    from itertools import permutations

    c = opened(service)
    d = sample(c)["draft"]
    d["items"][0].update(taxable=True)
    d["items"][1].update(taxable=False, cents=1000)
    d["total"] = 2400
    tax = dict(kind="tax", cents=200)
    fee = dict(kind="fee", cents=200)
    for pair in permutations([tax, fee]):
        r = c.post("/receipts/totals", json=dict(d, adjustments=pair))
        assert [x["amount"] for x in r.json()["lines"]] == [-1309, -1091]
    d["total"] = 2100
    adjustments = [
        tax,
        fee,
        dict(kind="discount", item=0, cents=-100),
        dict(kind="discount", cents=-200),
        dict(kind="payment", cents=-100),
    ]
    results = set()
    for order in permutations(adjustments):
        draft = rc.Draft.model_validate(dict(d, adjustments=list(order)))
        lines, paid, _ = rc.calculate(draft, {"a", "b"}, "minimal")
        assert paid == 2000
        results.add(tuple(row["amount"] for row in lines))
    assert len(results) == 1


def test_delivery_failure_releases_cooldown(service, monkeypatch):
    c = client(service)
    with monkeypatch.context() as m:

        def fail(*args):
            raise RuntimeError("failed")

        m.setattr(service.reviews, "message", fail)
        assert c.post("/receipts/request", json={}).status_code == 503
    assert c.post("/receipts/request", json={}).json()["requested"]
    assert not c.post("/receipts/request", json={}).json()["requested"]
    assert len(service.api.sent) == 1


def test_overlap_and_merchant_guards(service):
    c = opened(service)
    p = sample(c)
    p["draft"]["merchant"] = "---"
    assert c.post("/receipts/preview", json=p).status_code == 422
    p["draft"]["merchant"] = "Shop"
    p["draft"]["items"] = [
        dict(name="tea", cents=617, category="a", page=n) for n in [1, 2]
    ]
    assert c.post("/receipts/totals", json=p["draft"]).json()["overlap"] == [1]
    assert c.post("/receipts/preview", json=p).status_code == 422
    p["overlap_checked"] = True
    preview(c, p)
    assert (
        c.post("/receipts/approve", json=dict(p, overlap_checked=False)).status_code
        == 422
    )
    assert c.post("/receipts/approve", json=p).is_success


def test_attempts_and_reference_scope(service, monkeypatch):
    c = opened(service)
    calls = []
    paths = []

    def respond(req):
        calls.append(req.url.path)
        return httpx.Response(503)

    monkeypatch.setattr(time, "sleep", lambda _: None)
    service.api.http = httpx.Client(transport=httpx.MockTransport(respond))
    actual = service.api.actual
    service.api.actual = lambda path: paths.append(path) or actual(path)
    payload = dict(pages=[page("red")])
    assert [
        c.post("/receipts/extract", json=payload).status_code for _ in range(4)
    ] == [503, 503, 429, 429]
    assert calls == ["/v1/chat/completions"] * 5
    assert set(paths) == {"/categories"}
    p = sample(c)
    paths.clear()
    preview(c, p)
    assert set(paths) == {"/categories", "/accounts"}
    assert c.post("/receipts/approve", json=p).is_success


def test_two_sessions_cannot_approve_same_purchase(service):
    a, b = opened(service), fresh(service)
    pairs = [(c, sample(c)) for c in (a, b)]
    for c, p in pairs:
        preview(c, p)
    with ThreadPoolExecutor(2) as pool:
        codes = list(
            pool.map(
                lambda pair: (
                    pair[0].post("/receipts/approve", json=pair[1]).status_code
                ),
                pairs,
            )
        )
    assert sorted(codes) == [200, 409]
    assert len(service.store.run("select * from receipt_audit")) == 1


def test_upgrade_previous_receipt_session(tmp_path):
    path = tmp_path / "previous.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            "create table receipt_session(id text primary key,started real,expires real,image text)"
        )
        db.execute("insert into receipt_session values('old',1,901,'image')")
    db.close()
    for _ in range(2):
        store = Store(path)
        assert store.run("select id,image,attempts from receipt_session") == [
            dict(id="old", image="image", attempts=0)
        ]
        assert store.run("pragma quick_check") == [{"quick_check": "ok"}]


def test_numbered_repeat_basket(service):
    c = opened(service)
    p = sample(c)
    p["draft"]["number"] = "1"
    preview(c, p)
    assert c.post("/receipts/approve", json=p).is_success
    service.api.existing[0]["id"] = "second"
    c = fresh(service)
    p = sample(c)
    p["draft"]["number"] = "1"
    assert c.post("/receipts/preview", json=p).status_code == 409
    p["draft"]["number"] = "2"
    assert preview(c, p)["similar"]
    assert c.post("/receipts/approve", json=p).status_code == 409
    assert c.post("/receipts/approve", json=dict(p, distinct_purchase=True)).is_success


def test_disallow_inverted_discount(service):
    c = opened(service)
    d = sample(c)["draft"]
    d.update(total=934, adjustments=[dict(kind="discount", cents=-300, item=1)])
    assert c.post("/receipts/totals", json=d).status_code == 422


def test_item_breakdown_and_date_fallback(service):
    c = opened(service)
    p = sample(c)
    d = p["draft"]
    d.pop("date")
    d["items"][0].update(cents=1000, taxable=True)
    d["items"][1].update(cents=200, taxable=False)
    d["adjustments"] = [
        dict(kind="discount", item=0, cents=-100),
        dict(kind="tax", cents=90),
        dict(kind="fee", category="b", cents=20),
        dict(kind="tip", item=1, cents=24),
    ]
    expected = [
        dict(
            price=1000,
            estimated=True,
            adjustments={"discount": -100, "tax": 90},
            total=990,
        ),
        dict(price=200, adjustments={"tax": 0, "tip": 24}, total=224),
    ]
    result = c.post("/receipts/totals", json=d).json()
    assert result["breakdown"] == expected
    assert {x["category"]: x["amount"] for x in result["lines"]} == {
        "a": -990,
        "b": -244,
    }
    assert preview(c, p)["breakdown"] == expected
    assert c.post("/receipts/approve", json=p).is_success
    assert (
        "breakdown"
        not in service.store.run("select totals from receipt_audit")[0]["totals"]
    )


def test_recalculate_before_matching_total(service):
    c = opened(service)
    p = sample(c)
    d = p["draft"]
    d.update(date="", adjustments=[dict(kind="tax", cents=101)])
    for item in d["items"]:
        item["cents"] = 500
    result = c.post("/receipts/totals", json=d).json()
    assert result["lines"] == []
    assert [x["total"] for x in result["breakdown"]] == [551, 550]
    d["items"][0]["taxable"] = False
    result = c.post("/receipts/totals", json=d).json()
    assert [x["total"] for x in result["breakdown"]] == [500, 601]
    assert c.post("/receipts/preview", json=p).status_code == 422


def test_learning_defaults_and_merchant_override(service):
    c = opened(service)
    d = sample(c)["draft"]
    d["items"][0]["name"] = "Organic Milk"
    d["items"][1]["name"] = "SKU-233"

    def choices():
        r = c.post("/receipts/totals", json=d)
        assert r.is_success
        return [x["enabled"] for x in r.json()["learning"]]

    assert choices() == [True, False]
    assert not service.store.run("select * from receipt_learning")
    d["items"][1]["universal"] = True
    with service.store.connect() as db:
        rc.learn(db, service, rc.Draft.model_validate(d))
    assert choices() == [False, True]
    d["merchant"] = "Elsewhere"
    assert choices() == [True, True]
    d["items"][1]["category"] = "a"
    assert choices() == [True, False]
    d["items"][1].update(category="b", universal=False)
    with service.store.connect() as db:
        rc.learn(db, service, rc.Draft.model_validate(d))
    assert choices() == [False, False]
    d["merchant"] = "Shop"
    assert choices() == [False, True]


def test_learning_defaults_skip_conflicts_and_returns(service):
    d = rc.Draft.model_validate(
        dict(
            merchant="Store",
            items=[
                dict(name="Milk", category="a", cents=100),
                dict(name="MILK!", category="b", cents=100),
                dict(name="Toothpaste", category="a", cents=-100),
                dict(name="Eggs", category="", cents=100),
                dict(name="Eggs 2X", category="b", cents=100),
                dict(name="Organic whole milk", category="a", cents=100),
            ],
        )
    )
    assert [x["enabled"] for x in rc.learning_choices(service, d)] == [False] * 5 + [
        True
    ]


def mixed_receipt():
    items = [
        rc.Item(
            name=f"Line {n}",
            cents=price,
            tax_code=code,
            category="a" if n == 0 else "b",
            confidence="high",
        )
        for n, (price, code) in enumerate(
            zip([1598, 367, 446, 366, 146, 49, 272], "ARBRCCC", strict=True)
        )
    ]
    items[4].quantity, items[4].unit_cents = 2, 73
    items[6].quantity, items[6].unit_cents = 2.8, 97
    return rc.Draft(
        merchant="Example",
        date="2025-01-01",
        subtotal=3244,
        total=3423,
        items=items,
        adjustments=[
            rc.Adjustment(kind="tax", rate=rate, cents=amount)
            for rate, amount in [(8.1, 36), (7.8, 125), (1.5, 18)]
        ],
    )


def test_weighted_receipt_reconciliation():
    d = mixed_receipt()
    lines, paid, details = rc.calculate(d, {"a", "b"}, "minimal")
    assert paid == 3423 and sum(line["amount"] for line in lines) == -paid
    assert details[0]["total"] == 1723 and details[2]["total"] == 482
    assert not any(row.get("estimated") for row in details)
    d.items[6].cents -= 63
    issues = rc.checks(d, include_total=True)
    assert "$31.81" in issues[0]["message"] and "$0.63 short" in issues[1]["message"]
    with pytest.raises(rc.HTTPException, match="Printed subtotal"):
        rc.calculate(d, {"a", "b"}, "minimal")
    d.items[6].cents += 63
    d.items[6].quantity = 2.15
    lines, paid, details = rc.calculate(d, {"a", "b"}, "minimal")
    assert paid == 3423 and sum(line["amount"] for line in lines) == -paid
    assert details[6]["price"] == 272 and not rc.checks(d, include_total=True)


def test_quantity_is_ignored_for_approval_but_requires_reconciliation(service):
    c = opened(service)
    p = sample(c)
    d = p["draft"]
    d["items"][0].update(quantity=2, unit_cents=450)
    d["subtotal"] = 1234
    r = c.post("/receipts/totals", json=d).json()
    assert not r["issues"] and "quantity_note" not in r["breakdown"][0]
    for field in ["subtotal", "total"]:
        d[field] -= 1
        assert c.post("/receipts/preview", json=p).status_code == 422
        d[field] += 1
    d["items"][0]["category"] = ""
    assert c.post("/receipts/preview", json=p).status_code == 422
    d["items"][0]["category"] = "a"
    assert preview(c, p)["lines"][0]["amount"] == -1000
    assert c.post("/receipts/approve", json=p).is_success
    assert (
        "quantity"
        not in service.store.run("select totals from receipt_audit")[0]["totals"]
    )


def test_ambiguous_tax_uses_estimate_until_explicit_marker():
    d = mixed_receipt()
    d.items = d.items[:2]
    for i in d.items:
        i.cents = 100
    d.adjustments = [rc.Adjustment(kind="tax", rate=5, cents=5)]
    d.subtotal, d.total = 200, 205
    _, _, rows = rc.calculate(d, {"a", "b"}, "minimal")
    assert all(row["estimated"] for row in rows)
    d.adjustments[0].tax_code = "A"
    _, _, rows = rc.calculate(d, {"a", "b"}, "minimal")
    assert [row["total"] for row in rows] == [105, 100]


@pytest.mark.parametrize(
    "outcome", ["correct", "429", "503", "invented", "unresolved", "no_consent"]
)
def test_one_arithmetic_recheck(service, outcome):
    c = opened(service)
    calls = []

    def respond(req):
        content = json.loads(req.content)["messages"][0]["content"]
        d = mixed_receipt()
        calls.append(content[1])
        if len(calls) == 2:
            assert calls[0] == calls[1] and "$0.63 short" in content[0]["text"]
            if outcome in {"429", "503"}:
                return httpx.Response(
                    int(outcome), json={"error": {"type": "rate_limit"}}
                )
        if len(calls) == 1 or outcome in {"unresolved", "invented"}:
            d.items[6].cents -= 63
        if len(calls) == 2 and outcome == "invented":
            d.items[6].unit_cents = None
            d.subtotal = 3181
            d.adjustments.append(rc.Adjustment(kind="fee", cents=63))
        return httpx.Response(
            200,
            json=dict(
                usage=dict(prompt_tokens=3, completion_tokens=4),
                choices=[dict(message=dict(content=d.model_dump_json()))],
            ),
        )

    service.api.http = httpx.Client(transport=httpx.MockTransport(respond))
    r = c.post(
        "/receipts/extract",
        json=dict(pages=[page("red")], recheck=outcome != "no_consent"),
    )
    assert r.is_success, r.text
    assert all(
        not {"quantity", "unit_cents"}.intersection(i)
        for i in r.json()["draft"]["items"]
    )
    assert len(calls) == (1 if outcome == "no_consent" else 2)
    assert r.json()["draft"]["items"][6]["cents"] == (
        272 if outcome == "correct" else 209
    )


def test_migrate_learning_cache(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            "create table receipt_learning(product text primary key,category text,streak integer)"
        )
        db.execute(
            "create table receipt_vote(target text,product text,category text,revision integer)"
        )
        db.execute("create index receipt_product on receipt_vote(product)")
        db.executemany(
            "insert into receipt_learning values(?, 'a',1)",
            ((str(n),) for n in range(5002)),
        )
        db.executemany("insert into receipt_vote values(?,'0','a',1)", [("a",), ("b",)])
    for _ in range(2):
        store = Store(path)
        assert store.run("select count(*) n from receipt_learning") == [dict(n=5000)]
        assert store.run("select uses from receipt_learning where product='0'") == [
            dict(uses=2)
        ]
        assert not store.run("select 1 from sqlite_master where name='receipt_vote'")
        assert {
            r["name"] for r in store.run("pragma table_info(receipt_learning)")
        } == {"product", "category", "streak", "uses", "shared"}


@pytest.mark.parametrize(
    "end", ["approve", "cancel", "unopened", "inactive", "lost_response"]
)
def test_receipt_email_lifecycle(service, end):
    s = service
    cleaned = []
    wake = []
    c = TestClient(
        create(s, cleanup=lambda: wake.append(True)),
        headers={"Origin": s.api.env["PUBLIC_URL"]},
    )
    assert c.post("/receipts/request", json={}).json()["requested"]
    token = re.search("/receipts#([\\w-]+)", s.api.sent[0].get_content())[1]
    from budget.access import digest

    def cleanup(mid, key):
        assert key == digest(token)
        cleaned.append(mid)
        if len(cleaned) == 1:
            raise RuntimeError("temporary")
        return "trashed"

    s.api.trash_receipt_link = cleanup
    s.reviews.cleanup()
    assert not cleaned
    if end in ("unopened", "lost_response"):
        s.store.run("update receipt_mail set expires=0")
        if end == "lost_response":
            s.store.run("update receipt_mail set message=null")
            s.reviews.sent_copy = lambda key: (
                {"id": "notice-1"} if key == digest(token) else None
            )
    else:
        r = c.post("/receipts/open", json={"token": token})
        c.headers["x-receipt-session"] = r.json()["session"]
        s.store.run("update receipt_mail set expires=0")
        s.reviews.cleanup()
        assert not cleaned
        if end == "inactive":
            s.store.run("update receipt_session set expires=0")
        elif end == "cancel":
            assert c.post("/receipts/cancel", json={}).is_success
        else:
            p = sample(c)
            assert c.post("/receipts/approve", json=p).status_code == 409
            preview(c, p)
            s.reviews.cleanup()
            assert not wake and not cleaned
            assert c.post("/receipts/approve", json=p).is_success
    assert bool(wake) == (end in ("approve", "cancel"))
    s.reviews.cleanup()
    assert s.store.run("select 1 from receipt_mail")
    s.reviews.cleanup()
    s.reviews.cleanup()
    assert cleaned == ["notice-1", "notice-1"]
    assert not s.store.run("select 1 from receipt_mail")
