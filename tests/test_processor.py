import base64
import html
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from budget import rules
from budget.clients import Clients
from budget.integrations.gmail import decode
from budget.log import Formatter
from budget.processor import Service
from budget.store import Store, sign
from budget.web import create, normalize

MAIL = {
    "id": "abc",
    "threadId": "source",
    "date": "2026-09-14T20:15:00-07:00",
    "subject": "purchase",
}
REFS = {
    "accounts": [{"id": "a", "name": "checking"}],
    "categories": [{"id": "c"}],
    "payees": [],
}
TX = {
    "index": 1,
    "account": "a",
    "category": "c",
    "merchant": "Some Shop",
    "amount_cents": -2599,
    "bank_reference": None,
    "imported_id": "gmail:abc:txn:1",
    "date": "2026-09-14",
    "requires_review": False,
    "review_reason": None,
    "review_classification": "none",
    "message": "alert",
}
KEY = b"x" * 32


class Fake:
    env = {"REVIEW_TO": "user@example.org", "PUBLIC_URL": "https://review.example.org"}

    def __init__(self, live, rows):
        self.live = live
        self.rows = rows
        self.sent = []
        self.writes = []
        self.existing = []
        self.posts = []

    def search(self, q):
        return [] if "in:sent" in q else ["abc"]

    def modify(self, *args, **kw):
        self.writes.append(args)

    def trash_dry_review(self, mid, source, approve, deny):
        assert mid != source
        self.writes.append(mid)
        return "trashed"

    def trash_message(self, tid):
        self.writes.append(tid)

    def references(self):
        return REFS

    def read(self, mid):
        return MAIL

    def extract(self, mail, refs):
        return {"transactions": self.rows}

    def lookup(self, *args):
        return self.existing

    def send_review(self, msg):
        self.sent.append(msg)
        return {"id": f"notice-{len(self.sent)}", "threadId": "reviews"}

    def actual(self, path, method="GET", json=None):
        if method == "GET":
            return REFS["accounts"]
        self.writes.append(method)
        if method == "PATCH":
            return
        self.posts.append(json)
        for t in json["transactions"]:
            self.existing.append(dict(t, id="saved"))
        return {"added": ["saved"]}


def poll(service):
    """Synchronously drain the actual worker jobs in a deterministic order."""
    from budget.work import Queue

    q = Queue(service)
    q.put("poll")
    for lane in (
        "discovery",
        "extract",
        "writer",
        "notice",
        "cleanup",
        "reconcile",
        "learn",
    ):
        while row := q.claim(lane):
            q.perform(row)


def build(tmp_path, live=False, rows=None):
    api = Fake(live, rows or [TX])
    s = Service(Store(tmp_path / "test.db", "live" if live else "dry-run"), api, KEY)
    poll(s)
    return s


def decision(s, which=0):
    link = html.unescape(
        re.findall('href="([^"]+)"', s.api.sent[-1].get_content())[which]
    )
    client = TestClient(create(s, wake=s.process))
    r = client.get(link)
    assert "submit()" in r.text and r.headers["cache-control"] == "no-store"
    assert s.store.run("select state from item where idx=1")[0]["state"] == "pending"
    data = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
    path = "/webhook/activebudget-review-decision"
    assert r.text.index("history.replaceState") < r.text.index("submit()")
    for expected in (200, 409):
        response = client.post(path, data=data, follow_redirects=False)
        assert response.status_code == 303
        location = response.headers["location"]
        assert data["token"] not in location
        for _ in range(2):
            page = client.get(location)
            assert page.status_code == expected and "<form" not in page.text
        assert client.get(location + "x").status_code == 410
    assert client.get(path).status_code == 410


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("choice", [0, 1])
def test_one_click(tmp_path, live, choice, monkeypatch):
    from datetime import datetime

    class Daytime(datetime):
        @classmethod
        def fromtimestamp(cls, value, tz=None):
            return datetime.fromtimestamp(value, tz).replace(hour=12)

    monkeypatch.setattr("budget.store.datetime", Daytime)
    s = build(tmp_path, live, [dict(TX, requires_review=True)])
    assert len(s.api.sent) == 1
    assert ("DRY RUN" in s.api.sent[0]["subject"]) != live
    s.notify()
    assert len(s.api.sent) == 1
    s.store.run("update notice set sent=sent-7201")
    s.notify()
    assert len(s.api.sent) == 1
    s.store.run("update notice set sent=sent-14400")
    s.notify()
    assert len(s.api.sent) == 2 and "Reminder:" in s.api.sent[-1]["subject"]
    decision(s, choice)
    s.notify()
    assert len(s.api.sent) == 2
    item = s.store.run("select * from item")[0]
    assert item["decision"] == ("ignored" if choice else "approved")
    assert item["state"] == "completed"
    if live:
        assert len(s.api.posts) == int(not choice)
        assert s.api.writes.count("notice-1") == s.api.writes.count("notice-2") == 1
        assert s.api.writes[-1] == "abc"
    else:
        assert s.api.writes == ["notice-1", "notice-2"]
        assert not s.api.posts
        assert s.store.run("select verdict from prediction") == [{"verdict": "review"}]


