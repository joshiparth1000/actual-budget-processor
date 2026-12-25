"""Cross-component regression checks using only synthetic accounts and local SQLite."""

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from test_access import choices, issue, redeem, statement_page
from test_features import TODAY, ledger
from test_processor import build

from budget import actions, forms, receipt, recurring, statements
from budget.metrics import Metrics
from budget.reconciliation import tax_groups
from budget.web import create
from budget.work import Queue


def test_heartbeat_does_not_keep_abandoned_job_alive(tmp_path):
    s = build(tmp_path)
    q = Queue(s)
    q.put("decision")
    row = q.claim("writer")

    def execute(row):
        s.store.run("update work set lease=unixepoch()+10")
        q.renew()
        assert s.store.run("select lease-unixepoch() as left from work")[0]["left"] > 90

    with (
        patch.object(q, "execute", execute),
        patch.object(q, "finish", side_effect=RuntimeError),
    ):
        q.perform(row)
    assert not q.active
    s.store.run("update work set lease=unixepoch()+10")
    q.renew()
    assert s.store.run("select lease-unixepoch() as left from work")[0]["left"] <= 10
    s.store.run("update work set lease=0")
    assert q.claim("writer")["attempt"] == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"date": (TODAY + timedelta(days=1)).isoformat()},
        {"payee": "other"},
        {"imported_payee": "Changed"},
        {"category": "new"},
        {"reconciled": True},
    ],
)
def test_stale_correction_never_patches(tmp_path, changes):
    s = build(tmp_path, True)
    x = ledger(TODAY, id="one", imported_id="ref")
    _, kind, p = next(
        statements.discrepancies("a", [(TODAY, -1600, "Shop", "ref")], [x])
    )
    assert kind == "correction"
    s.api.existing = [dict(x, **changes)]
    s.api.actual = Mock()
    assert actions.apply_statement(s, kind, p) == "conflict"
    s.api.actual.assert_not_called()


def test_complete_comparison_retires_ledger_only(tmp_path):
    s = build(tmp_path)
    c = TestClient(create(s), headers={"Origin": s.api.env["PUBLIC_URL"]})
    s.api.existing = [
        ledger(TODAY, id="one"),
        dict(ledger(TODAY, -2400, id="two"), imported_payee="Second"),
    ]
    data = f"Date,Amount,Description\n{TODAY},-15,Shop\n"
    for pending in [1, 0]:
        s.store.run("update access set created=0")
        token = redeem(c, issue(s.store, "upload"))
        resp = c.post(
            "/access/submit",
            data=dict(account="a", session=token, start=str(TODAY), end=str(TODAY)),
            files={"files": ("test.csv", data.encode())},
        )
        assert resp.status_code == 200
        assert (
            len(s.store.run("select id from proposal where " + forms.STATEMENT_PENDING))
            == pending
        )
        data += f"{TODAY},-24,Second\n"


def test_statement_copies_and_ledger_dedup(tmp_path):
    line = statements.Line(TODAY, -1500, "Shop", "")
    x = ledger(TODAY, id="x")
    pairs = list(statements.matches([line], [x, x]))
    table = forms.comparison_table([line], [x, x], pairs, None)
    assert (
        "1 statement entries · 1 in Actual" in table
        and "Net</th><td>-$15.00</td><td>-$15.00</td><td>$0.00" in table
    )
    with pytest.raises(ValueError):
        list(statements.matches([line], [x, dict(x, amount=-1600)]))
    s = build(tmp_path)
    c = TestClient(create(s), headers={"Origin": s.api.env["PUBLIC_URL"]})
    data = b"Date,Description,Amount\n2026-01-01,Store,-12\n2026-01-01,Store,-12\n"
    page = statement_page(s, c, data)
    assert len(set(choices(page)[1])) == 2
    assert 'value="add"' not in page


def test_rejected_pair_is_not_imported(tmp_path):
    s = build(tmp_path)
    c = TestClient(create(s), headers={"Origin": s.api.env["PUBLIC_URL"]})
    s.api.existing = [ledger(TODAY, id="first")]
    data = f"Date,Description,Amount\n{TODAY},Shop,-18\n".encode()
    session, fields = choices(statement_page(s, c, data))
    assert (
        c.post(
            "/access/submit?review=1", data={"session": session, fields[0]: "different"}
        ).status_code
        == 200
    )
    page = statement_page(s, c, data)
    assert "ruled out" in page and 'value="add"' not in page
    s.api.existing.append(ledger(TODAY, -1800, id="second"))
    assert "1 of 1 matched" in statement_page(s, c, data)
    assert not s.api.writes


def test_chain_needs_three_passes():
    entries = [ledger(TODAY + timedelta(days=i), id=str(i)) for i in [0, 2, 4]]
    rows = [
        statements.Line(TODAY + timedelta(days=i), -1500, "Shop", "") for i in [0, 1, 3]
    ]
    pairs = list(statements.matches(rows, entries))
    assert [x["id"] for status, x in pairs if status == "Matched"] == ["0", "2", "4"]


