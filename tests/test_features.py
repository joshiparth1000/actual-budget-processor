import html
import json
import re
from datetime import date, timedelta
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_processor import REFS, TX, build

from budget import actions, policy, recurring, statements
from budget.jobs import retry
from budget.learning import Observation, field_scores
from budget.web import create
from budget.work import Queue

TODAY = date(2026, 12, 22)


def ledger(day, amount=-1500, **kw):
    return dict(
        date=day.isoformat(),
        cleared=True,
        amount=amount,
        account="a",
        payee="p",
        imported_payee="Shop",
        **kw,
    )


def monthly():
    return [
        ledger(TODAY.replace(month=m), amount)
        for amount in (-1500, -9500)
        for m in (10, 11, 12)
    ]


def test_parallel_monthly_schedules():
    candidates = list(recurring.proposals(monthly(), {"p": "Shop"}, [], TODAY))
    assert len(candidates) == 2
    first = candidates[0][1]
    assert not first["posts_transaction"] and first["date"]["start"] == "2027-01-22"
    assert len(list(recurring.proposals(monthly(), {"p": "Shop"}, [first], TODAY))) == 1
    assert recurring.advance(date(2024, 1, 31), "monthly") == date(2024, 2, 29)


@pytest.mark.parametrize("interval", [1, 2])
def test_payroll(interval):
    rows = [
        ledger(TODAY - timedelta(weeks=i * interval), 120000 + i * 10) for i in range(6)
    ]
    _, plan = next(recurring.proposals(rows, {"p": "Payroll"}, [], TODAY))
    assert (
        plan["date"]["frequency"] == "weekly" and plan["date"]["interval"] == interval
    )
    assert plan["amountOp"] == "isbetween"


def test_exceptions():
    plan = dict(next_date=TODAY.isoformat(), account="a", payee="p", amount=-1500)
    assert not list(recurring.anomalies(plan, [], TODAY))
    assert (
        "not observed"
        in next(recurring.anomalies(plan, [], TODAY + timedelta(days=3)))[1]
    )
    assert "duplicate" in next(recurring.anomalies(plan, [ledger(TODAY)] * 2, TODAY))[1]
    assert (
        "increased" in next(recurring.anomalies(plan, [ledger(TODAY, -1600)], TODAY))[1]
    )
    assert not list(recurring.anomalies(plan, [ledger(TODAY, -1575)], TODAY))
    variable = dict(plan, amount=dict(num1=-1700, num2=-1200))
    previous = [ledger(TODAY - timedelta(weeks=i)) for i in range(1, 7)]
    assert (
        "Unusual"
        in next(
            recurring.anomalies(variable, previous + [ledger(TODAY, -5000)], TODAY)
        )[1]
    )


@pytest.mark.parametrize("flag", ["locked", "reconciled", "transfer_id", "is_parent"])
def test_protected_statement(flag):
    entry = ledger(TODAY, id="one", **{flag: True})
    _, kind, _ = next(
        statements.discrepancies("a", [(TODAY, -1545, "Shop", "")], [entry])
    )
    assert kind == "investigate"


def test_recheck_correction(tmp_path):
    s = build(tmp_path, True)
    entry = ledger(TODAY, id="one", category="manual", notes="user")
    s.api.existing = [entry]
    _, kind, p = next(
        statements.discrepancies("a", [(TODAY, -1545, "Shop", "")], [entry])
    )
    assert kind == "correction"

    def patch(path, method, json):
        assert path == "/transactions/one" and method == "PATCH"
        assert json == {"transaction": {"amount": -1545}}
        entry.update(json["transaction"])

    s.api.actual = Mock(side_effect=patch)
    entry["locked"] = True
    assert actions.apply_statement(s, kind, p) == "conflict"
    entry["locked"] = False
    assert actions.apply_statement(s, kind, p) == "verified"
    assert actions.apply_statement(s, kind, p) == "existing"
    s.api.actual.assert_called_once()
    assert entry["category"] == "manual" and entry["notes"] == "user"