def test_normal(tmp_path):
    s = build(tmp_path, True)
    poll(s)
    assert len(s.api.posts) == 1 and not s.api.sent
    assert (
        s.api.posts[0]["transactions"][0]["notes"]
        == "Gmail message ID: abc; Gmail thread ID: source; transaction index: 1"
    )
    assert s.api.writes[-1] == "abc"


def test_mixed(tmp_path):
    s = build(
        tmp_path,
        True,
        [TX, dict(TX, index=2, imported_id="gmail:abc:txn:2", requires_review=True)],
    )
    assert len(s.api.sent) == len(s.api.posts) == 1
    assert "abc" not in s.api.writes
    assert [x["state"] for x in s.store.run("select state from item order by idx")] == [
        "verified",
        "pending",
    ]


def test_retry_verification(tmp_path, monkeypatch):
    monkeypatch.setattr(Fake, "lookup", lambda self, *a: [])
    s = build(tmp_path, True)
    assert len(s.api.posts) == 3 and len(s.api.sent) == 1
    assert "abc" not in s.api.writes
    decision(s)
    assert s.store.run("select state from item")[0]["state"] == "failed"
    assert "abc" not in s.api.writes


def test_concurrent(tmp_path):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    assert not s.store.decide(
        KEY, sign(KEY, nonce, "approved").replace("approved", "ignored")
    )
    with ThreadPoolExecutor(4) as pool:
        assert (
            sum(
                pool.map(
                    lambda action: s.store.decide(KEY, sign(KEY, nonce, action)),
                    ["approved", "ignored"] * 4,
                )
            )
            == 1
        )


@pytest.mark.parametrize("word", ["ignored", "deny", "denied", "discard", "discarded"])
def test_alias(word):
    assert normalize(word) == "ignored"


def test_dry_boundaries(tmp_path):
    s = build(tmp_path)
    assert s.store.run("select verdict from prediction") == [{"verdict": "import"}]
    s.api.existing = [{"notes": "Auto clear on: 2025-12-01", "id": "one"}]
    s.clear()
    assert not s.api.writes and not s.api.sent
    a = Clients({"BUDGET_ID": "a"}, None)
    for verb in ["POST", "PATCH", "DELETE"]:
        with pytest.raises(PermissionError):
            a.actual("/", verb)
        with pytest.raises(PermissionError):
            a.gmail("threads/1/modify", verb)


def test_gmail_404():
    def handle(req):
        if "oauth2" in req.url.host:
            return httpx.Response(
                200, json={"access_token": "token", "expires_in": 3600}
            )
        return httpx.Response(404)

    env = dict.fromkeys(
        ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN", "BUDGET_ID"), "abc"
    )
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        a = Clients(dict(env, MODE="live"), client)
        a.labels = {"activebudget/processed": "p"}
        a.modify("abc", ["processed"], cleanup=True)
        a.trash_message("abc")
        with pytest.raises(httpx.HTTPStatusError):
            a.read("abc")


def test_email():
    msg = EmailMessage()
    msg["Date"] = "Tue, 15 Sep 2026 03:15:00 +0000"
    msg.set_content("plain")
    msg.add_alternative("<p>test</p>", subtype="html")
    mail = decode(dict(MAIL, raw=base64.urlsafe_b64encode(msg.as_bytes()).decode()))
    assert (
        mail["date"] == MAIL["date"]
        and "test" in mail["html"]
        and "plain" in mail["text"]
    )


def prepare(text, **kwargs):
    return rules.prepare(
        dict(MAIL, subject=text), {"transactions": [dict(TX, **kwargs)]}, REFS
    )[0]


def test_policies():
    assert (
        prepare("purchase", amount_cents=-1000, requires_review=True)["state"]
        == "pending"
    )
    assert prepare("posted card", amount_cents=-1000)["state"] == "ready"
    assert (
        prepare("scheduled payment", merchant="Chase CC Payment")["state"] == "skipped"
    )
    assert (
        prepare("mobile deposit credit date: 09/16/2026", amount_cents=100)[
            "auto_clear_on"
        ]
        == "2026-09-16"
    )
    assert prepare("purchase", account="bad")["state"] == "pending"
    assert prepare("purchase", category="hidden")["category"] is None
    assert prepare("purchase", date="2026-02-31")["state"] == "pending"