def test_explicit_tax_groups_survive_search_limit():
    items = [receipt.Item(name="sample", cents=100, tax_code=str(i)) for i in range(10)]
    a = receipt.Adjustment(kind="tax", rate=1, cents=5)
    b = receipt.Adjustment(kind="tax", rate=2, cents=2, tax_code="9")
    for adj in [[a, b], [b, a]]:
        assert tax_groups(receipt.Draft(items=items, adjustments=adj), [100] * 10) == {
            adj.index(b): {9}
        }


def test_scan_isolates_invalid_schedule_and_offline_account(tmp_path):
    s = build(tmp_path)
    s.api.references = lambda: dict(
        accounts=[dict(id=x, name=x) for x in ("offline", "other")], payees=[]
    )
    s.api.lookup = Mock(side_effect=[TimeoutError(), []])
    today = recurring.datetime.now(recurring.ZONE).date()
    good = dict(
        account="other",
        payee="p",
        id="ok",
        name="demo",
        amount=-40,
        next_date=str(today - timedelta(days=4)),
    )
    s.api.actual = Mock(return_value=[dict(good, next_date="invalid"), good])
    recurring.scan(s)
    assert s.store.run("select kind from proposal") == [dict(kind="exception")]


def test_metrics_queries_and_retention(tmp_path):
    s = build(tmp_path)
    with patch.object(s.store, "run", wraps=s.store.run) as run:
        assert "budget_processor_queue_depth 0" in Metrics().render(s.store)
        assert run.call_count == 2
    s.store.run(
        "insert into statement_file values('a','old',1),('a','new',unixepoch())"
    )
    for event in ["edited", "approved", "retry needed"]:
        s.store.run("insert into audit(item,stamp,event) values(1,1,?)", (event,))
    s.store.run("update item set state='completed'")
    s.store.run(
        "insert into notice(item,nonce,created,cleaned) values(1,'clean',1,1),(1,'pending',1,null)"
    )
    for external in [None, "[]", "[]", "[]"]:
        s.store.run(
            "insert into validation_event(mid,stamp,external) values('sample',1,?)",
            (external,),
        )
    s.store.prune_history()
    assert s.store.run("select hash from statement_file") == [dict(hash="new")]
    assert len(s.store.run("select * from validation_event where mid='sample'")) == 3
    assert {
        x["event"] for x in s.store.run("select event from audit where stamp=1")
    } == {"edited", "approved"}
    assert s.store.run("select nonce from notice where created=1") == [
        dict(nonce="pending")
    ]


def test_projection_saved_and_posted_actions(tmp_path):
    s = build(tmp_path)
    c = TestClient(create(s), headers={"Origin": s.api.env["PUBLIC_URL"]})
    s.api.existing = [ledger(TODAY, id="first")]
    data = f"Date,Description,Amount\n{TODAY},Shop,-17\n{TODAY},Missing,-8\n{TODAY},Credit,5\n".encode()
    page = statement_page(s, c, data)
    assert 'data-statement="2000" data-actual="1500" data-saved="0"' in page
    session, fields = choices(page)
    assert len(fields) == 3
    result = c.post(
        "/access/submit?review=1",
        data={
            "session": session,
            fields[0]: "correct",
            fields[1]: "add",
            fields[2]: "add",
        },
    )
    assert 'data-submitted-change="500"' in result.text
    assert 'data-saved="0"' in statement_page(s, c, data)
    actions.process(s)
    page = statement_page(s, c, data)
    assert 'data-saved="500"' in page and "Saved dry-run changes (3)" in page
    s.api.existing[0]["amount"] = -1700
    assert 'data-actual="1700" data-saved="300"' in statement_page(s, c, data)
    s.store.run(
        "update proposal set state='inline',kind='investigate' where decision='add'"
    )
    assert 'data-saved="0"' in statement_page(s, c, data)
    assert not s.api.writes


def test_cutoff_only_unmatched_purchases_on_partial_export():
    later = TODAY + timedelta(days=2)
    line = statements.Line(TODAY, -1500, "Shop", "", later)
    rows = [
        ledger(later, id="first"),
        dict(ledger(later, -400, id="late"), imported_payee="<Late>"),
        ledger(later, 200, id="credit"),
        ledger(later, -300, id="transfer", transfer_id="ref"),
    ]
    pairs = list(statements.matches([line], rows))
    partial = forms.comparison_table([line], rows, pairs, None)
    assert 'data-cutoff="400"' in partial and "Possible cutoff charges (1)" in partial
    assert "&lt;Late&gt;" in partial and "<Late>" not in partial
    full = forms.comparison_table(
        [line], rows, pairs, (TODAY.isoformat(), later.isoformat())
    )
    assert 'data-cutoff="0"' in full and "Possible cutoff charges" not in full
