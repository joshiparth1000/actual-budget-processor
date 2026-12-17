import json
import logging
from datetime import UTC, datetime


class Formatter(logging.Formatter):
    def format(self, record):
        return json.dumps(
            dict(
                timestamp=datetime.fromtimestamp(record.created, UTC).isoformat(),
                level=record.levelname,
                component=record.name,
                event=getattr(record, "event", "runtime"),
                **getattr(record, "fields", {}),
            )
        )


def configure():
    handler = logging.StreamHandler()
    handler.setFormatter(Formatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("httpx", "httpcore", "apscheduler", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)


def log(event, **fields):
    logging.getLogger("processor").log(
        logging.ERROR if "error" in fields else logging.INFO,
        event,
        extra={"event": event, "fields": fields},
    )
