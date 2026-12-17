# Actual Budget processor

Port of the active **ActualBudget Import Transaction** n8n workflow. [PARITY.md](PARITY.md) maps all 108 nodes and outputs. The K3s dry run is staged with the scheduler disabled pending Gmail authorization.

## Runtime

Use one Python process, one replica and a persistent writable /data volume. The included Deployment uses Recreate, a ClusterIP Service, a PVC and the existing automation namespace. The deployment manifest pins a tested GHCR build and keeps scheduling disabled until Gmail is configured. GitHub Actions tests pull requests and publishes application changes on main as latest and sha-<commit>. Rollouts are explicit. Verify anonymous access before applying deployment.yaml. The image contains the Python source, prompt and bank filters. Keep personal configuration, OAuth tokens and financial records outside the build context. The companion review-ingress.yaml routes the two exact paths on the existing budget host. No dashboard or transaction-completion messages are included.

| Setting | Meaning |
|---|---|
| SCHEDULER_ENABLED | Explicitly false in deployment.yaml while staging. Enabling starts the five scheduled jobs and requires full credentials. |
| MODE | Defaults to dry-run. Only live enables Gmail label and thread modifications and Actual writes. Each mode opens a separate SQLite file. |
| CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN | Gmail OAuth offline credentials for the source mailbox. Dry run needs read and send access. Live requires gmail.modify. Gmail must have the four existing activebudget labels. |
| ACTUAL_URL, BUDGET_ID | API root including /v1 (default http://actualbudget-api:5007/v1) and budget sync ID |
| ACTUAL_HEADER, ACTUAL_KEY | Header name (default X-API-KEY) and complete value, including any prefix required by the server. Check against the deployed adapter. |
| LITELLM_URL, LITELLM_KEY, MODEL | OpenAI-compatible base ending in /v1, bearer key and model (default nemotron-super) |
| PUBLIC_URL, REVIEW_TO | Dedicated HTTPS origin and review mailbox. Use a different origin from the active n8n routes. |
| SIGNING_KEY | Stable random secret of at least 32 characters. Keep separate from database backups. Rotation invalidates outstanding links. |
| DATA_DIR | SQLite directory, default /data. Protect the database and WAL as financial data. |

Route only GET /webhook/activebudget-review-confirm and POST /webhook/activebudget-review-decision through TLS. Suppress query strings and request bodies in proxy logs. GET serves the auto-submitting form. POST accepts one signed decision while the review is pending. JavaScript-capable scanners or anyone with the link may still submit a decision. The service has no separate approval login. Existing n8n links belong to n8n and must finish there before cutover.

## Dry run

**Dry run sends real review requests and two-hour reminders.** Subjects start with [DRY RUN]. It records clicks only in dry-run.sqlite. It performs Gmail reads, OAuth refresh, LiteLLM inference and Actual reads. It never changes existing mail labels, trashes threads, imports or clears transactions. Run alongside n8n only in this mode. Two review emails for one alert are possible during comparison. Only the original n8n links affect the current budget.

The prediction table stores the initial verdict, timestamp, classification and reason or match ID. Join prediction.item to item.id for the original candidate, Gmail ID, index and eventual decision. Mail ingestion failures remain on mail.error. The audit table stores local processing events. No email bodies or credentials are intentionally logged. Keep records private.

For an offline comparison, supply one normalized JSON line per n8n candidate for the same observation window. Include mid (Gmail message ID), index, verdict (import, review, matched or defer), account, date, merchant, amount_cents, category, imported_id, review_classification, import_cleared (default true), auto_clear_on (default null), and optionally decision. Compare the original routing decision before human action. Use a consistent SQLite backup including committed WAL data.

    python tools/compare.py /path/to/dry-run.sqlite /private/n8n.jsonl

The tool reports aggregate differences, one-sided records, ambiguous baselines and missing evidence. It makes no external calls. The n8n export must be normalized separately. A message already labeled or trashed by n8n can be missed. An earlier n8n import can appear to Python as a duplicate. Recheck those timestamps against the original execution before drawing conclusions. A dry run cannot validate external writes.

## Verification and scope

    uv sync --frozen
    uv run --frozen pytest -q --cov=budget
    uv run --frozen ruff check .
    uv run --frozen ruff format --check .
    uv run --frozen vulture budget tools --min-confidence 80
    docker build -t actual-budget-processor:0.1.0 .

The local test suite uses mock services and synthetic emails. Six historical candidates from five n8n executions matched on routing and compared fields using saved model outputs. No production fixtures are included. The sample contained four imports and two reviews. It did not exercise every path. Live model output, Gmail OAuth, real email clicks and external writes still require validation. Actual reference reads and rejection of invalid webhook requests were verified in staging.

The code preserves thread-level trash in live mode, including its impact on unrelated messages grouped into the same Gmail thread. Approval processing runs on the existing quarter-hour offset. Explicit per-transaction review flags override top-level policy defaults. Historical recommendation input follows the published approved/ignored status filter, which excludes processed decisions. The new database starts empty. Existing records and pending decisions have not been migrated.

Implementation differences include signed action-specific links, stricter date and index validation, retrying missing imports only, and per-item failure isolation. Multiple unresolved verification matches stop automatic completion. The AI prompt uses the exported system instructions and schema with an explicit untrusted-input instruction. Gmail MIME parsing and structured output enforcement may differ from n8n. Do not switch to live while the original writer is enabled.

## Transaction troubleshooting

Use the read-only lookup inside the running processor. It returns private JSON to the operator, including merchant, signed amount in cents, category, account, review reason and decision. Keep that output out of public issues. Combine filters to narrow results.

    kubectl -n automation exec deploy/actual-budget-processor -- python -m budget.trace --item 42
    kubectl -n automation exec deploy/actual-budget-processor -- python -m budget.trace --merchant "Sample Shop" --date 2026-01-01 --cents -2599

Use mail_ref to find all events for one Gmail message, trace_id for a single transaction, and run_id for one job. Events before extraction belong to the whole email. Shared import attempts list the affected item IDs. Pod logs omit amounts, merchant names, full message IDs, raw prompts, model responses, review links and credentials. The saved_transaction summary comes from the persistent record. Older transactions can return no_detailed_trace. Detailed message events are pruned after 30 days on subsequent trace writes. The existing transaction and audit records have separate lifetimes.

    kubectl -n automation logs deploy/actual-budget-processor --since=24h | jq -c 'select(.item == 42 or .event == "job_failed" or .outcome == "with_errors")'

A job finishing with errors may still have recovered. Look for model_failed followed by model_validated, the duplicate_check counts, routing reason, verification attempts and final state_changed. Request durations and model durations overlap. Token counts are available when the upstream model reports usage.