@pytest.mark.parametrize(
    "flag",
    [
        "cleared",
        "reconciled",
        "is_child",
        "is_parent",
        "parent_id",
        "tombstone",
        "error",
    ],
)
def test_exclusions(flag):
    x = {
        "id": "deposit",
        "amount": 100,
        "cleared": False,
        "notes": "Auto clear on: 2026-11-25",
    }
    assert rules.due(x, "2026-11-25") and not rules.due(x, "2026-11-24")
    assert not rules.due({**x, flag: True}, "2026-11-25")


def test_match():
    x = {
        "amount": -2599,
        "date": TX["date"],
        "id": "one",
        "imported_payee": "Some Shop",
    }

    def run(rows, approved=False):
        return rules.match(TX, "abc", rows, REFS, approved)[0]

    assert run([x]) == "review" and run([x], True) == "import"
    for extra in [
        {"notes": "Gmail message ID: abc; transaction index: 1"},
        {"imported_id": "bank:a:2026-09-14:-2599:AA"},
        {"imported_id": TX["imported_id"]},
    ]:
        assert run([x | extra]) == "matched"
        assert run([x | extra] * 2) == "review"
    assert (
        run([dict(x, notes="Gmail message ID: abc; transaction index: 11")]) == "import"
    )
    assert (
        rules.match(
            dict(TX, imported_id="bank:a:2026-09-13:-2599:A-B"),
            "abc",
            [dict(x, imported_id="bank:a:2026-09-14:-2599:AB")],
            REFS,
            False,
        )[0]
        == "matched"
    )


def test_feedback():
    historical = [dict(imported_payee="Some Shop", amount=-2550)] * 3
    assert "likely_approve (high)" in rules.recommend(TX, historical, ["approved"] * 3)
    assert "likely_deny (high)" in rules.recommend(TX, [], ["ignored"] * 3)
    assert "likely_approve (medium)" in rules.recommend(
        TX, historical, ["approved"] * 4 + ["ignored"]
    )
    assert "keep_in_review" in rules.recommend(TX, [], [])


def test_json_log():
    record = logging.LogRecord("lib", 40, "", 1, "sensitive URL", (), None)
    assert json.loads(Formatter().format(record))["level"] == "ERROR"
    assert "sensitive" not in Formatter().format(record)


def test_partial_retry(tmp_path, monkeypatch):
    original = Fake.actual

    def partial(self, path, method="GET", json=None):
        result = original(self, path, method, json)
        if len(self.posts) == 1:
            self.existing.pop()
        return result

    monkeypatch.setattr(Fake, "actual", partial)
    s = build(tmp_path, True, [TX, dict(TX, index=2, imported_id="gmail:abc:txn:2")])
    assert [len(p["transactions"]) for p in s.api.posts] == [2, 1]
    assert s.api.posts[1]["transactions"][0]["imported_id"].endswith(":2")
    assert all(r["state"] == "completed" for r in s.store.run("select state from item"))
    assert not s.api.sent


def test_missing_approved_source(tmp_path, monkeypatch):
    s = build(tmp_path, True, [dict(TX, requires_review=True)])

    def missing(mid):
        raise ValueError("gone")

    monkeypatch.setattr(s.api, "read", missing)
    decision(s)
    assert not s.api.posts and "source" not in s.api.writes
    assert s.store.run("select state from item")[0]["state"] == "failed"


def test_requeue(tmp_path, monkeypatch):
    def bad(*args):
        raise ValueError("invalid AI output")

    monkeypatch.setattr(Fake, "extract", bad)
    s = build(tmp_path, True)
    assert s.api.writes[-1] == ("abc", ["queued"], ["processing"])
    assert s.store.run("select state from mail")[0]["state"] == "queued"
    assert not s.api.sent and not s.api.posts


def test_restart_after_lost_response(tmp_path, monkeypatch):
    original = Fake.actual

    def interrupted(self, *args, **kw):
        original(self, *args, **kw)
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(Fake, "actual", interrupted)
    s = build(tmp_path, True)
    restarted = Service(Store(tmp_path / "test.db", "live"), s.api, KEY)
    poll(restarted)
    assert len(s.api.posts) == 1 and not s.api.sent
    assert s.store.run("select state from item")[0]["state"] == "completed"


