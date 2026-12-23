"""Generate Grafana dashboard and Prometheus-compatible recording-free alerts."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "monitoring"


def generate():
    volume_usage = '100*(1-kubelet_volume_stats_available_bytes{persistentvolumeclaim="actual-budget-processor"}/kubelet_volume_stats_capacity_bytes{persistentvolumeclaim="actual-budget-processor"})'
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
                volume_usage,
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
    for title, expr, description in [
        (
            "Learning templates",
            "budget_processor_patterns_learning",
            "Templates still accumulating confirmations.",
        ),
        (
            "Templates awaiting evidence",
            "budget_processor_templates_awaiting",
            "At least one message lacks independent ledger evidence.",
        ),
        (
            "Extraction agreement (%)",
            "100 * budget_processor_aligned_samples / (budget_processor_verified_samples > 0)",
            "Share of model observations with external evidence and no unresolved differences. Includes merchant differences. No value until evidence exists.",
        ),
        (
            "AI extractions avoided",
            "budget_processor_direct_extractions",
            "Messages extracted directly since database creation. Excludes other model calls.",
        ),
        (
            "Messages with later ledger changes",
            "budget_processor_ledger_changes",
            "Distinct previously verified messages with later changes.",
        ),
        (
            "Historical checks deferred",
            "budget_processor_replay_deferred",
            "Re-evaluation will retry when original evidence is available.",
        ),
    ]:
        i = len(panels) + 1
        panels.append(
            dict(
                id=i,
                title=title,
                description=description,
                type="stat",
                datasource=dict(type="prometheus", uid="${metrics}"),
                gridPos=dict(
                    x=((i - 28) % 3) * 8, y=112 + ((i - 28) // 3) * 4, w=8, h=4
                ),
                targets=[dict(refId="A", expr=expr, instant=True, range=False)],
            )
        )
    panels.append(
        dict(
            id=len(panels) + 1,
            title="Template validation progress",
            type="table",
            description="Confirmed messages since the last critical discrepancy. Summaries also require 25 transaction rows. First 64 local template slots. Reason shows the leading discrepancy or a resolved adjustment.",
            datasource=dict(type="prometheus", uid="${metrics}"),
            gridPos=dict(x=0, y=120, w=24, h=10),
            targets=[
                dict(
                    refId="A",
                    expr="max by (slot,bank,kind,status,reason,required) (budget_processor_template_confirmations)",
                    instant=True,
                    range=False,
                    format="table",
                )
            ],
            transformations=[
                dict(
                    id="organize",
                    options=dict(
                        excludeByName={"Time": True},
                        indexByName={
                            name: i
                            for i, name in enumerate(
                                [
                                    "slot",
                                    "bank",
                                    "kind",
                                    "status",
                                    "Value",
                                    "required",
                                    "reason",
                                ]
                            )
                        },
                        renameByName={
                            "Value": "Confirmed",
                            "required": "Required",
                            "slot": "Template",
                            "bank": "Bank",
                            "kind": "Type",
                            "status": "Status",
                            "reason": "Reason",
                        },
                    ),
                )
            ],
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
        ("VolumeFull", volume_usage + ">80", "10m"),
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