def test_digest_dry(tmp_path):
    s = build(tmp_path)
    key, kind, p = next(
        statements.discrepancies("a", [(TODAY, -1234, "Shop", "ref")], [])
    )
    actions.offer(s.store, key, kind, p)
    actions.deliver(s)
    actions.deliver(s)
    assert len(s.api.sent) == 1
    link = html.unescape(re.search('href="([^"]+)"', s.api.sent[0].get_content())[1])
    client = TestClient(create(s))
    data = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
    assert client.get(link).status_code == 200
    path = "/webhook/activebudget-review-decision"
    assert client.post(path, data=dict(data, decision="correct")).status_code == 409
    assert client.post(path, data=data).status_code == 200
    assert client.post(path, data=data).status_code == 409
    s.store.run("update proposal set due=0")
    actions.process(s)
    assert s.store.run("select state from proposal") == [{"state": "simulated"}]
    assert not s.api.writes


def test_schedule_creation(tmp_path):
    s = build(tmp_path, True)
    plans = []

    def actual(path, method="GET", json=None):
        assert path == "/schedules"
        if method == "GET":
            return plans
        assert method == "POST" and json["schedule"]["posts_transaction"] is False
        plans.append(json["schedule"])

    s.api.actual = actual
    _, plan = next(recurring.proposals(monthly(), {"p": "Shop"}, [], TODAY))
    assert actions.apply_schedule(s, dict(schedule=plan)) == "verified"
    assert actions.apply_schedule(s, dict(schedule=plan)) == "existing"
    assert len(plans) == 1


def test_independent_fields():
    good = dict(method="model", n=1, differences="[]", external="[]")
    mismatch = dict(good, differences=json.dumps(["1.merchant"]))
    scores = field_scores("credit", [good] * 7 + [mismatch])
    assert scores["amount_cents"]["active"] and not scores["merchant"]["active"]
    assert field_scores("credit", [mismatch] + [good] * 8)["merchant"]["active"]
    assert not field_scores("summary", [good] * 10)["date"]["active"]
    assert field_scores("summary", [dict(good, n=3)] * 10)["date"]["active"]
    assert not field_scores("payroll", [dict(good, method="direct")] * 10)["account"][
        "active"
    ]


def test_category_gates():
    api = Mock()
    refs = dict(
        REFS,
        rules=[
            dict(
                conditions=[dict(field="imported_payee", op="contains", value="Shop")],
                actions=[dict(field="category", value="c")],
            )
        ],
    )
    t = dict(TX)
    policy.category(t, refs, api)
    assert t["category_source"] == "Actual rule" and t["category"] is None
    api.suggest.assert_not_called()
    refs["rules"] = []
    api.lookup.return_value = [
        dict(date="2026-03-01", category="c", imported_payee="Some Shop")
    ] * 3
    api.suggest.return_value = dict(category="c", confidence=0.96)
    t = dict(TX)
    policy.category(t, refs, api)
    assert t["category"] == "c"
    api.suggest.return_value = dict(category="c", confidence=0.90)
    policy.category(t, refs, api)
    assert t["category"] is None and t["category_source"] == "AI suggestion"


def test_exhaustion_and_replay(tmp_path):
    s = build(tmp_path)
    queue = Queue(s)
    queue.put("extract", "stalled")
    s.store.run("update work set attempt=7")
    row = queue.claim("extract")
    queue.finish(row, True)
    assert not queue.claim("extract")
    assert retry(s.store, 1) and not retry(s.store, 1)
    first = queue.claim("extract")
    s.store.run("update work set lease=0")
    second = queue.claim("extract")
    queue.finish(first, False)
    assert s.store.run("select owner from work")[0]["owner"] == second["owner"]
    queue.finish(second, False)
    assert not queue.claim("extract")


