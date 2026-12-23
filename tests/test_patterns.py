import json
from unittest.mock import Mock

import pytest

from budget import rules
from budget.learning import Learner, evidence
from budget.patterns import BANKS, identify, learned, parse
from budget.store import Store

DAY = "2026-12-10"
TEXT = "Transaction alert Account Rewards (...1234) Date Dec 10, 2026 at 1:01 PM ET Merchant Corner Shop Amount $23.45"
REFS = {
    "accounts": [{"id": "a", "name": "Rewards"}],
    "categories": [{"id": "c"}],
    "payees": [],
}
RULE = {
    "amount": "Total",
    "merchant": "Payee",
    "date": "Date",
    "suffix": "Card",
    "direction": "purchase",
}
UNKNOWN = "Purchase Card 1234 Date 12/10/2026 Payee Corner Shop Total $23.45"


def mail(n=0):
    return dict(
        id=str(n),
        threadId="t",
        sender=next(b for b in BANKS if BANKS[b] == "chase"),
        subject="You made a $23.45 transaction with Corner Shop",
        text=TEXT,
        date=DAY,
    )


def transaction(n=0):
    return dict(
        index=1,
        merchant="Corner Shop",
        date=DAY,
        amount_cents=-2345,
        account="a",
        category="c",
        bank_reference=None,
        imported_id=f"gmail:{n}:txn:1",
        idempotency_source="gmail_fallback",
        requires_review=False,
        review_classification="none",
    )


@pytest.mark.parametrize(
    "bank,kind,body,expected",
    [
        (
            "capital",
            "purchase",
            "Card ending in 1234 on Dec. 10, 2026, at Shop, a pending authorization or purchase in the amount of $23.45",
            [-2345],
        ),
        (
            "capital",
            "credit",
            "Card...1234 Your credit has posted Hi there, Shop recently credited your account for $23.45 on Dec. 10, 2026.",
            [2345],
        ),
        ("chase", "purchase", TEXT, [-2345]),
        ("chase", "credit", TEXT.replace("Amount", "Credit Amount"), [2345]),
        (
            "citi",
            "purchase",
            "Amount: $23.45 Card Ending In 1234 Merchant Shop Date 12/10/2026 Time 11:00",
            [-2345],
        ),
        (
            "wells",
            "payroll",
            "account ...1234 Deposit amount: $1,023.45 Deposited by: Employer Available balance: $2,000.00",
            [102345],
        ),
        (
            "wells",
            "summary",
            "account ...1234 Deposits Salary $23.45 Withdrawals Store A $1.23 Store B $2.34 As of 12/10/2026",
            [2345, -123, -234],
        ),
        (
            "wells",
            "mobile",
            "To: ...1234 Amount: $23.45 Deposit credit date: 12/10/2026 Available: today Confirmation code: 123",
            [2345],
        ),
        (
            "wells",
            "sent",
            "You sent $23.45 to Someone Date: 12/10/2026 From account: ...1234 Confirmation: REF",
            [-2345],
        ),
        (
            "wells",
            "received",
            "Wells Fargo Alert 01 Someone sent you $23.45 Date: 12/10/2026 Confirmation: REF",
            [2345],
        ),
    ],
)
def test_layouts(bank, kind, body, expected):
    rows = parse(bank, kind, body, DAY)
    assert [r["amount_cents"] for r in rows] == expected
    assert all(r["date"] == DAY for r in rows)


def test_html():
    m = dict(
        mail(),
        sender="alerts@info6.citi.com",
        subject="A $23.45 transaction",
        html="<style>invalid</style><td>Amount:</td><td>$23.45</td> Card Ending In 1234 Merchant Shop Date 12/10/2026 Time 11:00",
    )
    b, k, _, t = identify(m)
    assert parse(b, k, t, DAY)[0]["merchant"] == "Shop"
    assert identify(dict(m, sender="attacker@example.com")) is None


def test_learning(tmp_path):
    db = Store(tmp_path / "test")
    api = Mock()
    learner = Learner(db, api)
    key = identify(mail())[2]

    def save(n, amount=-2345):
        m = mail(n)
        out = {"transactions": [dict(transaction(n), amount_cents=amount)]}
        db.enqueue(m["id"])
        db.save(
            m, rules.prepare(m, out, REFS), learner.observe(learner.prepare(m), out)
        )

    for i in range(10):
        save(i)
    assert db.pattern(key)["status"] == "learning"
    assert not learner.direct(learner.prepare(mail(11)), REFS)
    api.lookup.return_value = [
        dict(
            account="a",
            amount=-2345,
            imported_payee="Corner Shop",
            imported_id=transaction(n)["imported_id"],
            date=DAY,
            notes=f"Gmail message ID: {n}; Gmail thread ID: t; transaction index: 1",
        )
        for n in range(10)
    ]
    learner.reconcile()
    assert db.pattern(key)["status"] == "active"
    assert Store(db.path).pattern(key)["verified"] == 10
    out, observation = learner.direct(learner.prepare(mail(11)), REFS)
    assert out["transactions"][0]["imported_id"] == "gmail:11:txn:1"
    assert observation.method == "direct"
    for body in (
        TEXT.replace("23.45", "25.00"),
        TEXT + " hold",
        TEXT.replace("Shop", "Store"),
        TEXT + " Merchant Another",
    ):
        assert not learner.direct(learner.prepare(dict(mail(11), text=body)), REFS)
    save(12, -2346)
    assert db.pattern(key)["status"] == "investigate"
    assert not learner.direct(learner.prepare(mail(13)), REFS)
    save(13, -2347)
    assert db.pattern(key)["status"] == "disabled"


