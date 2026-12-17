from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from .log import job
from .rules import ZONE


def configure_jobs(service, mode):
    scheduler = BackgroundScheduler(
        timezone=ZONE, executors={"default": ThreadPoolExecutor(1)}
    )

    def execute(task):
        with job(task.__name__, mode):
            task()

    for fn, minute, hour in [
        (service.poll, "*/5", "*"),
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

    def wake():
        # Each accepted click is durable before submitting this one-shot job.
        # Queue behind any active job on the same single executor.
        scheduler.add_job(
            execute, "date", args=[service.process], misfire_grace_time=None
        )

    return scheduler, wake