def test_weekly_bonus_does_not_widen_expected_range():
    rows = [ledger(TODAY - timedelta(weeks=i), 100000 + i * 10) for i in range(9)]
    rows.append(ledger(TODAY, 400000))
    _, plan = next(recurring.proposals(rows, {"p": "Payroll"}, [], TODAY))
    assert plan["date"]["frequency"] == "weekly" and plan["amount"]["num2"] == 100080


def test_obsolete_batch_action_is_inert(tmp_path):
    s = build(tmp_path)
    actions.offer(s.store, "legacy", "batch", dict(members=[]))
    s.store.run("update proposal set issued=unixepoch()")
    row = s.store.run("select * from proposal")[0]
    assert not actions.decide(s, actions.signed(s, row, "bulk"), "bulk")
    assert not s.api.writes


def test_retry_ambiguous_write_verifies_first(tmp_path):
    s = build(tmp_path, True)
    s.api.existing = []
    key, kind, p = next(
        statements.discrepancies("a", [(TODAY, -100, "One", "ID1")], [])
    )
    actions.offer(s.store, key, kind, p)
    s.store.run("update proposal set state='queued'")

    def lost_response(path, method, json):
        assert path == "/accounts/a/transactions" and method == "POST"
        s.api.existing.append(dict(json["transaction"], account="a", id="saved"))
        raise TimeoutError()

    s.api.actual = Mock(side_effect=lost_response)
    actions.process(s)
    assert s.store.run("select attempts from proposal") == [dict(attempts=1)]
    s.store.run("update proposal set due=0")
    actions.process(s)
    s.api.actual.assert_called_once()
    assert s.store.run("select state from proposal") == [dict(state="existing")]


def test_deferred_and_expired_proposals(tmp_path):
    s = build(tmp_path)
    key, plan = next(recurring.proposals(monthly(), {"p": "Shop"}, [], TODAY))
    actions.offer(s.store, key, "schedule", dict(schedule=plan, label="Shop"))
    actions.deliver(s)
    row = s.store.run("select * from proposal")[0]
    later = actions.signed(s, row, "later")
    assert actions.decide(s, later, "later")
    actions.deliver(s)
    assert len(s.api.sent) == 1
    s.store.run("update proposal set due=0")
    actions.deliver(s)
    assert len(s.api.sent) == 2 and not actions.decide(s, later, "later")
    row = s.store.run("select * from proposal")[0]
    s.store.run("update proposal set issued=1")
    assert not actions.decide(s, actions.signed(s, row, "create"), "create")


def test_approval_is_never_implied(tmp_path):
    from types import SimpleNamespace

    from test_processor import MAIL

    from budget.store import sign

    s = build(tmp_path)
    parsed = SimpleNamespace(key="k", kind="purchase", rows=[TX], body="purchase")
    obs = Observation("k", "chase", "purchase", None, "binding", "[]")

    def candidate():
        tx = dict(TX, state="pending", requires_review=True, review_reason="Pending")
        policy.enrich(s.store, parsed, obs, [tx], REFS)
        return tx

    for i in range(6):
        t = candidate()
        assert t["state"] == "pending" and t.get("remember", False) == (i == 5)
        mid = "example" + str(i)
        t["imported_id"] = f"gmail:{mid}:txn:1"
        s.store.enqueue(mid)
        s.store.save(dict(MAIL, id=mid), [t])
        item = s.store.items(mid)[0]["id"]
        nonce = s.store.notice(item)["nonce"]
        assert s.store.decide(
            s.key, sign(s.key, nonce, "remember" if i == 5 else "approved")
        )
        assert not s.store.run("select * from exemption")
        s.process()
    assert candidate()["state"] == "ready"
    parsed.body = "temporary hotel hold"
    assert candidate()["state"] == "pending"
    parsed.body = "purchase"
    assert candidate()["state"] == "pending"


