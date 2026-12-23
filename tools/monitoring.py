"""Generate Grafana dashboard and Prometheus-compatible recording-free alerts."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "monitoring"


def generate():
    panels = []
    for i, (title, query) in enumerate(
        [
            ("Mode · 0 dry run / 1 live", "live"),
            ("Pending reviews", "reviews_pending"),
            ("Processing events", "events_total"),
            ("Mail cleanup delay (seconds)", "cleanup_age_seconds"),
            ("Remembered merchants", "exemptions"),
            ("Service calls", "requests_total"),
            ("Model time (seconds)", "model_seconds_total"),
            ("Prompt tokens", "prompt_tokens_total"),
            ("Completion tokens", "completion_tokens_total"),
            ("Active templates", "patterns_active"),
            ("Suspended templates", "patterns_suspended"),
            ("Pending reconciliation", "awaiting_evidence"),
            ("Fields awaiting validation after a discrepancy", "suspended_fields"),
            ("Statement and schedule approvals", "queued_decisions"),
            ("Failed extractions", "failed_jobs"),
            ("SQLite failures", "sqlite_errors_total"),
            ("Jobs queued", "queue_depth"),
            ("Oldest work (seconds)", "queue_age_seconds"),
            ("Repeated retries", "retrying"),
            ("Approval delay (seconds)", "approval_age_seconds"),
            ("Scheduler enabled", "scheduler_enabled"),
            ("Waiting for first successful poll", "never_polled"),
            ("Oldest pending review (seconds)", "oldest_pending_notice_seconds"),
            ("Held deposits awaiting clearance", "held_deposits"),
            ("Expired schedule offers", "expired_schedules"),
            (
                "PVC usage (%)",
                '100*(1-kubelet_volume_stats_available_bytes{persistentvolumeclaim="actual-budget-processor"}/kubelet_volume_stats_capacity_bytes{persistentvolumeclaim="actual-budget-processor"})',
            ),
            (
                "Processor logs",
                '{namespace="automation",pod=~"actual-budget-processor-.+"} | json',
            ),
        ]
    ):
        logs = query.startswith("{")
        expr = query if logs or query.startswith("100") else "budget_processor_" + query
        if query.endswith("_total"):
            expr = f"increase({expr}[15m])"
        panels.append(
            dict(
                id=i + 1,
                title=title,
                type="logs" if logs else "stat" if i < 2 else "timeseries",
                datasource=dict(
                    type="loki" if logs else "prometheus",
                    uid="${logs}" if logs else "${metrics}",
                ),
                gridPos=dict(x=i % 2 * 12, y=i // 2 * 8, w=12, h=8),
                targets=[dict(refId="A", expr=expr)],
            )
        )
    dashboard = dict(
        uid="actual-budget-processor",
        title="Actual Budget processor",
        schemaVersion=39,
        refresh="30s",
        panels=panels,
        templating=dict(
            list=[
                dict(name=n, type="datasource", query=q)
                for n, q in [("metrics", "prometheus"), ("logs", "loki")]
            ]
        ),
    )
    rules = []
    for name, expr, delay in [
        ("Unavailable", "absent(budget_processor_live)", "5m"),
        ("PollMissing", "time()-budget_processor_last_poll_seconds>900", "1m"),
        ("SchedulerDisabled", "budget_processor_scheduler_enabled==0", "5m"),
        ("UnexpectedLive", "budget_processor_live==1", "0m"),
        ("ApprovalStuck", "budget_processor_approval_age_seconds>600", "1m"),
        ("ActualUnavailable", "budget_processor_actual_failure_since>0", "15m"),
        ("OAuthFailure", "budget_processor_oauth_failure_since>0", "5m"),
        (
            "DuplicateMatches",
            "increase(budget_processor_duplicate_writes_total[10m])>0",
            "0m",
        ),
        ("IntegrityCheck", "budget_processor_integrity_failed>0", "0m"),
        ("ModelFailures", "budget_processor_model_failure_since>0", "10m"),
        ("CleanupDelayed", "budget_processor_cleanup_age_seconds>900", "1m"),
        ("QueueDelayed", "budget_processor_queue_age_seconds>900", "1m"),
        ("FailedJobs", "budget_processor_failed_jobs>0", "1m"),
        ("ProposalRetries", "budget_processor_proposal_retries>0", "5m"),
        (
            "SQLiteContention",
            "increase(budget_processor_sqlite_errors_total[15m])>=3",
            "1m",
        ),
        ("RepeatedRetries", "budget_processor_retrying>0", "5m"),
        ("VolumeFull", panels[-2]["targets"][0]["expr"] + ">80", "10m"),
        (
            "SlowModel",
            'increase(budget_processor_model_seconds_total[30m])/increase(budget_processor_events_total{event="model_validated"}[30m])>60',
            "15m",
        ),
        ("TemplateDrift", "delta(budget_processor_patterns_suspended[1h])>=2", "5m"),
    ]:
        rules.append(
            dict(
                alert="Budget" + name,
                expr=expr,
                **{"for": delay},
                labels=dict(
                    service="actual-budget-processor",
                    severity="critical" if len(rules) < 9 else "warning",
                ),
                annotations={"summary": "Actual Budget processor · " + name},
            )
        )
    for path, data in [
        ("dashboards/processor.json", dashboard),
        (
            "alerts/processor.json",
            dict(groups=[dict(name="budget-processor", rules=rules)]),
        ),
    ]:
        (ROOT / path).write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    generate()