def test_deposit_date():
    tx = dict(
        TX,
        amount_cents=4500,
        date="2026-09-12",
        idempotency_source="bank_reference",
        bank_reference="AA",
    )
    output = dict(
        transactions=[tx],
        requires_review=True,
        review_classification="provisional_confident",
    )

    def date_rule(text):
        return rules.prepare(dict(MAIL, text=text), output, REFS)[0]

    assert (
        date_rule("Direct deposit available now")["imported_id"]
        == "bank:a:2026-09-14:4500:AA"
    )
    for suffix in ["conditional", "deposit date: 09/12/2026", "may change"]:
        assert (
            date_rule("Direct deposit available now " + suffix)["date"] == "2026-09-12"
        )


def test_live_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(
        Fake,
        "read",
        lambda self, mid: dict(MAIL, text="Mobile deposit credit date: 09/16/2026"),
    )
    s = build(tmp_path, True, [dict(TX, amount_cents=1500)])
    x = s.api.existing[0]
    assert s.store.run("select target from held_deposit")
    original = s.api.actual

    def patch(path, method="GET", json=None):
        result = original(path, method, json)
        if method == "PATCH":
            assert path == "/transactions/saved" and json == {
                "transaction": {"cleared": True}
            }
            x["cleared"] = True
        return result

    s.api.actual = patch
    x["reconciled"] = True
    s.clear()
    assert "PATCH" not in s.api.writes
    x["reconciled"] = False
    s.clear()
    s.clear()
    assert s.api.writes.count("PATCH") == 1 and not s.api.sent
    assert not s.store.run("select target from held_deposit")


def test_http_contract():
    calls = []
    full = dict(
        TX,
        transaction_created=False,
        duplicate_found=False,
        cleared=False,
        transaction_id=None,
        idempotency_source="gmail_fallback",
    )
    answer = dict(
        id="abc",
        threadId="source",
        transactions=[full],
        transaction_created=False,
        duplicate_found=False,
        requires_review=False,
        review_reason=None,
        review_token=None,
        review_classification="none",
        message="alert",
    )

    def handle(req):
        calls.append(req.url.path)
        if "oauth2" in req.url.host:
            return httpx.Response(
                200, json={"access_token": "token", "expires_in": 3600}
            )
        if req.url.path.endswith("/messages"):
            if "pageToken" in req.url.params:
                return httpx.Response(200, json={"messages": [{"id": "second"}]})
            return httpx.Response(
                200, json={"messages": [{"id": "first"}], "nextPageToken": "next"}
            )
        if req.url.path.endswith("/completions"):
            assert json.loads(req.content)["model"] == (
                "nemotron-super"
                if calls.count(req.url.path) == 1
                else "gemini-flash-lite"
            )
            prompt = json.loads(req.content)["messages"][1]["content"]
            assert "Notification ID: n" in prompt and "<p>html</p>" in prompt
            content = "{}" if calls.count(req.url.path) == 1 else json.dumps(answer)
            return httpx.Response(
                200, json={"choices": [{"message": {"content": content}}]}
            )
        if req.url.path.endswith("send"):
            return httpx.Response(200, json={"id": "notice", "threadId": "thread"})
        assert req.headers["X-API-KEY"] == "abc"
        return httpx.Response(
            200, json={"data": [{"id": "c"}, {"id": "h", "hidden": True}]}
        )

    env = dict.fromkeys(
        (
            "CLIENT_ID",
            "CLIENT_SECRET",
            "REFRESH_TOKEN",
            "BUDGET_ID",
            "ACTUAL_KEY",
            "LITELLM_KEY",
        ),
        "abc",
    )
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        a = Clients(dict(env, LITELLM_URL="https://ai.example.org/v1"), client)
        assert list(a.search("queued")) == ["first", "second"]
        assert a.references()["categories"] == [{"id": "c"}]
        assert a.lookup("a", "2026-01-01", "2026-02-01")[0]["id"] == "c"
        assert (
            a.extract(
                dict(MAIL, headers={"notification-id": "n"}, html="<p>html</p>"), REFS
            )
            == answer
        )
        assert a.send_review(EmailMessage())["id"] == "notice"
        assert calls.count("/token") == 1