def test_dashboard_provisioning():
    import httpx

    from tools.provision import provision, resources

    dashboard, group = resources("folder", "prom", "logs")
    calls = []

    def handler(req):
        calls.append(req.method)
        if len(calls) == 1:
            return httpx.Response(404)
        return httpx.Response(200, json=group)

    with httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://example.invalid"
    ) as client:
        provision(client, dashboard, group)
    assert calls == ["GET", "POST", "PUT", "GET", "GET"]
    assert len({x["uid"] for x in group["rules"]}) == len(group["rules"])
    assert all(x["data"][0]["datasourceUid"] == "prom" for x in group["rules"])


def test_clear_wrapper(tmp_path):
    s = build(tmp_path, True)
    s.api.existing = [dict(id="one", notes="Auto clear on: 2020-01-01")]
    saved = s.api.actual
    s.api.actual = Mock(side_effect=saved)
    s.clear()
    s.api.actual.assert_not_called()


def test_model_cannot_set_review_privileges():
    from test_processor import MAIL

    from budget.rules import prepare

    forged = dict(
        TX,
        remember=True,
        exempt=True,
        scope="test",
        user_notes="bad",
        auto_clear_on="2026-01-01",
    )
    row = prepare(MAIL, {"transactions": [forged]}, REFS)[0]
    assert not {
        "remember",
        "exempt",
        "scope",
        "user_notes",
        "auto_clear_on",
    }.intersection(row)


def test_integrity_failure_stops_worker(tmp_path, monkeypatch):
    s = build(tmp_path)
    q = Queue(s)
    original = s.store.run
    monkeypatch.setattr(
        s.store,
        "run",
        lambda sql, *args: (
            [{"quick_check": "failure"}]
            if sql.startswith("pragma")
            else original(sql, *args)
        ),
    )
    q.maintain()
    with pytest.raises(RuntimeError):
        q.execute({"kind": "poll"})
    monkeypatch.undo()
    q.maintain()
    assert q.integrity_ok


def test_migration_keeps_review_and_rebuilds_scores(tmp_path):
    from test_processor import KEY

    from budget.store import Store, sign

    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    s.store.run("insert into pattern(fingerprint,kind) values('v1','purchase')")
    s.store.run(
        "insert into observation(mid,fingerprint,method,differences,external,created) values('abc','v1','model','[]','[]',unixepoch())"
    )
    s.store.run("pragma user_version=1")
    upgraded = Store(s.store.path)
    assert upgraded.run("pragma user_version") == [{"user_version": 2}]
    assert upgraded.pattern("v1")["verified"] == 1
    assert upgraded.decide(KEY, sign(KEY, nonce, "ignored"))
    assert not Store(s.store.path).decide(KEY, sign(KEY, nonce, "approved"))


def test_empty_database_mode_never_crosses_over(tmp_path):
    from budget.store import Store

    path = tmp_path / "test.sqlite"
    Store(path, "dry-run")
    with pytest.raises(ValueError, match="mode mismatch"):
        Store(path, "live")


def test_changed_recipient_rejected(tmp_path):
    from budget.store import sign

    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    token = sign(s.key, nonce, "approved")
    assert not s.store.decide(s.key, token, "different@example.org")
    assert s.store.decide(s.key, token, s.api.env["REVIEW_TO"])


def test_location_suffix_matching():
    line = statements.Line(
        TODAY, -1500, "1234 Example Market AT Plaza", "", TODAY + timedelta(days=2)
    )
    entry = dict(ledger(TODAY), id="one", imported_payee="Example Market")
    assert list(statements.compare([line], [entry])) == ["Matched"]
    posted = dict(entry, id="two", date=line.posted.isoformat())
    assert list(statements.compare([line], [posted])) == ["Matched"]
    assert list(statements.compare([line], [entry, posted])) == ["Ambiguous"]
    assert list(statements.compare([line, line], [entry])) == ["Ambiguous", "Ambiguous"]
    assert list(statements.compare([line], [dict(entry, imported_id="other")])) == [
        "Matched"
    ]
    assert list(
        statements.compare(
            [line._replace(bank_id="ref")], [dict(entry, imported_id="other")]
        )
    ) == ["Conflicting bank identifiers"]
    for change in (
        dict(amount=-1450),
        dict(imported_payee="Example"),
        dict(transfer_id="t"),
        dict(date=(TODAY + timedelta(days=1)).isoformat()),
    ):
        assert list(statements.compare([line], [dict(entry, **change)])) != ["Matched"]
    exact = line._replace(name="Example Market")
    assert list(statements.compare([line, exact], [entry])) == ["Ambiguous", "Matched"]


