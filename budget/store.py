import hmac
import json
import secrets
import sqlite3
import time
from contextlib import closing

from .learning import MIN_SAMPLES
from .log import identity, log, ref
from .models import Cleanup, Decision, Outcome, State, Transaction
from .rules import norm

SCHEMA = """
CREATE TABLE IF NOT EXISTS layout_sample(mail_ref TEXT PRIMARY KEY,bank TEXT,kind TEXT,fingerprint TEXT,candidates INTEGER,stamp REAL);
CREATE TABLE IF NOT EXISTS pattern_scan(id INTEGER PRIMARY KEY,stamp REAL);

CREATE TABLE IF NOT EXISTS pattern(fingerprint TEXT PRIMARY KEY,bank TEXT,kind TEXT,rule TEXT,status TEXT,first_seen REAL,last_seen REAL,observations INTEGER,verified INTEGER,failures INTEGER);
CREATE TABLE IF NOT EXISTS observation(mid TEXT PRIMARY KEY REFERENCES mail(mid),fingerprint TEXT REFERENCES pattern(fingerprint),binding TEXT,policy TEXT,method TEXT,differences TEXT,external TEXT,created REAL,checked REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS observation_pattern ON observation(fingerprint);
CREATE INDEX IF NOT EXISTS observation_binding ON observation(binding);

CREATE TABLE IF NOT EXISTS trace(stamp REAL,mail_ref TEXT,item INTEGER,entry TEXT);
CREATE INDEX IF NOT EXISTS trace_mail ON trace(mail_ref,stamp);
CREATE INDEX IF NOT EXISTS trace_time ON trace(stamp);
CREATE TABLE IF NOT EXISTS mail(mid TEXT PRIMARY KEY, thread TEXT, created REAL DEFAULT (unixepoch()), state TEXT NOT NULL DEFAULT 'queued', error TEXT);
CREATE TABLE IF NOT EXISTS item(
 id INTEGER PRIMARY KEY, mid TEXT NOT NULL REFERENCES mail(mid), idx INTEGER NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL, account TEXT, merchant TEXT, decision TEXT, decided REAL,
 processed REAL, evidence TEXT, error TEXT, UNIQUE(mid,idx));
CREATE TABLE IF NOT EXISTS notice(
 id INTEGER PRIMARY KEY,item INTEGER NOT NULL REFERENCES item(id),nonce TEXT UNIQUE NOT NULL,
 created REAL NOT NULL,sent REAL,mid TEXT,thread TEXT);

CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, item INTEGER, stamp REAL, event TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS item_state ON item(state);
CREATE INDEX IF NOT EXISTS notice_item ON notice(item);

CREATE TABLE IF NOT EXISTS prediction(item INTEGER PRIMARY KEY,stamp REAL,rule TEXT,verdict TEXT,detail TEXT);

"""