def test_app(tmp_path, monkeypatch):
    from budget.main import make_app
    from budget.scheduler import BackgroundScheduler

    env = dict.fromkeys(
        (
            "CLIENT_ID",
            "CLIENT_SECRET",
            "REFRESH_TOKEN",
            "BUDGET_ID",
            "ACTUAL_KEY",
            "LITELLM_KEY",
            "REVIEW_TO",
        ),
        "x",
    )
    env.update(
        SIGNING_KEY="z" * 32,
        PUBLIC_URL="https://example.org",
        LITELLM_URL="https://ai.example.org/v1",
        DATA_DIR=str(tmp_path),
    )
    for bad in [
        dict(MODE="typo"),
        dict(SIGNING_KEY="weak"),
        dict(PUBLIC_URL="http://example.org"),
        dict(CLIENT_ID=""),
    ]:
        with pytest.raises(ValueError):
            make_app(dict(env, **bad))
    monkeypatch.setattr("budget.work.Queue.start", lambda self: None)
    jobs = []
    monkeypatch.setattr(
        BackgroundScheduler, "start", lambda self: jobs.extend(self.get_jobs())
    )
    monkeypatch.setattr(BackgroundScheduler, "shutdown", lambda *a, **kw: None)
    with TestClient(make_app(env)) as c:
        assert c.get("/docs").status_code == 404
        assert c.get("/webhook/activebudget-review-confirm").status_code == 400
        assert (
            c.get(
                "/webhook/activebudget-review-confirm",
                headers={"User-Agent": "preview"},
            ).status_code
            == 403
        )
        assert (
            c.post(
                "/webhook/activebudget-review-decision", content=b"a" * 2100
            ).status_code
            == 400
        )
        assert (tmp_path / "dry-run.sqlite").exists() and not (
            tmp_path / "live.sqlite"
        ).exists()
    assert {job.id for job in jobs} == {
        "poll",
        "notify",
        "clear",
        "renew",
        "scan",
        "maintenance",
    }
    assert all(str(job.trigger.timezone) == "America/Phoenix" for job in jobs)


def test_comparison(tmp_path):
    from tools.compare import FIELDS, compare

    s = build(tmp_path)
    t = json.loads(s.store.run("select payload from item")[0]["payload"])
    base = {k: t.get(k) for k in FIELDS} | {
        "mid": "abc",
        "index": 1,
        "verdict": "import",
    }

    def run(*rows):
        return compare(s.store.path, rows)["outcomes"]

    assert run(base) == {"matched": 1}
    assert run(dict(base, account="b")) == {"different": 1}
    assert run(dict(base, mid="other")) == {"n8n_only": 1, "python_only": 1}
    assert run(base, base) == {"ambiguous_baseline": 1}
    assert run({"mid": "abc", "index": 1}) == {"insufficient_evidence": 1}


def test_persistent_trace(tmp_path, caplog):
    from budget.log import TraceHandler, job
    from budget.trace import timeline

    store = Store(tmp_path / "test.db")
    logger = logging.getLogger("processor")
    caplog.set_level(logging.INFO, logger="processor")
    sink = TraceHandler(store)
    sink.setFormatter(Formatter())
    logger.addHandler(sink)
    try:
        with job("ingest", "dry-run"):
            s = build(
                tmp_path,
                rows=[
                    TX,
                    dict(
                        TX,
                        index=2,
                        merchant="Private Cafe",
                        amount_cents=-215,
                        imported_id="gmail:abc:txn:2",
                    ),
                ],
            )
    finally:
        logger.removeHandler(sink)
    lines = list(timeline(store.path, merchant="cafe", cents=-215, date=TX["date"]))
    assert lines[0]["item"] == 2
    assert {
        "candidate",
        "duplicate_check",
        "routing",
        "prediction",
        "state_changed",
        "message_fetched",
    } <= {x["event"] for x in lines}
    assert all(x.get("item", 2) == 2 for x in lines)
    jobs = {(x["job"], x["run_id"]) for x in lines[1:]}
    assert {j for j, _ in jobs} == {"poll", "extract", "route"}
    assert len(jobs) == len({run for _, run in jobs}) == 3
    assert len({x["mail_ref"] for x in lines[1:]}) == 1
    assert "Private Cafe" not in str(lines[1:])
    assert "gmail:abc" not in str(lines[1:])
    assert list(timeline(store.path, item=1))[0]["merchant"] == TX["merchant"]
    s.store.run("delete from trace")
    assert list(timeline(store.path, item=1))[-1]["event"] == "no_detailed_trace"


