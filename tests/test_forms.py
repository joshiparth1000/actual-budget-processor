import re
import time
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from test_access import link
from test_processor import build

from budget import actions, forms
from budget.rules import ZONE
from budget.web import create

SAVE = "/access/submit?review=1"


def setup_form(tmp_path, kinds):
    s = build(tmp_path)
    for i, kind in enumerate(kinds):
        actions.offer(s.store, str(i), kind, dict(label=f"<item {i}>", bank_id=i + 1))
    actions.deliver(s)
    assert s.api.sent[-1].get_content().count("href=") == 1
    wakes = []
    c = TestClient(
        create(s, wake=lambda: wakes.append(True)),
        headers={"Origin": s.api.env["PUBLIC_URL"]},
    )
    token = {"token": link(s)}
    assert "history.replaceState" in c.get("/access").text
    page = c.post("/access", data=token)
    assert page.status_code == 200 and "&lt;item 0&gt;" in page.text
    assert c.post("/access", data=token).status_code == 410
    assert c.post(SAVE, data=dict(token, pick_0="keep")).status_code == 410
    assert token["token"] not in page.text
    return (
        s,
        c,
        {"session": re.search('name="session" value="([^"]+)"', page.text)[1]},
        wakes,
        page.text,
    )


def test_schedule(tmp_path, monkeypatch):
    now = datetime(2026, 12, 22, 12, tzinfo=ZONE).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    s, c, t, w, page = setup_form(tmp_path, ["schedule"] * 4)
    assert page.count("Leave pending") == 4
    data = dict(t, pick_0="create", pick_1="keep", pick_2="later", pick_3="")
    saved = c.post(SAVE, data=data)
    assert saved.status_code == 200 and "Monday" in saved.text
    actions.deliver(s)
    assert len(s.api.sent) == 1
    assert (
        s.store.run("select due from proposal where id='2'")[0]["due"] == now + 604800
    )
    assert (
        s.store.run("select due from proposal where id='3'")[0]["due"]
        == datetime(2026, 12, 28, 8, 15, tzinfo=ZONE).timestamp()
    )
    assert c.post(SAVE, data=data).status_code == 410
    assert w == [True]
    assert [
        r["state"] for r in s.store.run("select state from proposal order by id")
    ] == [
        "queued",
        "ignored",
        "pending",
        "pending",
    ]
    assert s.store.run("select issued from proposal where id='3'")[0]["issued"] is None
    assert c.post(SAVE, data=dict(t, pick_3="keep")).status_code == 410
    assert not s.api.writes


def test_statement(tmp_path):
    s, c, t, w, page = setup_form(
        tmp_path, ["missing", "missing", "correction", "investigate"]
    )
    assert "Select 2 eligible imports" in page
    for bad in [dict(pick_2="add"), dict(pick_4="keep")]:
        assert c.post(SAVE, data=dict(t, pick_0="add", **bad)).status_code == 409
    s.store.run("update proposal set version=2 where id='2'")
    assert c.post(SAVE, data=dict(t, pick_0="add", pick_2="correct")).status_code == 409
    assert not w and not s.store.run(
        "select * from proposal where decision is not null"
    )
    assert c.post(SAVE, data=dict(t, pick_0="add", pick_3="keep")).status_code == 200
    s.store.run("update review_form set expires=0")
    assert c.post(SAVE, data=dict(t, pick_1="add")).status_code == 410


def test_form_bound_to_recipient_and_origin(tmp_path):
    s, c, t, w, _ = setup_form(tmp_path, ["schedule"] * 2)
    data = dict(t, pick_0="keep")
    assert (
        c.post(SAVE, data=data, headers={"Origin": "https://other.example"}).status_code
        == 403
    )
    assert c.post(SAVE, data=dict(data, session=t["session"] + "x")).status_code == 410
    s.api.env["REVIEW_TO"] = "another@example.org"
    assert c.post(SAVE, data=data).status_code == 410
    assert not w


def test_abandoned_form(tmp_path, monkeypatch):
    now = datetime(2026, 12, 22, 12, tzinfo=ZONE).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    s, c, t, w, _ = setup_form(tmp_path, ["schedule"] * 2)
    old = link(s)
    now += 901
    assert c.post(SAVE, data=dict(t, pick_0="keep")).status_code == 410
    actions.deliver(s)
    assert len(s.api.sent) == 1
    now = datetime(2026, 12, 28, 8, 15, tzinfo=ZONE).timestamp()
    actions.deliver(s)
    assert old != link(s)
    assert c.post("/access", data={"token": old}).status_code == 410
    assert c.post("/access", data={"token": link(s)}).status_code == 200


