from apscheduler.schedulers.background import BackgroundScheduler

from .rules import ZONE
from .work import Queue


def configure_jobs(service):
    scheduler = BackgroundScheduler(timezone=ZONE)
    queue = Queue(service)
    for kind, minute, hour in [
        ("poll", "*/5", "*"),
        ("notify", "*/15", "*"),
        ("clear", "55", "23"),
        ("scan", "15", "8"),
        ("maintenance", "30", "3"),
    ]:
        scheduler.add_job(
            queue.put,
            "cron",
            args=[kind],
            minute=minute,
            hour=hour,
            id=kind,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
        )
    scheduler.add_job(queue.renew, "interval", seconds=30, id="renew", timezone=ZONE)
    return scheduler, queue
