from fastapi.testclient import TestClient
from test_access import link
from test_processor import build

from budget import actions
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
    assert "form.submit()" in c.get("/access").text
    page = c.post("/access", data=token)
    assert page.status_code == 200 and "&lt;item 0&gt;" in page.text
    return s, c, token, wakes, page.text


def test_schedule(tmp_path):
    s, c, t, w, page = setup_form(tmp_path, ["schedule"] * 4)
    assert page.count("Leave pending") == 4
    data = dict(t, pick_0="create", pick_1="keep", pick_2="later", pick_3="")
    assert c.post(SAVE, data=data).status_code == 200
    assert c.post(SAVE, data=data).status_code == 409
    assert w == [True]
    assert [
        r["state"] for r in s.store.run("select state from proposal order by id")
    ] == [
        "queued",
        "ignored",
        "pending",
        "pending",
    ]
    assert c.post("/access", data=t).text.count("Leave pending") == 1
    assert c.post(SAVE, data=dict(t, pick_3="keep")).status_code == 200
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
    assert c.post("/access", data=t).status_code == 410


def test_form_bound_to_recipient_and_origin(tmp_path):
    s, c, t, w, _ = setup_form(tmp_path, ["schedule"] * 2)
    data = dict(t, pick_0="keep")
    assert (
        c.post(SAVE, data=data, headers={"Origin": "https://other.example"}).status_code
        == 403
    )
    assert c.post(SAVE, data=dict(data, token=t["token"] + "x")).status_code == 403
    s.api.env["REVIEW_TO"] = "another@example.org"
    assert c.post(SAVE, data=data).status_code == 403
    assert not w