def test_ai_diagnostics(caplog, monkeypatch):
    from budget.log import job

    caplog.set_level(logging.INFO, logger="processor")
    api = Clients(
        dict(
            BUDGET_ID="test",
            LITELLM_URL="https://invalid.example",
            LITELLM_KEY="private-token",
        ),
        None,
    )

    def answer(*a, **kw):
        return {
            "choices": [
                {"message": {"content": "private response"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 123, "completion_tokens": 4},
        }

    monkeypatch.setattr(api, "request", answer)
    with job("ingest", "dry-run"), pytest.raises(json.JSONDecodeError):
        api.extract(MAIL, REFS)
    records = [r for r in caplog.records if getattr(r, "event", "") == "model_failed"]
    assert [r.fields["retry"] for r in records] == [True, False]
    assert all(r.fields["prompt_tokens"] == 123 for r in records)
    assert all("private" not in Formatter().format(r) for r in records)


def test_recovered_failure_visible(caplog):
    from budget.log import job, log

    caplog.set_level(logging.INFO, logger="processor")
    with job("ingest", "dry-run"):
        log("ingest_failure", error="ReadTimeout")
    assert caplog.records[-1].fields["outcome"] == "with_errors"
    assert caplog.records[-1].fields["errors"] == 1


def test_cleanup_retry_only(tmp_path):
    s = build(tmp_path, True, [dict(TX, requires_review=True)])

    def trash(mid):
        if mid == "notice-1":
            raise TimeoutError
        s.api.writes.append(mid)

    s.api.trash_message = trash
    decision(s)
    assert "abc" not in s.api.writes
    assert s.store.run("select state,cleanup from item") == [
        dict(state="verified", cleanup="failed")
    ]
    s.api.trash_message = s.api.writes.append
    poll(s)
    assert len(s.api.posts) == 1
    assert [x for x in s.api.writes if isinstance(x, str)][-2:] == ["notice-1", "abc"]
    assert s.store.run("select cleanup from item") == [dict(cleanup="completed")]


def test_migrate_legacy(tmp_path):
    import sqlite3

    from budget.store import SCHEMA

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("insert into mail(mid,state) values('a','active')")
        db.executemany(
            "insert into item(mid,idx,payload,state,decision) values('a',?,'{}',?,?)",
            [(1, "simulated", None), (2, "approved", "approved"), (3, "pending", None)],
        )
        db.execute("insert into notice(item,nonce,created) values(3,'legacy',1)")
    Store(path)
    s = Store(path)
    assert s.run("select state,decision from item order by idx") == [
        dict(state="completed", decision=None),
        dict(state="completed", decision="approved"),
        dict(state="pending", decision=None),
    ]
    assert not s.decide(KEY, sign(KEY, "legacy", "ignored"))
    from budget.review import Reviews

    Reviews(s, Fake(False, []), KEY).recover_notice({"id": 3})
    current = s.notice(3)
    assert s.decide(KEY, sign(KEY, current["nonce"], "ignored"))
    assert not s.work(False)
    with pytest.raises(ValueError):
        Store(path, "live")


def test_batch_windows():
    from unittest.mock import Mock

    from budget.batch import Batch

    api = Mock()
    api.lookup.return_value = [{"date": "2026-09-01"}, {"date": "2026-09-10"}]
    batch = Batch(api)
    first = dict(account="a", date="2026-09-04")
    second = dict(account="a", date="2026-09-07")
    batch.plan([dict(state="ready", t=t) for t in (first, second)])
    assert batch.existing(first) == [{"date": "2026-09-01"}]
    assert batch.existing(second) == [{"date": "2026-09-10"}]
    api.lookup.assert_called_once_with("a", "2026-09-01", "2026-09-10")
    assert batch.references() is batch.references()
    api.references.assert_called_once()
    batch.invalidate("a")
    batch.existing(first)
    batch.references()
    assert api.lookup.call_count == api.references.call_count == 2


def test_fallback_timeout(monkeypatch):
    api = Clients(
        dict(
            BUDGET_ID="test", LITELLM_URL="https://invalid.example", LITELLM_KEY="test"
        ),
        None,
    )
    attempts = []

    def timeout(*args, **kw):
        attempts.append((kw["json"]["model"], kw["timeout"]))
        raise httpx.ReadTimeout("unavailable")

    monkeypatch.setattr(api, "request", timeout)
    with pytest.raises(httpx.ReadTimeout):
        api.extract(MAIL, REFS)
    assert attempts == [("nemotron-super", 90), ("gemini-flash-lite", 60)]
    attempts.clear()
    api.env["MODEL"] = "gemini-flash-lite"
    with pytest.raises(httpx.ReadTimeout):
        api.extract(MAIL, REFS)
    assert attempts == [("gemini-flash-lite", 90)]


def test_parse_before_timeout_and_retry(tmp_path, caplog):
    from budget.log import log

    caplog.set_level(logging.INFO, logger="processor")
    api = Fake(False, [TX])
    api.read = lambda mid: dict(
        MAIL,
        sender="alerts@notify.wellsfargo.com",
        subject="Your account update is here",
        text="account ...1234 Withdrawals Some Shop $25.99 As of 09/14/2026",
    )

    def unavailable(*args):
        log("model_started")
        raise httpx.ReadTimeout("failed")

    api.extract = unavailable
    db = Store(tmp_path / "dry.db")
    s = Service(db, api, KEY)
    poll(s)
    sequence = [getattr(r, "event", None) for r in caplog.records]
    assert sequence.index("pattern_parsed") < sequence.index("model_started")
    assert db.queued() == [{"mid": "abc"}]
    assert not db.run("select * from item") and not api.sent and not api.writes
    db.run("update work set due=0 where kind='extract'")
    api.extract = lambda *args: {"transactions": [TX]}
    poll(s)
    assert db.run("select count(*) as n from observation") == [{"n": 1}]
    assert not db.queued()


def test_failed_search_does_not_block_saved_mail_or_scout(tmp_path, monkeypatch):
    api = Fake(False, [TX])
    db = Store(tmp_path / "dry.db")
    db.enqueue("abc")
    service = Service(db, api, KEY)

    def unavailable(*args):
        raise httpx.ReadTimeout("unavailable")

    scanned = []
    monkeypatch.setattr(api, "search", unavailable)
    monkeypatch.setattr(service.learner, "reconcile", unavailable)
    monkeypatch.setattr(service.learner, "scout", lambda: scanned.append(True))
    poll(service)
    assert scanned == [True]
    assert not db.queued()
    assert db.run("select state from item") == [{"state": "completed"}]
    assert not api.writes


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "source",
        "unsigned",
        "missing_sent",
        "wrong_subject",
        "archived",
        "trashed",
        "wrong_id",
    ],
)
def test_dry_cleanup_guard(tmp_path, case, monkeypatch):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    msg = s.api.sent[0]
    nonce = s.store.run("select nonce from notice")[0]["nonce"]
    if case == "wrong_subject":
        msg.replace_header("Subject", "Bank notification")
    labels = ["INBOX", "SENT"]
    if case == "missing_sent":
        labels.remove("SENT")
    if case == "archived":
        labels.remove("INBOX")
    if case == "trashed":
        labels.append("TRASH")
    raw = dict(
        id="other" if case == "wrong_id" else "notice-1",
        threadId="thread",
        internalDate="0",
        labelIds=labels,
        raw=base64.urlsafe_b64encode(msg.as_bytes()).decode(),
    )
    api = Clients(dict(BUDGET_ID="test", MODE="dry-run"), None)
    calls = []

    def request(path, method, **kwargs):
        calls.append((path, method))
        return raw

    monkeypatch.setattr(api, "_gmail_request", request)
    with pytest.raises(PermissionError):
        api.trash_message("abc")
    args = (
        "notice-1",
        "notice-1" if case == "source" else "abc",
        sign(KEY, nonce, "approved"),
        sign(KEY, "different" if case == "unsigned" else nonce, "ignored"),
    )
    if case == "valid":
        assert api.trash_dry_review(*args) == "trashed"
        assert calls == [
            ("messages/notice-1", "GET"),
            ("messages/notice-1/trash", "POST"),
        ]
    else:
        if case in {"archived", "trashed"}:
            assert api.trash_dry_review(*args) == "already_out_of_inbox"
        else:
            with pytest.raises(PermissionError):
                api.trash_dry_review(*args)
        assert not any(method == "POST" for _, method in calls)


