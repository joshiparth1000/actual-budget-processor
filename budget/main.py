import logging
import os
from contextlib import asynccontextmanager

import httpx
import uvicorn

from .clients import Clients
from .config import validate
from .log import Formatter, TraceHandler, configure, log
from .processor import Service, error_name
from .scheduler import configure_jobs
from .store import Store
from .web import create


def make_app(env):
    config = validate(env)
    mode, enabled = config.mode, config.enabled
    store = Store(config.directory / (mode + ".sqlite"), mode)
    http = httpx.Client(timeout=30, trust_env=False)
    service = Service(store, Clients(env, http), config.key)
    scheduler, wake = configure_jobs(service, mode)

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

    return create(service, lifespan, wake if enabled else None)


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
