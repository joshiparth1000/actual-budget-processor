import hmac
import json
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime

from . import validation as evidence_log
from .config import Limits
from .learning import field_scores
from .log import identity, log, ref
from .models import Cleanup, Decision, Outcome, State, Transaction
from .rules import ZONE, norm

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipt_mail(hash TEXT PRIMARY KEY,message TEXT,expires REAL NOT NULL,session TEXT);
CREATE TABLE IF NOT EXISTS receipt_session(id TEXT PRIMARY KEY,started REAL,expires REAL,image TEXT);
CREATE TABLE IF NOT EXISTS receipt_audit(id INTEGER PRIMARY KEY,target TEXT,version TEXT,merchant TEXT,account TEXT,totals TEXT,stamp REAL,operation TEXT);
CREATE INDEX IF NOT EXISTS receipt_target ON receipt_audit(target,id);
CREATE TABLE IF NOT EXISTS receipt_basket(target TEXT PRIMARY KEY,content TEXT NOT NULL,numbered INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS basket_content ON receipt_basket(content);
CREATE TABLE IF NOT EXISTS receipt_seen(fingerprint TEXT PRIMARY KEY,target TEXT);
CREATE INDEX IF NOT EXISTS receipt_seen_target ON receipt_seen(target);
CREATE TABLE IF NOT EXISTS receipt_usage(month TEXT PRIMARY KEY,micros INTEGER,calls INTEGER);
CREATE TABLE IF NOT EXISTS receipt_learning(product TEXT PRIMARY KEY,category TEXT,streak INTEGER);
CREATE TABLE IF NOT EXISTS proposal(id TEXT PRIMARY KEY,kind TEXT,payload TEXT,state TEXT DEFAULT 'pending',version INTEGER DEFAULT 1,due REAL DEFAULT 0,issued REAL,decision TEXT,decided REAL,attempts INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS proposal_state ON proposal(state,due);
CREATE TABLE IF NOT EXISTS statement_alias(source TEXT PRIMARY KEY,payee TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS statement_alias_label(source TEXT PRIMARY KEY REFERENCES statement_alias(source) ON DELETE CASCADE,account TEXT,merchant TEXT);
CREATE TABLE IF NOT EXISTS statement_account(binding TEXT PRIMARY KEY,account TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS statement_file(account TEXT,hash TEXT,stamp REAL,PRIMARY KEY(account,hash));
CREATE TABLE IF NOT EXISTS digest_delivery(id TEXT PRIMARY KEY,kind TEXT,members TEXT,created REAL);
CREATE TABLE IF NOT EXISTS review_form(id TEXT PRIMARY KEY,members TEXT,expires REAL,session TEXT,message_id TEXT);
CREATE TABLE IF NOT EXISTS access(hash TEXT PRIMARY KEY,purpose TEXT,item INTEGER REFERENCES item(id),created REAL,expires REAL,session TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS held_deposit(item INTEGER PRIMARY KEY REFERENCES item(id),target TEXT NOT NULL,due TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS finance_retry(item INTEGER PRIMARY KEY REFERENCES item(id),attempts INTEGER,due REAL);
CREATE TABLE IF NOT EXISTS remember_request(item INTEGER PRIMARY KEY REFERENCES item(id),scope TEXT);
CREATE TABLE IF NOT EXISTS exemption(scope TEXT PRIMARY KEY,stamp REAL);
CREATE TABLE IF NOT EXISTS pause(item INTEGER PRIMARY KEY,until REAL,through INTEGER);
CREATE TABLE IF NOT EXISTS failed_job(id INTEGER PRIMARY KEY,kind TEXT,target TEXT,lane TEXT,stamp REAL,error TEXT,UNIQUE(kind,target));
CREATE TABLE IF NOT EXISTS work(kind TEXT,target TEXT,lane TEXT,created REAL,due REAL,owner TEXT,lease REAL,attempt INTEGER DEFAULT 0,again INTEGER DEFAULT 0,PRIMARY KEY(kind,target));
CREATE INDEX IF NOT EXISTS work_due ON work(lane,due);

CREATE TABLE IF NOT EXISTS layout_sample(mail_ref TEXT PRIMARY KEY,bank TEXT,kind TEXT,fingerprint TEXT,candidates INTEGER,stamp REAL);
CREATE TABLE IF NOT EXISTS pattern_scan(id INTEGER PRIMARY KEY,stamp REAL);

CREATE TABLE IF NOT EXISTS reliability(fingerprint TEXT,field TEXT,confirmed INTEGER,failures INTEGER,active INTEGER,PRIMARY KEY(fingerprint,field));
CREATE TABLE IF NOT EXISTS settlement_change(mid TEXT PRIMARY KEY,fields TEXT,stamp REAL);
CREATE TABLE IF NOT EXISTS validation_retry(mid TEXT PRIMARY KEY,attempts INTEGER,next_check REAL);
CREATE TABLE IF NOT EXISTS pattern(fingerprint TEXT PRIMARY KEY,bank TEXT,kind TEXT,rule TEXT,status TEXT,first_seen REAL,last_seen REAL,observations INTEGER,verified INTEGER,failures INTEGER);
CREATE TABLE IF NOT EXISTS observation(mid TEXT PRIMARY KEY REFERENCES mail(mid),fingerprint TEXT REFERENCES pattern(fingerprint),binding TEXT,policy TEXT,method TEXT,differences TEXT,external TEXT,created REAL,checked REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS validation_event(id INTEGER PRIMARY KEY,mid TEXT,stamp REAL,stage TEXT,parser INTEGER,policy INTEGER,differences TEXT,external TEXT,posting_dates TEXT);
CREATE INDEX IF NOT EXISTS validation_history ON validation_event(mid,id);
CREATE TABLE IF NOT EXISTS ledger_change(mid TEXT,kind TEXT,stamp REAL,PRIMARY KEY(mid,kind));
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
CREATE TABLE IF NOT EXISTS recipient(nonce TEXT PRIMARY KEY,address_hash TEXT);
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
        self.limits = Limits()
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
        db.execute(
            "create table if not exists processor_identity(singleton integer primary key check(singleton=1),mode text not null)"
        )
        db.execute("insert or ignore into processor_identity values(1,?)", (self.mode,))
        if (
            db.execute(
                "select mode from processor_identity where singleton=1"
            ).fetchone()[0]
            != self.mode
        ):
            raise ValueError("Database mode mismatch")
        if db.execute("pragma user_version").fetchone()[0] == 1:
            for row in db.execute("select fingerprint from pattern").fetchall():
                self.refresh_pattern(db, row[0])
            db.execute("pragma user_version=2")
        if not db.execute(
            "select 1 from pragma_table_info('review_form') where name='session'"
        ).fetchone():
            db.execute("alter table review_form add column session text")
            # Previously reusable links may already have been opened.
            db.execute("update review_form set session='retired',expires=0")
        if not db.execute(
            "select 1 from pragma_table_info('review_form') where name='message_id'"
        ).fetchone():
            db.execute("alter table review_form add column message_id text")
        for name, definition in {
            "parser_version": "integer not null default 1",
            "validation_version": "integer not null default 1",
            "replay_after": "real not null default 0",
            "ledger_baseline": "text",
            "raw_differences": "text",
            "posting_dates": "text",
        }.items():
            if not db.execute(
                "select 1 from pragma_table_info('observation') where name=?", (name,)
            ).fetchone():
                db.execute(f"alter table observation add column {name} {definition}")
        if not db.execute(
            "select 1 from pragma_table_info('receipt_session') where name='attempts'"
        ).fetchone():
            db.execute(
                "alter table receipt_session add column attempts integer not null default 0"
            )
        if not db.execute(
            "select 1 from pragma_table_info('receipt_learning') where name='uses'"
        ).fetchone():
            db.execute(
                "alter table receipt_learning add column uses integer not null default 1"
            )
            db.execute(
                "alter table receipt_learning add column shared integer not null default 0"
            )
        if db.execute(
            "select 1 from sqlite_master where type='table' and name='receipt_vote'"
        ).fetchone():
            db.execute(
                "update receipt_learning set uses=max(1,(select count(*) from receipt_vote v where v.product=receipt_learning.product))"
            )
            db.execute("drop table receipt_vote")
        trim_learning(db)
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
             and not exists(select 1 from finance_retry f where f.item=i.id and f.due>unixepoch()) and (?=0 or i.decision is not null) order by m.created,i.mid,i.idx""",
            (decisions_only,),
        )

    def event(self, item, event, detail=None):
        self.run(
            "insert into audit(item,stamp,event,detail) values(?,?,?,?)",
            (item, time.time(), event, detail),
        )
        log(event, item=item)

    def reopen(self, row, reason):
        # Invalidate every link from the prior review, including open edit sessions.
        with closing(self.connect()) as db, db:
            item = row["id"]
            if not db.execute(
                """update item set state='pending',decision=null,decided=null,error=null,outcome=null,evidence=null,
                payload=json_remove(payload,'$.remember','$.exempt') where id=? and state=?""",
                (item, row["state"]),
            ).rowcount:
                return
            db.execute("delete from remember_request where item=?", (item,))
            db.execute(
                "delete from exemption where scope=json_extract(?,'$.scope')",
                (row["payload"],),
            )
            db.execute("delete from finance_retry where item=?", (item,))
            db.execute("delete from access where item=?", (item,))
            db.execute(
                "insert or replace into pause values(?,0,(select coalesce(max(id),0) from notice where item=?))",
                (item, item),
            )
            db.execute(
                "insert into audit(item,stamp,event,detail) values(?,unixepoch(),'pending',?)",
                (item, reason),
            )
        log("review_reopened", **identity(row))

    def failure(self, row, error):
        attempts = 0
        with closing(self.connect()) as db, db:
            if not db.execute(
                """update item set error=?,
              state=case when state='ready' then 'failed' else state end,
              outcome=case when state in ('ready','failed') then 'failed' else outcome end
              where id=? and state=?""",
                (error, row["id"], row["state"]),
            ).rowcount:
                return
            if row["state"] in (State.READY, State.FAILED):
                attempts = db.execute(
                    """insert into finance_retry values(?,1,unixepoch()+30)
                  on conflict(item) do update set attempts=attempts+1,due=unixepoch()+min(3600,30*(1<<min(attempts,7))) returning attempts""",
                    (row["id"],),
                ).fetchone()[0]
        self.event(row["id"], "retry needed", error)
        if attempts >= self.limits.attempts:
            self.reopen(
                dict(row, state=State.FAILED),
                "Processing retries exhausted. Check Actual before deciding again.",
            )

    def record_decision(self, db, item, action, now):
        if action == "duplicate":
            action = "ignored"
        if action == "ignored":
            db.execute(
                "delete from exemption where scope=(select json_extract(payload,'$.scope') from item where id=?)",
                (item,),
            )
        return db.execute(
            """update item set state=?,decision=?,decided=?,outcome=?,error=null where id=? and state='pending' returning id,mid,idx""",
            (
                State.DONE
                if self.mode == "dry-run" and action == "ignored"
                else State.READY,
                action,
                now,
                Outcome.SKIPPED if action == "ignored" else None,
                item,
            ),
        ).fetchone()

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
        exists(select 1 from notice where item=i.id and sent is not null and id>coalesce((select through from pause where item=i.id and until=0),0)) as reminder,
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
          and (exists(select 1 from pause p where p.item=i.id and p.until=0 and n.id<=p.through
                      and exists(select 1 from notice newer where newer.item=i.id and newer.id>p.through and newer.sent is not null)) or
               (i.mode='live' and i.state in ('verified','completed')) or
               (i.mode='dry-run' and i.state='completed' and (i.outcome='duplicate' or (i.decision in ('approved','ignored') and i.decided is not null))))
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

    def rejected_pairs(self):
        return {
            row["id"]
            for row in self.run("select id from proposal where decision='different'")
        }

    def prune_history(self):
        # Retain financial decisions, edits, source IDs and migration evidence.
        cutoff = time.time() - 365 * 86400
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            db.execute("delete from statement_file where stamp<?", (cutoff,))
            db.execute(
                """delete from notice where cleaned<? and item in
                (select id from item where state='completed')""",
                (cutoff,),
            )
            db.execute(
                "delete from recipient where not exists(select 1 from notice n where n.nonce=recipient.nonce)"
            )
            db.execute(
                """delete from audit where stamp<? and event in ('import requested','retry needed','reminder sent','review requested')
                and item in (select id from item where state='completed')""",
                (cutoff,),
            )
            db.execute(
                """delete from validation_event where stamp<? and id not in
              (select min(id) from validation_event group by mid union select max(id) from validation_event group by mid
               union select min(id) from validation_event where external is not null group by mid)""",
                (cutoff,),
            )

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
        where binding=? and external='[]' and not exists(select 1 from json_each(differences) where value not like '%.merchant')""",
                (binding,),
            )
        }

    def verified_examples(self, key, binding, policy):
        return [
            json.loads(r["payload"])
            for r in self.run(
                """select payload from observation join item using(mid)
            where fingerprint=? and binding=? and policy=? and method='model' and external='[]' and
              not exists(select 1 from json_each(differences) where value not like '%.merchant')""",
                (key, binding, policy),
            )
        ]

    def unverified(self, now):
        return self.run(
            """select o.mid,i.payload from observation o join item i using(mid)
            left join validation_retry v on v.mid=o.mid
            where o.created>? and coalesce(v.next_check,0)<=?
            and not exists(select 1 from item j where j.mid=o.mid and j.decision='ignored')
            and not exists(select 1 from audit a join item j on j.id=a.item where j.mid=o.mid and a.event='edited')
            and o.differences not like '%layout%' and o.differences not like '%account_unresolved%'
            order by o.mid,i.idx""",
            (now - 30 * 86400, now),
        )

    def verify_pattern(self, mid, diff, adjustments=(), observed=()):
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            old = db.execute(
                "select external,fingerprint,ledger_baseline,posting_dates from observation where mid=?",
                (mid,),
            ).fetchone()
            if not old:
                return
            if diff is None:
                db.execute(
                    """insert into validation_retry values(?,1,unixepoch()+900)
                  on conflict(mid) do update set attempts=attempts+1,next_check=unixepoch()+min(86400,900*(1<<min(attempts,7)))""",
                    (mid,),
                )
                return
            db.execute(
                "insert or replace into validation_retry values(?,0,unixepoch()+86400)",
                (mid,),
            )
            baseline = json.loads(old["ledger_baseline"] or "{}")
            if old["external"] == "[]":
                changes = (
                    evidence_log.adjustments_for(baseline, observed, diff)
                    if baseline
                    else []
                )
                if (
                    not baseline
                    and diff
                    and all(x.endswith(".amount_cents") for x in diff)
                ):
                    changes = ["amount"]
                if changes:
                    evidence_log.record_change(db, mid, changes)
                    if diff:
                        return
            if not diff and observed and not baseline:
                db.execute(
                    "update observation set ledger_baseline=? where mid=?",
                    (json.dumps(evidence_log.ledger_snapshot(observed)), mid),
                )
            dates = json.dumps(adjustments) if adjustments else None
            if old["external"] == json.dumps(diff) and old["posting_dates"] == dates:
                return
            evidence_log.snapshot(db, mid, "before_check")
            db.execute(
                "update observation set posting_dates=? where mid=?", (dates, mid)
            )
            if diff:
                db.execute(
                    "delete from exemption where scope in (select json_extract(payload,'$.scope') from item where mid=?)",
                    (mid,),
                )
            row = db.execute(
                "update observation set external=?,checked=? where mid=? returning fingerprint",
                (json.dumps(diff), time.time(), mid),
            ).fetchone()
            evidence_log.snapshot(db, mid, "checked")
            validation = self.refresh_pattern(db, row[0])
        # TraceHandler writes through a separate SQLite connection.
        log("pattern_writer_comparison", pattern=row[0], differences=diff)
        log("pattern_validation", **validation)

    def refresh_pattern(self, db, key):
        kind = db.execute(
            "select kind from pattern where fingerprint=?", (key,)
        ).fetchone()[0]
        observations = db.execute(
            """select differences,external,method,(select count(*) from item i where i.mid=o.mid) n
            from observation o where fingerprint=? order by created desc,rowid desc limit 250""",
            (key,),
        ).fetchall()
        scores = field_scores(kind, reversed(observations))
        db.executemany(
            "insert or replace into reliability values(?,?,?,?,?)",
            [
                (key, f, x["confirmed"], x["failures"], x["active"])
                for f, x in scores.items()
            ],
        )
        total = db.execute(
            "select count(*) from observation where fingerprint=?", (key,)
        ).fetchone()[0]
        critical = [score for field, score in scores.items() if field != "merchant"]
        verified = min(x["confirmed"] for x in critical)
        bad = max(x["failures"] for x in critical)
        status = (
            "disabled"
            if bad >= 2
            else "investigate"
            if bad
            else "active"
            if all(x["active"] for x in critical)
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

            if observation:
                key = observation.key
                db.execute(
                    "insert into pattern(fingerprint,bank,kind,rule,first_seen) values(?,?,?,?,?) on conflict(fingerprint) do update set rule=coalesce(pattern.rule,excluded.rule)",
                    (
                        key,
                        observation.bank,
                        observation.kind,
                        observation.rule,
                        time.time(),
                    ),
                )
                db.execute(
                    "insert into observation(mid,fingerprint,binding,differences,created,policy,method,raw_differences) values(?,?,?,?,?,?,?,?)",
                    (
                        mid,
                        key,
                        observation.binding,
                        observation.differences,
                        time.time(),
                        observation.policy,
                        observation.method,
                        observation.raw,
                    ),
                )
                db.execute(
                    "update observation set parser_version=?,validation_version=? where mid=?",
                    (
                        evidence_log.version(observation.bank, observation.kind),
                        evidence_log.POLICY,
                        mid,
                    ),
                )
                evidence_log.snapshot(db, mid, "initial")
                validation = self.refresh_pattern(db, key)
        if observation:
            log("pattern_validation", **validation)

    def transition(
        self,
        row,
        state: State,
        detail=None,
        outcome: Outcome | None = None,
        *,
        deposit_target=None,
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
            if deposit_target:
                db.execute(
                    "insert or replace into held_deposit values(?,?,?)",
                    (row["id"], deposit_target, row["t"]["auto_clear_on"]),
                )
            db.execute("delete from finance_retry where item=?", (row["id"],))
            if state in (State.VERIFIED, State.DONE):
                if outcome in (Outcome.CREATED, Outcome.UPDATED, Outcome.SIMULATED):
                    db.execute(
                        """insert or replace into exemption select scope,unixepoch() from remember_request r where item=?
                          and not exists(select 1 from item i where json_extract(i.payload,'$.scope')=r.scope and i.decided>unixepoch()-15552000
                            and (i.decision='ignored' or exists(select 1 from audit a where a.item=i.id and a.event='edited')
                              or exists(select 1 from settlement_change c where c.mid=i.mid)))""",
                        (row["id"],),
                    )
                db.execute("delete from remember_request where item=?", (row["id"],))
            db.execute(
                "insert into audit(item,stamp,event,detail) values(?,?,?,?)",
                (row["id"], time.time(), state, detail),
            )

        log("state_changed", **identity(row), previous=row["state"], state=state)

    def notice(self, item, recipient=""):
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
            pause = db.execute("select * from pause where item=?", (item,)).fetchone()
            if pause and (pause["until"] is None or pause["until"] > now):
                return
            if (
                pause
                and pause["until"] == 0
                and last
                and last["id"] <= pause["through"]
            ):
                last = None
            if last and not last["sent"]:
                if not pause or last["id"] > pause["through"]:
                    return dict(last)
                last = None
            if last:
                if not 7 <= datetime.fromtimestamp(now, ZONE).hour < 22:
                    return
                first, count = db.execute(
                    "select min(sent),count(*) from notice where item=? and sent is not null",
                    (item,),
                ).fetchone()
                due = (
                    first + (6 if count == 1 else 24) * 3600
                    if count <= 2
                    else last["sent"] + 48 * 3600
                )
                if not (pause and last["id"] <= pause["through"]) and now < max(
                    due, last["sent"] + 7200
                ):
                    return
            nonce = secrets.token_urlsafe(24)
            if recipient:
                db.execute("insert into recipient values(?,?)", (nonce, ref(recipient)))
            return dict(
                db.execute(
                    "insert into notice(item,nonce,created) values(?,?,?) returning *",
                    (item, nonce, now),
                ).fetchone()
            )

    def decide(self, key, token, recipient=None):
        try:
            nonce, action, _ = token.split(".")
            if action not in (
                *Decision,
                "duplicate",
                "remember",
            ) or not hmac.compare_digest(sign(key, nonce, action), token):
                return False
        except (TypeError, ValueError):
            return False
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            current = db.execute(
                """select n.id,n.item,i.payload from notice n join item i on i.id=n.item
              left join pause p on p.item=i.id where n.nonce=? and i.state='pending' and n.id>coalesce(p.through,0)
              and n.created>=?""",
                (nonce, now - self.limits.review_days * 86400),
            ).fetchone()
            if not current or (
                recipient is not None
                and db.execute(
                    "select 1 from recipient where nonce=? and address_hash<>?",
                    (nonce, ref(recipient)),
                ).fetchone()
            ):
                return False
            item = current["item"]
            t = json.loads(current["payload"])
            scope = t.get("scope")
            if action == "remember" and (
                not scope
                or not t.get("remember")
                or db.execute(
                    "select 1 from item where json_extract(payload,'$.scope')=? and decision='ignored' and decided>?",
                    (scope, now - 180 * 86400),
                ).fetchone()
            ):
                return False
            db.execute(
                "insert into audit(item,stamp,event) values(?,?,?)", (item, now, action)
            )
            if action == "remember":
                db.execute(
                    "insert or replace into remember_request values(?,?)", (item, scope)
                )
                action = "approved"
            row = self.record_decision(db, item, action, now)
        if row:
            log("decision_recorded", decision=action, **identity(row))
        return bool(row)


def sign(key, nonce, action):
    text = nonce + "." + action
    return text + "." + hmac.digest(key, text.encode(), "sha256").hex()


def trim_learning(db):
    db.execute("""delete from receipt_learning where product in (
      select product from receipt_learning order by uses desc, streak desc, rowid desc limit -1 offset 5000)""")
