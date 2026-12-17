import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from .clients import Clients
from .log import Formatter, TraceHandler, configure, job, log
from .rules import ZONE
from .service import Service, error_name
from .store import Store
from .web import create


def make_app(env):
    mode = env.get("MODE", "dry-run")
    if mode not in ("live", "dry-run"):
        raise ValueError("Invalid MODE")
    enabled = env.get("SCHEDULER_ENABLED", "true") == "true"
    required = (
        "CLIENT_ID",
        "CLIENT_SECRET",
        "REFRESH_TOKEN",
        "BUDGET_ID",
        "ACTUAL_KEY",
        "LITELLM_URL",
        "LITELLM_KEY",
        "REVIEW_TO",
        "PUBLIC_URL",
        "SIGNING_KEY",
    )
    for k in required if enabled else ("BUDGET_ID", "PUBLIC_URL", "SIGNING_KEY"):
        if not env.get(k):
            raise ValueError("Missing " + k)
    origin = urlsplit(env["PUBLIC_URL"])
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.path not in ("", "/")
        or origin.query
        or origin.fragment
        or origin.username
    ):
        raise ValueError("Invalid PUBLIC_URL")
    if len(env["SIGNING_KEY"]) < 32:
        raise ValueError("Signing key must have at least 32 characters")
    directory = Path(env.get("DATA_DIR", "/data"))
    directory.mkdir(exist_ok=True, parents=True)
    store = Store(directory / (mode + ".sqlite"))
    http = httpx.Client(timeout=30, trust_env=False)
    service = Service(store, Clients(env, http), env["SIGNING_KEY"].encode())
    scheduler = BackgroundScheduler(
        timezone=ZONE, executors={"default": ThreadPoolExecutor(1)}
    )

    def execute(task):
        with job(task.__name__, mode):
            task()

    for fn, minute, hour in [
        (service.discover, "0,15,30,45", "*"),
        (service.ingest, "5,20,35,50", "*"),
        (service.process, "10,25,40,55", "*"),
        (service.notify, "0,15,30,45", "*"),
        (service.clear, "55", "23"),
    ]:
        scheduler.add_job(
            execute,
            "cron",
            args=[fn],
            minute=minute,
            hour=hour,
            id=fn.__name__,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
        )

    @asynccontextmanager
    async def lifespan(app):
        sink = TraceHandler(store)
        sink.setFormatter(Formatter())
        logger = logging.getLogger("processor")
        logger.addHandler(sink)
        if enabled:
            scheduler.start()
        log("started", mode=mode, scheduler=enabled)
        try:
            yield
        finally:
            if enabled:
                scheduler.shutdown(wait=True)
            logger.removeHandler(sink)
            sink.close()
            http.close()

    return create(service, lifespan)


if __name__ == "__main__":
    os.umask(0o077)
    configure()
    try:
        uvicorn.run(
            make_app(os.environ),
            host="0.0.0.0",
            port=8080,
            log_config=None,
            access_log=False,
        )
    except Exception as exc:
        log("startup_failed", error=error_name(exc))
        raise SystemExit(1) from None
