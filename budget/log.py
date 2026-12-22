import hashlib
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .metrics import metrics


def exception_fields(exc):
    # Never serialize exception text, locals, credentials or full paths.
    fields = dict(error=type(exc).__name__)
    if getattr(exc, "errno", None) is not None:
        fields["errno"] = exc.errno
    tb = exc.__traceback__
    if tb:
        while tb.tb_next:
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        fields.update(
            file=Path(code.co_filename).name, function=code.co_name, line=tb.tb_lineno
        )
    return fields


class Formatter(logging.Formatter):
    def format(self, record):
        fields = dict(getattr(record, "fields", {}))
        if record.exc_info and record.exc_info[1]:
            fields.update(exception_fields(record.exc_info[1]))
        return json.dumps(
            dict(
                timestamp=datetime.fromtimestamp(record.created, UTC).isoformat(),
                level=record.levelname,
                component=record.name,
                event=getattr(
                    record, "event", "runtime_failed" if record.exc_info else "runtime"
                ),
                **fields,
            )
        )


def configure():
    handler = logging.StreamHandler()
    handler.setFormatter(Formatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("httpx", "httpcore", "apscheduler", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)


def log(event, **fields):
    fields = {**(_context.get() or {}), **fields}
    if "error" in fields and _stats.get() is not None:
        _stats.get()["errors"] += 1
    metrics.record(event, fields)
    logging.getLogger("processor").log(
        logging.ERROR if "error" in fields else logging.INFO,
        event,
        extra={"event": event, "fields": fields},
    )


# Link events by source even when a retry happens in a later scheduled job.
_context = ContextVar("trace_fields", default=None)
_stats = ContextVar("run_stats", default=None)


def ref(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def identity(row):
    return dict(
        mail_ref=ref(row["mid"]),
        item=row["id"],
        txn_index=row["idx"],
        trace_id=f"{ref(row['mid'])}-{row['idx']}",
    )


@contextmanager
def context(**fields):
    token = _context.set({**(_context.get() or {}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def traced_rows(rows, stage):
    for row in rows:
        with context(**identity(row), stage=stage):
            yield row


@contextmanager
def job(name, mode):
    stats = {"errors": 0}
    token = _stats.set(stats)
    start = time.monotonic()
    with context(job=name, mode=mode, run_id=uuid4().hex[:16]):
        log("job_started")
        try:
            yield
        except Exception as exc:
            log("job_failed", error=type(exc).__name__, duration_ms=elapsed(start))
        else:
            log(
                "job_finished",
                duration_ms=elapsed(start),
                errors=stats["errors"],
                outcome="with_errors" if stats["errors"] else "ok",
            )
        finally:
            _stats.reset(token)


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 1)


class TraceHandler(logging.Handler):
    """Best-effort, bounded local trace. Never turn a logging failure into a retry."""

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.prune_at = 0

    def emit(self, record):
        fields = getattr(record, "fields", {})
        if not fields.get("mail_ref"):
            return
        try:
            if time.time() >= self.prune_at:
                self.store.run(
                    "delete from trace where stamp < ?", (time.time() - 30 * 86400,)
                )
                self.prune_at = time.time() + 3600
            self.store.run(
                "insert into trace(stamp,mail_ref,item,entry) values(?,?,?,?)",
                (
                    record.created,
                    fields["mail_ref"],
                    fields.get("item"),
                    self.format(record),
                ),
            )
        except Exception as exc:
            logging.getLogger("trace_store").error(
                "trace_write_failed",
                extra={
                    "event": "trace_write_failed",
                    "fields": {"error": type(exc).__name__},
                },
            )