def test_dry_cleanup_retry(tmp_path, monkeypatch):
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    original = s.api.trash_dry_review

    def fail(*args):
        raise httpx.ReadTimeout("retry")

    monkeypatch.setattr(s.api, "trash_dry_review", fail)
    s.reviews.cleanup()
    assert not s.store.outstanding_notices()
    decision(s)
    assert len(s.store.outstanding_notices()) == 1
    assert s.store.run("select decision,state from item") == [
        {"decision": "approved", "state": "completed"}
    ]
    monkeypatch.setattr(s.api, "trash_dry_review", original)
    poll(s)
    poll(s)
    assert (
        s.api.writes == ["notice-1"]
        and not s.api.posts
        and not s.store.outstanding_notices()
    )


@pytest.mark.parametrize(
    "case",
    ["read", "unread", "archived", "wrong_link", "wrong_subject", "missing_sent"],
)
@pytest.mark.parametrize("path", ["review", "access"])
def test_expired_form_guard(case, monkeypatch, path):
    api = Clients(
        dict(BUDGET_ID="test", MODE="dry-run", PUBLIC_URL="https://example.org"), None
    )
    token = "review_" + "b" * 89
    subject = "[DRY RUN] Recurring transaction recommendations"
    msg = EmailMessage()
    msg["Subject"] = subject if case != "wrong_subject" else "Other"
    msg.set_content(
        f'<a href="https://example.org/{path}#{token}">Review</a>', subtype="html"
    )
    labels = {"INBOX", "SENT"}
    if case == "archived":
        labels.remove("INBOX")
    if case == "unread":
        labels.add("UNREAD")
    if case == "missing_sent":
        labels.remove("SENT")
    calls = []

    def request(path, method, **kw):
        calls.append((path, method))
        return dict(
            id="form",
            threadId="thread",
            internalDate="0",
            labelIds=list(labels),
            raw=base64.urlsafe_b64encode(msg.as_bytes()).decode(),
        )

    monkeypatch.setattr(api, "_gmail_request", request)
    if case in ("wrong_subject", "wrong_link", "missing_sent"):
        with pytest.raises(PermissionError):
            api.trash_expired_form(
                "form", subject, token + "x" if case == "wrong_link" else token
            )
    else:
        assert api.trash_expired_form("form", subject, token) == (
            "already_out_of_inbox" if case == "archived" else "trashed"
        )
    assert calls == [("messages/form", "GET")] + (
        [("messages/form/trash", "POST")] if case in ("read", "unread") else []
    )


