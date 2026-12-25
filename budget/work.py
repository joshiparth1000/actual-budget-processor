"""SQLite-backed work for a single Recreate replica. No network I/O inside claims."""

import secrets
import time
from contextlib import closing
from threading import Event, Lock, Thread

from . import actions, recurring
from .batch import Batch
from .log import context, job, log, ref

LANES = {
    "decision": "writer",
    "scan": "recurring",
    "maintenance": "learn",
    "digest": "notice",
    "proposals": "writer",
    "route": "writer",
    "clear": "writer",
    "poll": "discovery",
    "extract": "extract",
    "notify": "notice",
    "cleanup": "cleanup",
    "reconcile": "reconcile",
    "scout": "learn",
}


class Queue:
    def __init__(self, service):
        self.service = service
        self.db = service.store
        self.stop = Event()
        self.integrity_ok = True
        self.threads = []
        self.active = set()
        self.guard = Lock()
        self.signals = {lane: Event() for lane in LANES.values()}

    def put(self, kind, target=""):
        lane = LANES[kind]
        self.db.run(
            """insert into work(kind,target,lane,created,due) values(?,?,?,unixepoch(),unixepoch())
          on conflict(kind,target) do update set again=1 where work.owner is not null and work.kind!='extract'""",
            (kind, target, lane),
        )
        self.signals[lane].set()

    def claim(self, lane):
        now = time.time()
        with closing(self.db.connect()) as db, db:
            db.execute("begin immediate")
            row = db.execute(
                """update work set owner=?,lease=?,attempt=attempt+1 where rowid=(
                select rowid from work where lane=? and due<=? and (owner is null or lease<?)
                order by (created<?) desc,case kind when 'decision' then 0 when 'proposals' then 1 when 'route' then 2 else 3 end,created,rowid limit 1)
                returning *""",
                (secrets.token_hex(16), now + 120, lane, now, now, now - 900),
            ).fetchone()
            return dict(row) if row else None

    def finish(self, row, failed, error="RuntimeError"):
        owner = row["owner"]
        with closing(self.db.connect()) as db, db:
            if (
                failed
                and row["attempt"] >= self.db.limits.attempts
                and row["kind"] == "extract"
            ):
                if db.execute("delete from work where owner=?", (owner,)).rowcount:
                    db.execute(
                        "insert or replace into failed_job(kind,target,lane,stamp,error) values(?,?,?,unixepoch(),?)",
                        (row["kind"], row["target"], row["lane"], error),
                    )
                return
            if failed:
                delay = min(3600, 15 * 2 ** min(row["attempt"], 8)) + secrets.randbelow(
                    15
                )
                db.execute(
                    "update work set owner=null,lease=null,due=?,again=0 where owner=?",
                    (time.time() + delay, owner),
                )
            else:
                db.execute("delete from work where owner=? and again=0", (owner,))
                db.execute(
                    "update work set again=0,owner=null,lease=null,attempt=0,due=unixepoch(),created=unixepoch() where owner=?",
                    (owner,),
                )

    def execute(self, row):
        s = self.service
        kind = row["kind"]
        if not self.integrity_ok and kind != "maintenance":
            raise RuntimeError("SQLite integrity check failed")
        if kind == "poll":
            ok = s.discover_all()
            for mail in self.db.run(
                "select mid from mail where state='queued' and not exists(select 1 from failed_job f where f.target=mail.mid and f.kind='extract') order by created,rowid limit 500"
            ):
                self.put("extract", mail["mid"])
            self.put("route")
            self.put("reconcile")
            self.put("scout")
            if not ok:
                raise RuntimeError("Incomplete discovery")
        elif kind == "maintenance":
            self.maintain()
        elif kind == "scan":
            recurring.scan(s)
            self.put("digest")
        elif kind == "digest":
            actions.deliver(s)
        elif kind == "proposals":
            actions.process(s)
            if self.db.run(
                "select 1 from proposal where state='queued' and due<=? limit 1",
                (time.time(),),
            ):
                self.put("proposals")
        elif kind == "extract":
            mid = row["target"]
            if self.db.run("select 1 from mail where mid=? and state='queued'", (mid,)):
                with context(mail_ref=ref(mid)):
                    s.ingest_mail(mid, Batch(s.api))
                if self.db.run(
                    "select 1 from mail where mid=? and state='queued'", (mid,)
                ):
                    raise RuntimeError("Extraction failed")
            self.put("route")
        elif kind in ("route", "decision"):
            s.process(Batch(s.api) if kind == "route" else None, effects=False)
            self.put("cleanup")
            self.put("proposals")
            self.put("digest")
            self.put("notify")
        elif kind == "notify":
            s.notify()
            if self.db.outstanding_notices() or (s.live and self.db.sources_to_clean()):
                self.put("cleanup")
        elif kind == "cleanup":
            s.reviews.cleanup()
            if self.db.outstanding_notices() or (s.live and self.db.sources_to_clean()):
                raise RuntimeError("Cleanup incomplete")
        elif kind in ("scout", "reconcile"):
            getattr(s.learner, kind)()
        else:
            getattr(s, kind)()

    def perform(self, row):
        with self.guard:
            self.active.add(row["owner"])
        try:
            self._perform(row)
        finally:
            with self.guard:
                self.active.discard(row["owner"])

    def _perform(self, row):
        with job(row["kind"], self.db.mode):
            try:
                self.execute(row)
            except Exception as exc:
                self.finish(row, True, type(exc).__name__)
                raise
            self.finish(row, False)

    def loop(self, lane):
        signal = self.signals[lane]
        while not self.stop.is_set():
            try:
                signal.clear()
                row = self.claim(lane)
                if not row:
                    signal.wait(5)
                    continue
                self.perform(row)
            except Exception as exc:
                log("worker_failure", error=type(exc).__name__)
                self.stop.wait(2)

    def start(self):
        # Recreate strategy guarantees no previous owner is still running.
        self.db.run("update work set lease=0 where owner is not null")
        self.maintain()
        self.put("decision")
        self.put("poll")
        for lane in [*self.signals, "extract"]:
            thread = Thread(target=self.loop, args=(lane,), name=lane, daemon=True)
            thread.start()
            self.threads.append(thread)

    def maintain(self):
        from .metrics import metrics

        try:
            result = self.db.run("pragma quick_check(1)")
            self.integrity_ok = result == [{"quick_check": "ok"}]
            metrics.integrity(self.integrity_ok)
            if not self.integrity_ok:
                return
        except Exception:
            self.integrity_ok = False
            metrics.integrity(False)
            raise
        self.db.run(
            "delete from validation_retry where mid in (select mid from observation where created<unixepoch()-2592000)"
        )
        self.db.run("delete from access where expires<unixepoch()-86400")
        self.db.prune_history()
        self.db.run("delete from layout_sample where stamp<unixepoch()-7776000")
        self.db.run(
            "update proposal set payload='{}' where state in ('verified','simulated','ignored','existing','sent') and coalesce(decided,issued)<unixepoch()-7776000 and payload!='{}'"
        )

    def renew(self):
        with self.guard:
            owners = tuple(self.active)
        if owners:
            placeholders = ",".join("?" for _ in owners)
            self.db.run(
                f"update work set lease=unixepoch()+120 where owner in ({placeholders}) and lease>unixepoch()",
                owners,
            )

    def close(self):
        self.stop.set()
        for signal in self.signals.values():
            signal.set()
        for thread in self.threads:
            thread.join()
