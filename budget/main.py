import logging
import os
import signal
from contextlib import ExitStack, asynccontextmanager, contextmanager
from threading import current_thread, main_thread

import httpx
import uvicorn

from .clients import Clients
from .config import validate
from .log import Formatter, TraceHandler, configure, exception_fields, log
from .metrics import metrics
from .processor import Service
from .scheduler import configure_jobs
from .store import Store
from .web import create


def make_app(env):
    config = validate(env)
    mode, enabled = config.mode, config.enabled
    store = Store(config.directory / (mode + ".sqlite"), mode)
    http = httpx.Client(timeout=30, trust_env=False)
    try:
        service = Service(store, Clients(env, http), config.key)
        scheduler, queue = configure_jobs(service)
    except Exception:
        http.close()
        raise

    @asynccontextmanager
    async def lifespan(app):
        phase = "startup"
        try:
            with ExitStack() as cleanup:
                cleanup.callback(http.close)
                sink = TraceHandler(store)
                cleanup.callback(sink.close)
                sink.setFormatter(Formatter())
                logger = logging.getLogger("processor")
                metrics.enabled = enabled
                logger.addHandler(metrics)
                cleanup.callback(logger.removeHandler, metrics)
                logger.addHandler(sink)
                cleanup.callback(logger.removeHandler, sink)
                if enabled:
                    scheduler.start()
                    cleanup.callback(scheduler.shutdown, wait=True)
                    cleanup.callback(queue.close)
                    queue.start()
                log("started", mode=mode, scheduler=enabled)
                phase = "runtime"
                yield
                phase = "shutdown"
        except Exception as exc:
            # ASGI reports lifespan failures to Uvicorn without propagating them to run().
            app.state.lifecycle_failed = True
            log(phase + "_failed", **exception_fields(exc))
            raise

    app = create(
        service,
        lifespan,
        (lambda: queue.put("decision")) if enabled else None,
        cleanup=(lambda: queue.put("cleanup")) if enabled else None,
    )
    if enabled:
        app.state.workers = queue
    return app


class ProcessorServer(uvicorn.Server):
    phase = "startup"

    @contextmanager
    def capture_signals(self):
        # This process owns its lifecycle. Uvicorn's default signal replay after
        # cleanup is denied by the cluster's container security profile.
        if current_thread() is not main_thread():
            yield
            return
        previous = {}
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, self.handle_exit)
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    async def main_loop(self):
        self.phase = "runtime"
        await super().main_loop()

    async def shutdown(self, sockets=None):
        self.phase = "shutdown"
        log("shutdown_started")
        await super().shutdown(sockets=sockets)


def run(env, *, port=8080):
    server = None
    try:
        app = make_app(env)
        server = ProcessorServer(
            uvicorn.Config(
                app,
                host="0.0.0.0",
                port=port,
                lifespan="on",
                log_config=None,
                access_log=False,
            )
        )
        server.run()
        if getattr(app.state, "lifecycle_failed", False):
            return 1
        if not server.started:
            log("startup_failed", error="ServerNotStarted")
            return 1
        log("shutdown_complete")
        return 0
    except (Exception, SystemExit) as exc:
        if (
            isinstance(exc, SystemExit)
            and server
            and getattr(app.state, "lifecycle_failed", False)
        ):
            return 1
        phase = server.phase if server else "startup"
        cause = (
            exc.__context__ if isinstance(exc, SystemExit) and exc.__context__ else exc
        )
        log(phase + "_failed", **exception_fields(cause))
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    configure()
    raise SystemExit(run(os.environ))
