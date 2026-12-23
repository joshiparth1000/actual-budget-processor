import json
from unittest.mock import Mock

import pytest
from test_patterns import REFS, mail, transaction

from budget import policy, rules, validation
from budget.learning import Learner, compare
from budget.log import ref
from budget.metrics import Metrics
from budget.patterns import BANKS
from budget.store import Store
from tools.compare import compare as report


def sample(tmp_path):
    db = Store(tmp_path / "test.db")
    api = Mock()
    learner = Learner(db, api)
    m = mail()
    out = dict(transactions=[transaction()])
    db.enqueue(m["id"])
    db.save(m, rules.prepare(m, out, REFS), learner.observe(learner.prepare(m), out))
    return db, learner


@pytest.mark.parametrize("verified", [True, False])
def test_legacy_validation(tmp_path, verified):
    db, learner = sample(tmp_path)
    db.run("delete from validation_event")
    db.run(
        """update observation set validation_version=1,created=1,checked=3,external='["1.amount_cents"]'"""
    )
    if verified:
        db.run(
            "insert into trace values(2,?,null,?)",
            (
                ref("0"),
                json.dumps(dict(event="pattern_writer_comparison", differences=[])),
            ),
        )
    before = db.run("select * from item")
    validation.replay(learner)
    count = len(db.run("select * from validation_event"))
    validation.replay(learner)
    assert count == len(db.run("select * from validation_event"))
    assert not learner.api.mock_calls
    assert before == db.run("select * from item")
    assert db.run("select status from pattern")[0]["status"] == (
        "learning" if verified else "investigate"
    )
    assert bool(db.run("select * from ledger_change")) == verified
    assert (
        db.run("select external from validation_event where stage='before_replay'")[0][
            "external"
        ]
        == '["1.amount_cents"]'
    )
    stats = report(db.path, [])
    assert (
        stats["message_validation"][
            "current_aligned" if verified else "current_different"
        ]
        == 1
    )
    assert "slot=" in Metrics().render(db)


def test_subsequent_edits_and_changed_identity(tmp_path):
    db, learner = sample(tmp_path)
    row = dict(id="a", category="grocery", payee="shop")
    db.verify_pattern("0", [], observed=[(1, row)])
    db.verify_pattern(
        "0",
        ["1.amount_cents", "1.merchant"],
        observed=[(1, dict(row, category="food", payee="new", is_parent=True))],
    )
    assert {r["kind"] for r in db.run("select kind from ledger_change")} == {
        "category",
        "payee",
        "split",
        "amount",
        "merchant",
    }
    assert db.run("select external from observation")[0]["external"] == "[]"
    db.verify_pattern("0", ["1.amount_cents"], observed=[(1, dict(row, id="changed"))])
    assert db.run("select status from pattern")[0]["status"] == "investigate"


def test_replay_failure_isolated(tmp_path):
    db, learner = sample(tmp_path)
    db.run("update pattern set kind='summary',bank='wells'")
    learner.api.read.side_effect = TimeoutError
    validation.replay(learner)
    validation.replay(learner)
    learner.api.read.assert_called_once()
    assert db.run("select replay_after from observation")[0]["replay_after"] > 0
    assert not db.run("select * from validation_event where stage='replay'")


