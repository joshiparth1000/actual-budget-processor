"""Aggregate operational signals only. Never copy arbitrary log fields to labels."""

import logging
import time
from collections import Counter
from threading import Lock

from .learning import THRESHOLD
from .patterns import SUBJECTS


def template_metrics(db):
    # Stable local slots bound cardinality. Never expose hashes or user-controlled labels.
    rows = db.run("""select p.rowid slot,p.bank,p.kind,p.status,p.verified,
        (select field from reliability r where r.fingerprint=p.fingerprint and r.failures>0
         and field!='merchant' order by failures desc,field limit 1) failed,
        exists(select 1 from observation o where o.fingerprint=p.fingerprint and external like '%imported_id%') identity_conflict,
        exists(select 1 from observation o join ledger_change l using(mid) where o.fingerprint=p.fingerprint) adjusted,
        exists(select 1 from observation o where o.fingerprint=p.fingerprint and raw_differences!='[]' and differences='[]') normalized
        from pattern p where p.rowid between 1 and 64 order by p.rowid""")
    for row in rows:
        bank = row["bank"] if row["bank"] in SUBJECTS else "other"
        kind = row["kind"] if row["kind"] in SUBJECTS.get(bank, {}) else "unknown"
        status = row["status"]
        if status not in ("learning", "active", "investigate", "disabled"):
            continue
        failed = row["failed"]
        if failed:
            reason = (
                "import_id"
                if row["identity_conflict"]
                else failed
                if failed
                in ("account", "amount_cents", "bank_reference", "count", "date")
                else "other"
            )
        elif row["adjusted"]:
            reason = "ledger_change"
        elif row["normalized"]:
            reason = "normalized"
        else:
            reason = "verified" if status == "active" else "collecting"
        required = THRESHOLD.get(kind, 10)
        yield (
            f'template_confirmations{{slot="{row["slot"]}",bank="{bank}",kind="{kind}",status="{status}",reason="{reason}",required="{required}"}}',
            row["verified"] or 0,
        )


class Metrics(logging.Handler):
    def __init__(self):
        super().__init__()
        self.guard = Lock()
        self.values = Counter(duplicate_writes_total=0, sqlite_errors_total=0)
        self.enabled = False

    def emit(self, record):
        try:
            self.record(
                getattr(record, "event", "runtime"), getattr(record, "fields", {})
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            # Bad telemetry cannot fail a transaction.
            return

    def integrity(self, ok):
        with self.guard:
            self.values["integrity_failed"] = int(not ok)

    def record(self, event, fields):
        with self.guard:
            if fields.get("error") == "OperationalError":
                self.values["sqlite_errors_total"] += 1
            if event.isidentifier() and event.isascii() and len(event) <= 50:
                self.values[f'events_total{{event="{event}"}}'] += 1
            if (
                event == "job_finished"
                and fields.get("job") == "poll"
                and not fields.get("errors")
            ):
                self.values["last_poll_seconds"] = time.time()
            if event == "model_validated":
                self.values["model_seconds_total"] += fields["duration_ms"] / 1000
                for key in ("prompt_tokens", "completion_tokens"):
                    value = fields.get(key)
                    if type(value) is int:
                        self.values[key + "_total"] += value
            if event in ("request_finished", "request_failed"):
                group = fields["operation"].split(".")[0]
                if group in ("actual", "oauth", "gmail", "model"):
                    self.values[
                        f'requests_total{{service="{group}",outcome="{event}"}}'
                    ] += 1
                    if event == "request_finished":
                        self.values[group + "_failure_since"] = 0
                    elif not self.values[group + "_failure_since"]:
                        self.values[group + "_failure_since"] = time.time()
            if event == "verification" and fields.get("matches", 0) > 1:
                self.values["duplicate_writes_total"] += 1

    def render(self, db):
        with self.guard:
            values = dict(self.values)
        values.setdefault("last_poll_seconds", 0)
        values["scheduler_enabled"] = int(self.enabled)
        values["never_polled"] = int(not values["last_poll_seconds"])
        values["live"] = int(db.mode == "live")
        for name, sql in {
            "suspended_fields": "count(*) from reliability where failures>0",
            "receipt_month_micros": "sum(micros) from receipt_usage where month=strftime('%Y-%m','now')",
            "receipt_month_calls": "sum(calls) from receipt_usage where month=strftime('%Y-%m','now')",
            "failed_jobs": "count(*) from failed_job",
            "proposal_retries": "count(*) from proposal where state='queued' and attempts>=5",
            "failed_items": "count(*) from item where state='failed'",
            "queued_decisions": "count(*) from proposal where state='queued'",
            "queue_depth": "count(*) from work",
            "queue_age_seconds": "unixepoch()-min(created) from work",
            "retrying": "count(*) from work where attempt>=5",
            "reviews_pending": "count(*) from item where state='pending'",
            "approval_age_seconds": "unixepoch()-min(decided) from item where decision='approved' and state in ('ready','failed')",
            "oldest_pending_notice_seconds": "unixepoch()-min(n.sent) from notice n join item i on i.id=n.item where n.sent is not null and n.cleaned is null and i.state='pending'",
            "expired_schedules": "count(*) from proposal where state='expired' and kind='schedule'",
            "held_deposits": "count(*) from held_deposit",
            "cleanup_age_seconds": "unixepoch()-min(i.decided) from item i join notice n on i.id=n.item where n.sent is not null and n.cleaned is null and i.decided is not null",
            "patterns_learning": "count(*) from pattern where status='learning'",
            "templates_awaiting": "count(distinct fingerprint) from observation where external is null",
            "direct_extractions": "count(*) from observation where method='direct'",
            "verified_samples": "count(*) from observation where method='model' and external is not null",
            "aligned_samples": "count(*) from observation where method='model' and external='[]' and differences='[]'",
            "ledger_changes": "count(distinct mid) from ledger_change",
            "replay_deferred": "count(*) from observation where replay_after>0",
            "patterns_active": "count(*) from pattern where status='active'",
            "patterns_suspended": "count(*) from pattern where status in ('investigate','disabled')",
            "exemptions": "count(*) from exemption",
            "awaiting_evidence": "count(*) from observation where external is null and created>unixepoch()-2592000",
        }.items():
            values[name] = (
                db.run("select " + sql.replace(" from ", " as value from ", 1))[0][
                    "value"
                ]
                or 0
            )
        values.update(template_metrics(db))
        return "".join(f"budget_processor_{k} {v}\n" for k, v in sorted(values.items()))


metrics = Metrics()