def test_brand_prefix_requires_unique_exact_purchase():
    line = statements.Line(
        TODAY, -1500, "Dove's #1234 OUTSIDE", "", TODAY + timedelta(days=1)
    )
    entry = dict(ledger(TODAY), id="one", imported_payee="Dove’s Roadside Stores")
    assert list(statements.compare([line], [entry])) == ["Matched"]
    assert list(
        statements.compare(
            [line],
            [dict(entry, imported_payee="", statement_payee="Doves Roadside Stores")],
        )
    ) == ["Matched"]
    assert list(
        statements.compare(
            [line], [entry, dict(entry, id="two", imported_payee="Doves Cafe")]
        )
    ) == ["Ambiguous"]
    assert list(statements.compare([line, line], [entry])) == ["Ambiguous", "Ambiguous"]
    assert list(
        statements.compare([line._replace(bank_id="a")], [dict(entry, imported_id="b")])
    ) == ["Conflicting bank identifiers"]
    for change in (
        dict(imported_payee="Dovesville Stores"),
        dict(date=line.posted.isoformat()),
        dict(amount=-1400),
        dict(amount=1500),
        dict(transfer_id="t"),
    ):
        assert list(statements.compare([line], [dict(entry, **change)])) == ["No match"]
    for name in ("PayPal", "Shop"):
        assert list(
            statements.compare(
                [line._replace(name=name)],
                [dict(entry, imported_payee=name + " Roadside Stores")],
            )
        ) == ["No match"]


def test_repeated_charge_retries_remaining_candidate():
    first = statements.Line(TODAY, -1500, "Shop", "", TODAY + timedelta(days=1))
    second = first._replace(date=first.posted, posted=TODAY + timedelta(days=3))
    early = ledger(TODAY - timedelta(days=1), id="early")
    exact = ledger(second.date, id="exact")
    for rows in ([first, second], [second, first]):
        pairs = list(statements.matches(rows, [exact, early]))
        assert all(status == "Matched" for status, _ in pairs)
        assert [x["id"] for _, x in pairs] == [
            "early" if row == first else "exact" for row in rows
        ]
    assert list(
        statements.compare([first, second], [early, exact, dict(early, id="tie")])
    ) == ["Ambiguous", "Matched"]
    assert list(statements.compare([first, second], [exact])) == [
        "Ambiguous",
        "Matched",
    ]


def test_ambiguous_same_merchant_never_suggests_alias():
    line = statements.Line(TODAY, -1500, "Shop", "")
    entry = ledger(TODAY, id="a", statement_payee="Shop")
    _, kind, p = next(
        statements.discrepancies("a", [line], [entry], comparison=[("Ambiguous", None)])
    )
    assert kind == "investigate" and "alias_payee" not in p
    assert "merchant name difference" not in p["suggestion"]


def test_rule_conflict_does_not_suggest_renaming_same_merchant():
    line = statements.Line(TODAY, -1500, "Shop", "")
    entry = ledger(TODAY, id="a", statement_payee="Shop")
    _, kind, p = next(
        statements.discrepancies("a", [line], [entry], aliases={"SHOP": "other"})
    )
    assert kind == "investigate" and "alias_payee" not in p
    assert "merchant and amount agree" in p["suggestion"]