def test_summary_replay(tmp_path):
    db, learner = sample(tmp_path)
    body = "account ...1234 Withdrawals PURCHASE AUTHORIZED ON 12/20 Shop Mart 123 456 NORTH RD AZ A123456789012345 CARD 6789 $20.00 CHASE CREDIT CRD AUTOPAY 261222 123456789012345 SAMPLE USER $30.00 As of 12/22/2026"
    m = dict(
        mail(1),
        sender=next(addr for addr, bank in BANKS.items() if bank == "wells"),
        subject="Your account update is here",
        text=body,
        date="2026-12-22",
    )

    parsed = learner.prepare(m)
    rows = [
        dict(
            transaction(1),
            date="2026-12-20",
            merchant="Shop Mart 123",
            bank_reference="A123456789012345",
            amount_cents=-2000,
            imported_id="bank:a:2026-12-20:-2000:A123456789012345",
            idempotency_source="bank_reference",
            state="ready",
        ),
        dict(
            transaction(1),
            index=2,
            merchant="Chase Credit Card Autopay",
            date="2026-12-22",
            imported_id="gmail:1:txn:2",
            amount_cents=-3000,
            state="ready",
        ),
    ]
    diff = compare(parsed.rows, rows)
    assert policy.summary_dates(parsed, rows, diff) == ["2026-12-20", "2026-12-22"]
    for change in [
        dict(merchant="Shop"),
        dict(bank_reference="A123456789012344"),
        dict(date="2026-12-21"),
        dict(amount_cents=-1),
        dict(imported_id="gmail:other:txn:1"),
    ]:
        assert not policy.summary_dates(parsed, [rows[0] | change, rows[1]], diff)
    obs = learner.observe(parsed, dict(transactions=rows))
    db.run("update observation set binding=?,external='[]'", (obs.binding,))
    db.enqueue("1")
    db.save(m, rows, obs)
    db.run(
        """update observation set parser_version=1,validation_version=1,external='["1.imported_id"]' where mid='1'"""
    )
    learner.api.read.return_value = m
    validation.replay(learner)
    learner.api.read.assert_called_once_with("1")
    assert db.run("select differences,external from observation where mid='1'") == [
        dict(differences="[]", external='["1.imported_id"]')
    ]
    assert db.pattern(parsed.key)["status"] == "investigate"
    assert 'reason="import_id"' in Metrics().render(db)


def test_upgrade_and_restart(tmp_path):
    db, learner = sample(tmp_path)
    initial = db.run("select * from item")
    db.run("drop table validation_event")
    db.run("drop table ledger_change")
    for column in (
        "parser_version",
        "validation_version",
        "replay_after",
        "ledger_baseline",
    ):
        db.run(f"alter table observation drop column {column}")
    learner.store = Store(db.path)
    validation.replay(learner)
    first = db.run("select * from validation_event")
    assert [r["stage"] for r in first] == ["before_replay", "replay"]
    learner.store = Store(db.path)
    validation.replay(learner)
    assert first == db.run("select * from validation_event")
    assert initial == db.run("select * from item")
    assert not learner.api.mock_calls


def test_linked_children_count_once(tmp_path):
    db, learner = sample(tmp_path)
    row = dict(
        id="posted",
        account="a",
        amount=-2345,
        imported_id="gmail:0:txn:1",
        imported_payee="Corner Shop",
        date="2026-12-10",
        notes="Gmail message ID: 0; Gmail thread ID: t; transaction index: 1",
    )
    learner.api.lookup.return_value = [row]
    learner.reconcile()
    db.run("update validation_retry set next_check=0")
    learner.api.lookup.return_value = [
        dict(row, is_parent=True),
        dict(row, id="a", amount=-2000, parent_id="posted"),
        dict(row, id="b", amount=-345, parent_id="posted"),
    ]
    learner.reconcile()
    assert db.run("select kind from ledger_change") == [dict(kind="split")]
    assert db.run("select external from observation") == [dict(external="[]")]


def test_dashboard_and_untrusted_labels(tmp_path, monkeypatch):
    from tools import monitoring

    db, _ = sample(tmp_path)
    db.run("update pattern set bank='private_data',kind='private_data'")
    assert "private_data" not in Metrics().render(db)
    monkeypatch.setattr(monitoring, "ROOT", tmp_path)
    for folder in ("dashboards", "alerts"):
        (tmp_path / folder).mkdir()
    monitoring.generate()
    dashboard = json.loads((tmp_path / "dashboards/processor.json").read_text())
    alerts = json.loads((tmp_path / "alerts/processor.json").read_text())
    assert len({p["id"] for p in dashboard["panels"]}) == len(dashboard["panels"])
    assert "kubelet_volume" in next(
        r["expr"]
        for r in alerts["groups"][0]["rules"]
        if r["alert"] == "BudgetVolumeFull"
    )