class Store:
    def __init__(self, path, mode="dry-run"):
        self.mode = mode
        self.path = path
        with closing(self.connect()) as db:
            db.execute("pragma journal_mode=WAL")
            db.executescript(SCHEMA)
            self.migrate(db)

    def migrate(self, db):
        """Map legacy rows once, in a single SQLite transaction. Never replay a completed import."""
        db.execute("BEGIN IMMEDIATE")
        if db.execute("pragma user_version").fetchone()[0] == 0:
            db.execute("alter table item add column mode TEXT")
            db.execute("alter table item add column outcome TEXT")
            db.execute("alter table item add column cleanup TEXT")
            db.execute("alter table notice add column cleaned REAL")
            db.execute(
                """update item set mode=?,
                cleanup=case when ?='dry-run' then 'not_applicable' when state='done' then 'completed' else 'pending' end,
                outcome=case when state='simulated' then 'simulated' when state='skipped' or decision='ignored' then 'skipped' end,
                state=case when state in ('simulated','done') then 'completed'
                    when state='resolved' then 'verified'
                    when state in ('approved','ignored') and ?='dry-run' then 'completed'
                    when state in ('approved','ignored','skipped') then 'ready' else state end""",
                (self.mode, self.mode, self.mode),
            )
            db.execute("pragma user_version=1")
        if db.execute(
            "select 1 from item where mode<>? limit 1", (self.mode,)
        ).fetchone():
            raise ValueError("Database mode mismatch")
        db.commit()

    def enqueue(self, mid):
        self.run("insert or ignore into mail(mid) values(?)", (mid,))

    def queued(self):
        return self.run(
            "select mid from mail where state='queued' order by created, rowid"
        )

    def mail_error(self, mid, error):
        self.run("update mail set error=? where mid=?", (error, mid))

    def items(self, mid):
        return self.run("select id,idx,mid from item where mid=? order by idx", (mid,))

    def work(self, decisions_only):
        return self.run(
            """select i.*,m.thread from item i join mail m using(mid)
            where (i.state in ('ready','failed') or (i.state='pending' and i.mode='dry-run'
             and not exists(select 1 from prediction where item=i.id)))
             and (?=0 or i.decision is not null) order by m.created,i.mid,i.idx""",
            (decisions_only,),
        )

    def event(self, item, event, detail=None):
        self.run(
            "insert into audit(item,stamp,event,detail) values(?,?,?,?)",
            (item, time.time(), event, detail),
        )
        log(event, item=item)

    def failure(self, row, error):
        self.run(
            """update item set error=?,
        state=case when state='ready' then 'failed' else state end,
        outcome=case when state in ('ready','failed') then 'failed' else outcome end
        where id=? and state=?""",
            (error, row["id"], row["state"]),
        )
        self.event(row["id"], "retry needed", error)

    def predict(self, row, verdict, detail):
        self.run(
            "insert or ignore into prediction values(?,?,?,?,?)",
            (
                row["id"],
                time.time(),
                row["t"]["review_classification"],
                verdict,
                detail,
            ),
        )
        log(
            "prediction",
            **identity(row),
            verdict=verdict,
            classification=row["t"]["review_classification"],
            simulated=True,
        )

    def reviews(self):
        return self.run("""select i.*,
        exists(select 1 from notice where item=i.id and sent is not null) as reminder,
        (select detail from audit where item=i.id and event='pending' order by id desc limit 1) as reason
        from item i where state='pending'""")

    def history(self, row):
        return [
            x["decision"]
            for x in self.run(
                "select decision from item where account=? and merchant=? and decision is not null and (mode='dry-run' or state in ('ready','failed'))",
                (row["account"], row["merchant"]),
            )
        ]

    def save_evidence(self, item, evidence):
        self.run("update item set evidence=? where id=?", (evidence, item))

    def pending(self, item):
        return bool(
            self.run("select 1 from item where id=? and state='pending'", (item,))
        )

    def sent(self, notice, msg):
        self.run(
            "update notice set sent=?,mid=?,thread=? where id=?",
            (time.time(), msg["id"], msg.get("threadId"), notice),
        )

    def outstanding_notices(self):
        return self.run("""select i.id,i.mid,i.idx,n.id notice,n.mid message,n.nonce from notice n join item i on i.id=n.item
        where n.cleaned is null and n.mid is not null and n.sent is not null
          and ((i.mode='live' and i.state='verified') or
               (i.mode='dry-run' and i.state='completed' and i.decision in ('approved','ignored') and i.decided is not null))
          order by n.id""")

    def notice_clean(self, notice):
        self.run("update notice set cleaned=? where id=?", (time.time(), notice))

    def sources_to_clean(self):
        return self.run("""select distinct i.mid from item i where i.state='verified'
            and not exists(select 1 from item sibling where sibling.mid=i.mid and sibling.state not in ('verified','completed'))
            and not exists(select 1 from notice n join item j on n.item=j.id where j.mid=i.mid and n.mid is not null and n.cleaned is null)""")

    def cleanup_error(self, mid, error):
        self.run(
            "update item set cleanup=?,error=? where mid=? and state='verified'",
            (Cleanup.FAILED, error, mid),
        )

    def complete(self, mid):
        with closing(self.connect()) as db, db:
            now = time.time()
            rows = db.execute(
                "update item set state=?,cleanup=?,processed=?,error=null where mid=? and state='verified' returning id,mid,idx",
                (State.DONE, Cleanup.DONE, now, mid),
            ).fetchall()
            db.execute("update mail set state='done' where mid=?", (mid,))
            db.executemany(
                "insert into audit(item,stamp,event) values(?,?,?)",
                [(r["id"], now, State.DONE) for r in rows],
            )
        for row in rows:
            log("completed", **identity(row), cleanup=Cleanup.DONE)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("pragma foreign_keys=ON")
        return db

    def run(self, sql, args=()):
        with closing(self.connect()) as db, db:
            return [dict(row) for row in db.execute(sql, args)]

    def scout_due(self, now):
        return not self.run("select 1 from pattern_scan where stamp>?", (now - 3600,))

    def seen_layout(self, mid):
        return bool(
            self.run(
                "select 1 from mail where mid=? union all select 1 from layout_sample where mail_ref=?",
                (mid, ref(mid)),
            )
        )

    def record_layout(self, mid, bank, kind, key, count, now):
        self.run(
            "insert or ignore into layout_sample values(?,?,?,?,?,?)",
            (ref(mid), bank, kind, key, count, now),
        )

    def scanned(self, now):
        self.run("insert or replace into pattern_scan values(1,?)", (now,))

    def pattern(self, key):
        return next(
            iter(self.run("select * from pattern where fingerprint=?", (key,))), None
        )

    def bindings(self, binding):
        return {
            row["account"]
            for row in self.run(
                """select distinct account from observation join item using(mid)
        where binding=? and external='[]'""",
                (binding,),
            )
        }

    def verified_examples(self, key, binding, policy):
        return [
            json.loads(r["payload"])
            for r in self.run(
                """select payload from observation join item using(mid)
            where fingerprint=? and binding=? and policy=? and method='model' and external='[]' and differences='[]'""",
                (key, binding, policy),
            )
        ]

    def unverified(self, now):
        return self.run(
            """select o.mid,i.payload from observation o join item i using(mid)
          where external is null and differences='[]' and checked<? and created>?
          order by o.mid,i.idx""",
            (now - 900, now - 30 * 86400),
        )

    def verify_pattern(self, mid, diff):
        with closing(self.connect()) as db, db:
            row = db.execute(
                "update observation set external=?,checked=? where mid=? and external is null returning fingerprint",
                (None if diff is None else json.dumps(diff), time.time(), mid),
            ).fetchone()
            if row and diff is not None:
                validation = self.refresh_pattern(db, row[0])
        # TraceHandler writes through a separate SQLite connection.
        if row and diff is not None:
            log("pattern_writer_comparison", pattern=row[0], differences=diff)
            log("pattern_validation", **validation)

    def refresh_pattern(self, db, key):
        total, verified, bad = db.execute(
            """select count(*),count(*) filter(where external='[]'),
           count(*) filter(where differences!='[]' or external!='[]') from observation where fingerprint=?""",
            (key,),
        ).fetchone()
        status = (
            "disabled"
            if bad >= 2
            else "investigate"
            if bad
            else "active"
            if verified >= MIN_SAMPLES
            else "learning"
        )
        db.execute(
            "update pattern set status=?,observations=?,verified=?,failures=?,last_seen=? where fingerprint=?",
            (status, total, verified, bad, time.time(), key),
        )
        return dict(
            pattern=key,
            status=status,
            observations=total,
            verified=verified,
            failures=bad,
        )

    def save(self, mail, rows, observation=None):
        with closing(self.connect()) as db, db:
            mid = mail["id"]
            if not db.execute(
                "update mail set state='active',thread=?,error=null where mid=? and state='queued'",
                (mail["threadId"], mid),
            ).rowcount:
                raise ValueError("Already parsed")
            for t in rows:
                tx = Transaction.model_validate(t)
                state = State.REVIEW if t["state"] == "pending" else State.READY
                outcome = Outcome.SKIPPED if t["state"] == "skipped" else None
                db.execute(
                    "insert into item(mid,idx,payload,state,account,merchant,mode,cleanup,outcome) values(?,?,?,?,?,?,?,?,?)",
                    (
                        mid,
                        t["index"],
                        tx.model_dump_json(exclude={"state"}),
                        state,
                        tx.account,
                        norm(tx.merchant),
                        self.mode,
                        Cleanup.PENDING if self.mode == "live" else Cleanup.NONE,
                        outcome,
                    ),
                )

            if observation and self.mode == "dry-run":
                key, bank, kind, rule, binding, diff, policy, method = observation
                db.execute(
                    "insert or ignore into pattern(fingerprint,bank,kind,rule,first_seen) values(?,?,?,?,?)",
                    (key, bank, kind, rule, time.time()),
                )
                db.execute(
                    "insert into observation(mid,fingerprint,binding,differences,created,policy,method) values(?,?,?,?,?,?,?)",
                    (mid, key, binding, diff, time.time(), policy, method),
                )
                validation = self.refresh_pattern(db, key)
        if observation and self.mode == "dry-run":
            log("pattern_validation", **validation)

    def transition(
        self, row, state: State, detail=None, outcome: Outcome | None = None
    ):
        with closing(self.connect()) as db, db:
            if not db.execute(
                "update item set state=?,outcome=?,error=null,processed=? where id=? and state=?",
                (
                    state,
                    outcome,
                    time.time() if state == State.DONE else None,
                    row["id"],
                    row["state"],
                ),
            ).rowcount:
                raise ValueError("Concurrent state change")
            db.execute(
                "insert into audit(item,stamp,event,detail) values(?,?,?,?)",
                (row["id"], time.time(), state, detail),
            )

        log("state_changed", **identity(row), previous=row["state"], state=state)

    def notice(self, item):
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            if not db.execute(
                "select 1 from item where id=? and state='pending'", (item,)
            ).fetchone():
                return
            last = db.execute(
                "select * from notice where item=? order by id desc limit 1", (item,)
            ).fetchone()
            if last and not last["sent"]:
                return dict(last)
            if last and last["sent"] > now - 7200:
                return
            return dict(
                db.execute(
                    "insert into notice(item,nonce,created) values(?,?,?) returning *",
                    (item, secrets.token_urlsafe(24), now),
                ).fetchone()
            )

    def decide(self, key, token):
        try:
            nonce, action, _ = token.split(".")
            if action not in Decision or not hmac.compare_digest(
                sign(key, nonce, action), token
            ):
                return False
        except (TypeError, ValueError):
            return False
        now = time.time()
        with closing(self.connect()) as db, db:
            row = db.execute(
                """update item set state=?,decision=?,decided=?,outcome=? where state='pending' and id=(
   select item from notice n where nonce=?) returning id,mid,idx""",
                (
                    State.READY if self.mode == "live" else State.DONE,
                    action,
                    now,
                    Outcome.SKIPPED if action == Decision.DENY else None,
                    nonce,
                ),
            ).fetchone()
        if row:
            log("decision_recorded", decision=action, **identity(row))
        return bool(row)


def sign(key, nonce, action):
    text = nonce + "." + action
    return text + "." + hmac.digest(key, text.encode(), "sha256").hex()