def test_unknown(tmp_path):
    db = Store(tmp_path / "test")
    api = Mock()
    api.propose.return_value = RULE
    m = dict(mail(), subject="New purchase format", text=UNKNOWN)
    out = {"transactions": [transaction()]}
    learner = Learner(db, api)
    obs = learner.observe(learner.prepare(m), out)
    assert json.loads(obs.rule) == RULE and obs.differences == "[]"
    db.enqueue(m["id"])
    db.save(m, rules.prepare(m, out, REFS), obs)
    learner.observe(learner.prepare(m), out)
    api.propose.assert_called_once()
    assert "Corner Shop" not in str(api.propose.call_args)
    for bad in (
        dict(RULE, amount=".*"),
        dict(RULE, code="anything"),
        dict(RULE, direction="credit"),
    ):
        with pytest.raises(ValueError):
            learned(UNKNOWN, bad)
    with pytest.raises(ValueError):
        learned(UNKNOWN + " Total $1.00", RULE)


def test_evidence():
    assert evidence([transaction()], []) is None
    assert evidence([transaction()], [(1, {})]) is None
    assert evidence([transaction()], [(1, {}), (2, {})]) == ["count"]
    assert "1.account" in evidence(
        [transaction()],
        [(1, dict(imported_id="i", imported_payee="Shop", account="wrong"))],
    )


def test_outside_queue_is_inventory_only(tmp_path):
    db = Store(tmp_path / "test")
    api = Mock()
    api.search.return_value = ["missing"]
    api.read.return_value = dict(
        mail(),
        id="missing",
        sender="capitalone@notification.capitalone.com",
        subject="You have a credit from Shop",
        text="Card...1234 Your credit has posted Hi there, Shop recently credited your account for $23.45 on Dec. 10, 2026.",
    )
    learner = Learner(db, api)
    learner.scout()
    learner.scout()
    assert db.run("select bank,kind,candidates from layout_sample") == [
        dict(bank="capital", kind="credit", candidates=1)
    ]
    assert api.search.call_count == 4 and api.read.call_count == 1
    assert not db.queued()
    api.extract.assert_not_called()
    api.send_review.assert_not_called()
    api.modify.assert_not_called()


def test_no_implied_approval_from_model(tmp_path):
    db = Store(tmp_path / "test")
    learner = Learner(db, Mock())
    for i in range(12):
        m = mail(i)
        out = {"transactions": [transaction(i)]}
        db.enqueue(m["id"])
        db.save(
            m, rules.prepare(m, out, REFS), learner.observe(learner.prepare(m), out)
        )
    assert db.pattern(identify(mail())[2])["status"] == "learning"
    assert not learner.direct(learner.prepare(mail(15)), REFS)


def test_trace_after_commit(tmp_path, caplog):
    import logging

    from budget.log import Formatter, TraceHandler, context

    db = Store(tmp_path / "trace.db")
    learner = Learner(db, Mock())
    m = mail()
    out = {"transactions": [transaction()]}
    db.enqueue(m["id"])
    logger = logging.getLogger("processor")
    caplog.set_level(logging.INFO, logger="processor")
    sink = TraceHandler(db)
    sink.setFormatter(Formatter())
    logger.addHandler(sink)
    try:
        with context(mail_ref="synthetic"):
            db.save(
                m, rules.prepare(m, out, REFS), learner.observe(learner.prepare(m), out)
            )
            db.verify_pattern(m["id"], [])
    finally:
        logger.removeHandler(sink)
        sink.close()
    events = [
        json.loads(r["entry"])["event"]
        for r in db.run("select entry from trace order by rowid")
    ]
    assert events[-3:] == [
        "pattern_validation",
        "pattern_writer_comparison",
        "pattern_validation",
    ]
    assert not any(
        getattr(r, "event", None) == "trace_write_failed" for r in caplog.records
    )


def test_nested_head_content_hidden():
    m = dict(
        mail(),
        sender="alerts@info6.citi.com",
        html="<head><style>hidden</style><title>Amount: $2.00</title></head><body>Amount: $3.45</body>",
    )
    assert identify(m)[3] == "Amount: $3.45"
