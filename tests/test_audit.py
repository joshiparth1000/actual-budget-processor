import pytest
from test_processor import MAIL, REFS, TX, Fake, build, poll

from budget import rules


def posted(**changes):
    return (
        dict(
            id="posted",
            account="a",
            date=TX["date"],
            amount=TX["amount_cents"],
            imported_payee=TX["merchant"],
            imported_id=TX["imported_id"],
            notes="Gmail message ID: abc; transaction index: 1",
            cleared=True,
        )
        | changes
    )


def test_conflicting_evidence():
    tx = dict(TX, bank_reference="KNOWN")
    for row in [
        posted(imported_id="bank:a:2026-09-14:-2599:OTHER", notes=""),
        posted(imported_id="other", amount=-2100),
    ]:
        assert rules.match(tx, "abc", [row], REFS, True)[0] == "review"


def test_readback_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(
        Fake,
        "lookup",
        lambda self, *args: (
            [posted(), posted(id="dup", amount=-900)] if self.posts else []
        ),
    )
    s = build(tmp_path, True)
    assert len(s.api.posts) == 1 and s.store.pending(1)
    assert "abc" not in s.api.writes


def test_shifted_post_write(tmp_path, monkeypatch):
    def lookup(self, account, start, end):
        return (
            [posted(date="2026-09-16")]
            if self.posts and start <= "2026-09-16" <= end
            else []
        )

    monkeypatch.setattr(Fake, "lookup", lookup)
    s = build(tmp_path, True)
    assert len(s.api.posts) == 1 and s.store.pending(1)


def test_prepare_identity():
    for changes in [
        dict(imported_id="gmail:other:txn:7"),
        dict(imported_id="bank:a:2026-09-14:-10:ref", bank_reference="ref"),
        dict(amount_cents=0),
    ]:
        tx = rules.prepare(MAIL, dict(transactions=[TX | changes]), REFS)[0]
        assert tx["state"] == "pending"
    assert not rules.valid(TX, dict(REFS, accounts=[dict(id="a", closed=True)]))


@pytest.mark.parametrize("live", [False, True])
def test_verified_before_notify(tmp_path, monkeypatch, live):
    monkeypatch.setattr(Fake, "lookup", lambda *args: [posted()])
    s = build(tmp_path, live, [dict(TX, requires_review=True)])
    assert not s.api.sent and not s.api.posts
    assert s.store.run("select state,outcome,decision from item") == [
        dict(state="completed", outcome="duplicate", decision=None)
    ]
    if not live:
        assert s.store.run("select verdict from prediction") == [dict(verdict="review")]


def test_posted_after_notification(tmp_path):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    s.api.existing = [posted()]
    poll(s)
    assert len(s.api.sent) == 1 and s.api.writes == ["notice-1"]
    assert not s.store.pending(1)


def test_unrelated_clear(tmp_path):
    assert not rules.due(
        posted(cleared=False, transfer_id="other", notes="Auto clear on: 2000-01-01"),
        "2026-12-23",
    )
    s = build(tmp_path, True)
    s.api.existing = [
        posted(cleared=False, amount=1000, notes="Auto clear on: 2000-01-01")
    ]
    s.clear()
    assert "PATCH" not in s.api.writes


def test_operational_signals_and_replay(tmp_path):
    from budget.jobs import retry
    from budget.metrics import Metrics

    s = build(tmp_path)
    m = Metrics()
    assert "never_polled 1" in m.render(s.store)
    m.enabled = True
    m.record("job_finished", {"job": "poll"})
    assert "never_polled 0" in m.render(s.store)
    s.store.run("insert into failed_job values(1,'extract','xyz','worker',1,'Timeout')")
    assert retry(s.store, 1) and not retry(s.store, 1)
    assert len(s.store.run("select * from work where target='xyz'")) == 1


def test_original_fields_in_window(tmp_path):
    import json

    from budget.trace import timeline
    from tools.compare import FIELDS, compare

    s = build(tmp_path)
    s.store.run("update mail set created=10")
    original = s.store.run("select payload from item")[0]["payload"]
    s.store.run(
        "insert into audit(item,stamp,event,detail) values(1,10,'edited',?)",
        (original,),
    )
    s.store.run("update item set payload=json_set(payload,'$.merchant','edited')")
    base = {k: json.loads(original).get(k) for k in FIELDS} | dict(
        mid="abc", index=1, observed_at=10, verdict="import"
    )
    result = compare(s.store.path, [base, dict(base, observed_at=20)], start=10, end=20)
    assert result["edited_items"] == 1 and result["outcomes"] == {"matched": 1}
    assert not compare(s.store.path, [base], start=11, end=20)["outcomes"]
    assert original not in str(list(timeline(s.store.path, item=1)))


def test_open_during_interrupted_delivery(tmp_path, monkeypatch):
    from budget import actions, forms

    s = build(tmp_path)
    for key in ("one", "two"):
        actions.offer(s.store, key, "schedule", dict(label=key))

    def interrupt(identifier, *args):
        key = identifier.removeprefix("review_")
        forms.render(s, forms.token_for(s, key), "nonce")
        raise TimeoutError

    monkeypatch.setattr(s.reviews, "message", interrupt)
    with pytest.raises(TimeoutError):
        actions.deliver(s)
    assert s.store.run("select session from review_form")[0]["session"]
    assert (
        actions.reserve_delivery(s, "schedule")["id"]
        == s.store.run("select id from review_form")[0]["id"]
    )