def test_unopened_expiry(tmp_path, monkeypatch):
    s = build(tmp_path)
    for key in ("a", "b"):
        actions.offer(s.store, key, "schedule", dict(label=key))
    before = time.time()
    actions.deliver(s)
    expires = s.store.run("select expires from review_form")[0]["expires"]
    assert before + 86400 <= expires <= time.time() + 86400
    c = TestClient(create(s), headers={"Origin": s.api.env["PUBLIC_URL"]})
    monkeypatch.setattr(time, "time", lambda: expires)
    assert c.post("/access", data={"token": link(s)}).status_code == 410


def test_upgrade_retires_reusable_links(tmp_path):
    from budget.store import Store

    s, c, t, w, _ = setup_form(tmp_path, ["schedule"] * 2)
    old = link(s)
    s.store.run("alter table review_form drop column session")
    s.store = Store(s.store.path, s.store.mode)
    assert c.post("/access", data={"token": old}).status_code == 410
    actions.deliver(s)
    assert link(s) != old
    assert c.post("/access", data={"token": link(s)}).status_code == 200


def test_cleanup_retry(tmp_path, monkeypatch):
    now = datetime(2026, 12, 22, 12, tzinfo=ZONE).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    s = build(tmp_path)
    for key in ("a", "b"):
        actions.offer(s.store, key, "schedule", dict(label=key))
    actions.deliver(s)
    calls = []

    def cleanup(mid, subject, token):
        calls.append((mid, subject, token))
        if len(calls) == 1:
            raise TimeoutError
        return "trashed"

    s.api.trash_expired_form = cleanup
    actions.deliver(s)
    assert not calls
    now += 86400
    for _ in range(3):
        actions.deliver(s)
    assert (
        calls == [(f"notice-{len(s.api.sent)}", s.api.sent[-1]["Subject"], link(s))] * 2
    )
    assert not s.store.run("select * from review_form")
    assert not s.store.run("select * from proposal where decision is not null")

    assert len(s.api.sent) == 1
    monday = datetime(2026, 12, 28, 8, 15, tzinfo=ZONE).timestamp()
    assert s.store.run("select distinct version,due from proposal") == [
        dict(version=2, due=monday)
    ]
    old = link(s)
    now = monday - 1
    actions.deliver(s)
    assert len(s.api.sent) == 1
    now = monday
    actions.deliver(s)
    actions.deliver(s)
    assert len(s.api.sent) == 2 and link(s) != old
    assert not s.api.writes


def test_monday_cutoff():
    monday = datetime(2026, 12, 28, 8, 15, tzinfo=ZONE)
    assert forms.monday_review(monday.timestamp() - 1) == monday.timestamp()
    assert (
        forms.monday_review(monday.timestamp() + 1)
        == (monday + timedelta(days=7)).timestamp()
    )


def test_weekly_retry_only_pending_schedule_members(tmp_path):
    s = build(tmp_path)
    for key, kind in zip(
        "abcd", ["schedule", "schedule", "missing", "missing"], strict=True
    ):
        actions.offer(s.store, key, kind, dict(label=key))
    actions.deliver(s)
    s.api.trash_expired_form = lambda *args: "trashed"
    s.store.run("update proposal set state='ignored' where id='a'")
    s.store.run("update review_form set expires=0")
    forms.expire(s)
    assert s.store.run("select id from proposal where issued is null") == [dict(id="b")]


def test_save_all_pending_at_monday_cutoff(tmp_path, monkeypatch):
    now = datetime(2026, 12, 28, 8, 15, tzinfo=ZONE).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    s, c, t, _, _ = setup_form(tmp_path, ["schedule"] * 2)
    assert c.post(SAVE, data=t).status_code == 200
    actions.deliver(s)
    assert len(s.api.sent) == 1
    now += 604800
    actions.deliver(s)
    assert len(s.api.sent) == 2


def test_statement_skips_still_reissued(tmp_path):
    s, c, t, _, _ = setup_form(tmp_path, ["missing"] * 2)
    assert c.post(SAVE, data=t).status_code == 200
    actions.deliver(s)
    assert len(s.api.sent) == 2