def test_reminder_intervals_and_buttons(tmp_path, monkeypatch):
    import time
    from datetime import datetime

    now = (
        datetime.now(rules.ZONE)
        .replace(hour=9, minute=0, second=0, microsecond=0)
        .timestamp()
        + 86400
    )
    start = now
    monkeypatch.setattr(time, "time", lambda: now)
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    for hours, total in [
        (2, 1),
        (6, 2),
        (23, 2),
        (24, 3),
        (48, 3),
        (71, 3),
        (72, 4),
        (96, 4),
        (120, 5),
    ]:
        now = start + hours * 3600
        s.notify()
        assert len(s.api.sent) == total
    for msg in s.api.sent:
        body = msg.get_content()
        assert "Wait for Statement" not in body and "Edit &amp; Approve" in body
        assert all(
            "decision=" + k not in body
            for k in ("day", "two_days", "week", "statement")
        )


def test_reminder_quiet_hours(tmp_path, monkeypatch):
    import time
    from datetime import datetime

    now = (
        datetime.now(rules.ZONE)
        .replace(hour=16, minute=0, second=0, microsecond=0)
        .timestamp()
        + 86400
    )
    monkeypatch.setattr(time, "time", lambda: now)
    s = build(tmp_path, False, [dict(TX, requires_review=True)])
    now += 6 * 3600
    s.notify()
    assert len(s.api.sent) == 1
    now += 9 * 3600
    s.notify()
    assert len(s.api.sent) == 2


@pytest.mark.parametrize(
    "case",
    [
        "read",
        "unread",
        "archived",
        "wrong_link",
        "wrong_subject",
        "missing_sent",
        "wrong_host",
        "live",
    ],
)
def test_receipt_link_guard(case, monkeypatch):
    from budget.access import digest

    api = Clients(
        dict(
            BUDGET_ID="test",
            MODE="live" if case == "live" else "dry-run",
            PUBLIC_URL="https://example.org",
        ),
        None,
    )
    token = "A" * 43
    msg = EmailMessage()
    msg["Subject"] = (
        "[DRY RUN] Review a receipt" if case != "wrong_subject" else "Review a receipt"
    )
    host = "other.org" if case == "wrong_host" else "example.org"
    msg.set_content(
        f'<a href="https://{host}/receipts#{token}">Open receipt review</a>',
        subtype="html",
    )
    labels = {"SENT", "INBOX"}
    if case == "missing_sent":
        labels.remove("SENT")
    if case == "archived":
        labels.remove("INBOX")
    if case == "unread":
        labels.add("UNREAD")
    calls = []

    def request(path, method, **kw):
        calls.append((path, method))
        return dict(
            id="mail",
            threadId="thread",
            internalDate="0",
            labelIds=list(labels),
            raw=base64.urlsafe_b64encode(msg.as_bytes()).decode(),
        )

    monkeypatch.setattr(api, "_gmail_request", request)
    if case in ("read", "unread", "archived"):
        assert api.trash_receipt_link("mail", digest(token)) == (
            "already_out_of_inbox" if case == "archived" else "trashed"
        )
    else:
        with pytest.raises(PermissionError):
            api.trash_receipt_link(
                "mail", digest(token + "x" if case == "wrong_link" else token)
            )
    assert [p for p, m in calls if m == "POST"] == (
        ["messages/mail/trash"] if case in ("read", "unread") else []
    )
