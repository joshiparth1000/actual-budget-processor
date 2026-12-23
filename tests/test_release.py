import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_access import legacy_statement, link, redeem
from test_features import TODAY, ledger
from test_processor import REFS, TX, build, decision

from budget import actions, policy, recurring, rules, statements
from budget.access import issue
from budget.config import Limits
from budget.learning import Observation, compare
from budget.patterns import parse
from budget.store import sign
from budget.web import create


@pytest.mark.parametrize("live", [False, True])
def test_conflict_reopens_review_and_invalidates_links(tmp_path, live):
    s = build(tmp_path, live, [dict(TX, requires_review=True)])
    s.api.existing = [
        dict(
            id="existing",
            account="a",
            amount=-100,
            date=TX["date"],
            imported_id=TX["imported_id"],
        )
    ]
    decision(s)
    assert s.store.pending(1) and len(s.api.sent) == 2
    assert not s.store.work(True) and not s.api.posts
    assert [x for x in s.api.writes if isinstance(x, str)] == ["notice-1"]
    assert not s.store.run("select * from finance_retry")
    decision(s, 1)
    assert not s.store.pending(1)


def test_dry_run_approval_checks_lookup_and_simulates(tmp_path):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    s.api.lookup = Mock(return_value=[])
    decision(s)
    s.api.lookup.assert_called_once()
    assert s.store.run("select outcome from item") == [{"outcome": "simulated"}]
    assert not s.api.posts and s.api.writes == ["notice-1"]


@pytest.mark.parametrize("amount", [-1000, -1500])
def test_conflicting_bank_ids_never_offer_correction(amount):
    line = (TODAY, amount, "Shop", "B")
    existing = ledger(TODAY, id="1", imported_id="A")
    assert list(statements.compare([line], [existing])) == [
        "Conflicting bank identifiers"
    ]
    assert next(statements.discrepancies("a", [line], [existing]))[1] == "investigate"


def test_hold_in_body(tmp_path):
    s = build(tmp_path)
    row = dict(TX, state="ready")
    parsed = SimpleNamespace(
        kind="purchase", body="Temporary hold. Amount may change.", key="k", rows=[TX]
    )
    policy.enrich(
        s.store,
        parsed,
        Observation("k", "bank", "purchase", None, "binding", "[]"),
        [row],
        REFS,
    )
    assert row["state"] == "pending" and row["requires_review"]


def test_failed_remember_never_exempts(tmp_path):
    s = build(tmp_path, True, [dict(TX, requires_review=True)])
    s.store.run(
        "update item set payload=json_set(payload,'$.scope','sample','$.remember',1)"
    )
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    assert s.store.decide(s.key, sign(s.key, nonce, "remember"))
    s.api.read = Mock(side_effect=TimeoutError)
    s.store.limits = Limits(attempts=2)
    s.process()
    assert not s.store.work(True) and not s.store.run("select * from exemption")
    s.store.run("update finance_retry set due=0")
    s.process()
    assert s.store.pending(1) and not s.store.run("select * from remember_request")
    assert not s.store.run("select * from exemption")
    assert len(s.api.sent) == 2


def test_future_schedule():
    plan = dict(
        account="a",
        payee="p",
        next_date="2027-01-01",
        date=dict(start="2027-01-01", frequency="monthly"),
        amount=-100,
    )
    assert not list(recurring.anomalies(plan, [], TODAY))


def test_no_unrequested_schedule_repeat(tmp_path):
    s = build(tmp_path)
    actions.offer(s.store, "key", "schedule", dict(label="Shop"))
    actions.deliver(s)
    s.store.run("update proposal set issued=1")
    actions.deliver(s)
    assert len(s.api.sent) == 1
    assert s.store.run("select state from proposal")[0]["state"] == "expired"


def test_partial_upload_does_not_release_reviews(tmp_path):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    legacy_statement(s)
    c = TestClient(create(s), headers={"origin": s.api.env["PUBLIC_URL"]})
    for full in (False, True):
        s.store.run("update access set created=created-61")
        session = redeem(c, issue(s.store, "upload"))
        data = dict(account="a", session=session)
        if full:
            data.update(start="2026-09-01", end="2026-09-30")
        r = c.post(
            "/access/submit",
            data=data,
            files={
                "files": (
                    "x.csv",
                    b"Date,Amount,Description\n09/01/2026,-10,A\n09/30/2026,-20,B\n",
                )
            },
        )
        assert r.status_code == 200
        assert bool(s.store.run("select * from pause where until is not null")) == full


def test_unknown_rule_allows_suggestions_only():
    api = Mock()
    api.lookup.return_value = [
        dict(date="2026-01-01", category="c", imported_payee=TX["merchant"])
    ] * 3
    api.suggest.return_value = {"category": "c", "confidence": 1}
    t = dict(TX)
    policy.category(t, dict(REFS, rules=[dict(conditions=[dict(field="notes")])]), api)
    assert t["category"] is None and t["category_source"] == "AI suggestion"


