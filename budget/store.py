import hmac
import json
import secrets
import sqlite3
import time
from contextlib import closing

from .log import identity, log
from .rules import norm

SCHEMA = """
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
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db:
            db.execute("pragma journal_mode=WAL")
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("pragma foreign_keys=ON")
        return db

    def run(self, sql, args=()):
        with closing(self.connect()) as db, db:
            return [dict(row) for row in db.execute(sql, args)]

    def save(self, mail, rows):
        with closing(self.connect()) as db, db:
            mid = mail["id"]
            if not db.execute(
                "update mail set state='active',thread=?,error=null where mid=? and state='queued'",
                (mail["threadId"], mid),
            ).rowcount:
                raise ValueError("Already parsed")
            for t in rows:
                db.execute(
                    "insert into item(mid,idx,payload,state,account,merchant) values(?,?,?,?,?,?)",
                    (
                        mid,
                        t["index"],
                        json.dumps(t),
                        t["state"],
                        t["account"],
                        norm(t["merchant"]),
                    ),
                )

    def transition(self, row, state, detail=None):
        with closing(self.connect()) as db, db:
            if not db.execute(
                "update item set state=?,error=null,processed=? where id=? and state=?",
                (
                    state,
                    time.time() if state == "done" else None,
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
            if action not in ("approved", "ignored") or not hmac.compare_digest(
                sign(key, nonce, action), token
            ):
                return False
        except (TypeError, ValueError):
            return False
        now = time.time()
        with closing(self.connect()) as db, db:
            row = db.execute(
                """update item set state=?,decision=?,decided=? where state='pending' and id=(
   select item from notice n where nonce=?) returning id,mid,idx""",
                (action, action, now, nonce),
            ).fetchone()
        if row:
            log("decision_recorded", decision=action, **identity(row))
        return bool(row)


def sign(key, nonce, action):
    text = nonce + "." + action
    return text + "." + hmac.digest(key, text.encode(), "sha256").hex()