def test_edit_updates_bank_identity(tmp_path):
    s = build(
        tmp_path,
        False,
        [
            dict(
                TX,
                requires_review=True,
                bank_reference="ref",
                idempotency_source="bank_reference",
                imported_id="bank:a:2026-09-14:-2599:ref",
            )
        ],
    )
    c = TestClient(
        create(s, wake=s.process), headers={"origin": s.api.env["PUBLIC_URL"]}
    )
    session = redeem(c, link(s))
    r = c.post(
        "/access/submit",
        data=dict(session=session, amount="-23.42", merchant="Shop", date="2026-09-15"),
    )
    assert r.status_code == 200
    assert (
        json.loads(s.store.run("select payload from item")[0]["payload"])["imported_id"]
        == "bank:a:2026-09-15:-2342:ref"
    )


def test_later_amount_change_preserves_extraction_score(tmp_path):
    s = build(tmp_path)
    s.store.run("insert into pattern(fingerprint,kind) values('k','purchase')")
    s.store.run(
        "insert into observation(mid,fingerprint,method,differences,external,created) values('abc','k','model','[]','[]',unixepoch())"
    )
    s.store.verify_pattern("abc", ["1.amount_cents"])
    assert s.store.run("select external from observation") == [{"external": "[]"}]
    assert s.store.run("select mid from settlement_change") == [{"mid": "abc"}]


def test_proposal_retry_cap(tmp_path):
    s = build(tmp_path)
    actions.offer(s.store, "key", "schedule", dict(schedule={}, label="Shop"))
    s.store.run("update proposal set state='queued',attempts=7")
    s.api.actual = Mock(side_effect=TimeoutError)
    actions.process(s)
    actions.process(s)
    assert s.store.run("select state,kind from proposal") == [
        dict(state="pending", kind="investigate")
    ]
    s.api.actual.assert_called_once()


def test_bank_reference_inside_generated_identity():
    entry = ledger(TODAY, id="one", imported_id=f"bank:a:{TODAY}:-1500:ref")
    assert list(statements.compare([(TODAY, -1500, "New label", "ref")], [entry])) == [
        "Matched"
    ]


def test_unrecognized_format_with_temporary_hold():
    from test_processor import MAIL

    from budget.rules import prepare

    t = prepare(
        dict(MAIL, text="Temporary hold. Amount may change."),
        dict(transactions=[TX]),
        REFS,
    )[0]
    assert t["state"] == "pending"


def test_summary_dates_and_embedded_references(tmp_path):
    s = build(tmp_path)
    source = parse(
        "wells",
        "summary",
        "account ...1234 Withdrawals Shop A MONEYLINE 261222 123456789 $10.00 Shop B PAYMENT 122126 123456789ABCDE $20.00 As of 12/23/2026",
        "2026-12-23",
    )
    parsed = SimpleNamespace(
        bank="wells",
        kind="summary",
        rows=source,
        mail={"id": "abc"},
        body="",
        key="summary",
    )
    s.store.bindings = Mock(return_value={"a"})

    def run(change=None):
        rows = [
            dict(
                TX,
                index=i,
                merchant=name,
                date=day,
                amount_cents=-1000 * i,
                imported_id=f"gmail:abc:txn:{i}",
                bank_reference="123456789",
                state="ready",
            )
            for i, (name, day) in enumerate(
                [("Shop A", "2026-12-22"), ("Shop B", "2026-12-21")], 1
            )
        ]
        rows[1].update(change or {})
        diff = compare(source, rows)
        policy.enrich(
            s.store,
            parsed,
            Observation("key", "wells", "summary", None, "binding", json.dumps(diff)),
            rows,
            REFS,
        )
        return rows

    assert all(t["state"] == "ready" and t["date"] == "2026-12-23" for t in run())
    for change in [
        dict(amount_cents=-2100),
        dict(merchant="Wrong"),
        dict(merchant="Shop"),
        dict(bank_reference="12345678"),
        dict(date="2026-12-20"),
        dict(bank_reference="999999999"),
        dict(imported_id="gmail:abc:txn:3"),
        dict(state="pending"),
        dict(index=4),
    ]:
        assert all(t["state"] == "pending" for t in run(change))
    s.store.bindings.return_value = set()
    assert all(t["state"] == "pending" for t in run())


def test_verified_later_posting_does_not_reopen(tmp_path):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    x = dict(
        id="posted",
        account="a",
        imported_id=TX["imported_id"],
        date="2026-09-16",
        imported_payee=TX["merchant"],
        amount=TX["amount_cents"],
        cleared=True,
        notes="Gmail message ID: abc; transaction index: 1",
    )
    assert rules.import_conflict(TX, "abc", [x], False)
    for change in [
        dict(notes="Gmail message ID: abc; transaction index: 11"),
        dict(cleared=False),
        dict(imported_payee="Other"),
        dict(account="other"),
        dict(amount=-100),
        dict(date="2026-09-18"),
        dict(error=True),
        dict(is_child=True),
    ]:
        assert rules.import_conflict(TX, "abc", [x | change], True)
    assert rules.import_conflict(TX, "abc", [x, x], True)
    s.api.existing = [x]
    decision(s)
    assert len(s.api.sent) == 1 and s.api.writes == ["notice-1"] and not s.api.posts
    assert s.store.run("select state,decision,outcome from item") == [
        dict(state="completed", decision="approved", outcome="duplicate")
    ]
