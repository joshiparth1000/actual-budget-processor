# Actual Budget processor

Port of the active **ActualBudget Import Transaction** n8n workflow. [PARITY.md](PARITY.md) maps all 108 nodes and outputs. The checked-in manifest defaults to scheduling disabled. The running deployment can override this.

## Runtime

Use one Python process, one replica and a persistent writable /data volume. The included Deployment uses Recreate, a ClusterIP Service, a PVC and the existing automation namespace. The deployment manifest pins a tested GHCR build and keeps scheduling disabled until Gmail is configured. GitHub Actions tests pull requests and publishes application changes on main as latest and sha-<commit>. Rollouts are explicit. Verify anonymous access before applying deployment.yaml. The image contains the Python source, prompt and bank filters. Keep personal configuration, OAuth tokens and financial records outside the build context. The companion review-ingress.yaml routes the two exact paths on a dedicated review host. Keep it separate from Actual Budget, whose root service worker can intercept navigation to webhook URLs. The old host retains the two server routes for previously issued links. No dashboard or transaction-completion messages are included.

| Setting | Meaning |
|---|---|
| SCHEDULER_ENABLED | Explicitly false in deployment.yaml while staging. Enabling starts the three scheduled jobs and requires full credentials. |
| MODE | Defaults to dry-run. Only live changes bank alerts or writes to Actual. Dry-run cleanup is limited to its own review notices. Each mode opens a separate SQLite file. |
| CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN | Gmail OAuth offline credentials for the source mailbox. Both modes require gmail.modify for message-level Trash. Gmail must have the four existing activebudget labels. |
| ACTUAL_URL, BUDGET_ID | API root including /v1 (default http://actualbudget-api:5007/v1) and budget sync ID |
| ACTUAL_HEADER, ACTUAL_KEY | Header name (default X-API-KEY) and complete value, including any prefix required by the server. Check against the deployed adapter. |
| LITELLM_URL, LITELLM_KEY, MODEL | OpenAI-compatible base ending in /v1, bearer key and model (default nemotron-super) |
| PUBLIC_URL, REVIEW_TO | Dedicated HTTPS origin and review mailbox. Use a different origin from the active n8n routes. |
| SIGNING_KEY | Stable random secret of at least 32 characters. Keep separate from database backups. Rotation invalidates outstanding links. |
| DATA_DIR | SQLite directory, default /data. Protect the database and WAL as financial data. |

Route only GET /webhook/activebudget-review-confirm and POST /webhook/activebudget-review-decision through TLS. Suppress query strings and request bodies in proxy logs. GET serves the auto-submitting form. POST accepts one signed decision while the review is pending. JavaScript-capable scanners or anyone with the link may still submit a decision. The service has no separate approval login. Existing n8n links belong to n8n and must finish there before cutover.

## Dry run

**Dry run sends real review requests and two-hour reminders.** Subjects start with [DRY RUN]. It records clicks only in dry-run.sqlite. It performs Gmail reads, OAuth refresh, LiteLLM inference and Actual reads. After approval or denial it moves its own verified review requests and reminders from Inbox to Trash by message ID. It checks the stored notice ID, Sent label, dry-run subject and both signed actions. Already archived messages stay archived. Failed cleanup retries on subsequent polls. It never changes source alerts, trashes threads, imports or clears transactions. Run alongside n8n only in this mode. Two review emails for one alert are possible during comparison. Only the original n8n links affect the current budget.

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

Discovery and ingestion run together every five minutes. Live clicks enqueue decision processing on the same worker immediately after the decision commits. The next poll picks up unfinished work. Reminder checks run every quarter hour after a two-hour wait. Nightly clearing runs at 23:55 Phoenix time.

Each batch shares reference data and merges overlapping account lookups, retaining the original three-day window on either side of each transaction. Writes invalidate cached results. The database tracks mode, decision, processing state, import outcome and cleanup separately. On first startup the service migrates its own SQLite records in place. Existing n8n decisions remain in n8n.

Live cleanup trashes each resolved item's review messages and reminders by Gmail message ID. The source alert stays until all siblings resolve and notice cleanup succeeds. Failed cleanup retries without replaying verified imports. Dry-run decisions trigger only review message cleanup.

Implementation differences include signed action-specific links, stricter date and index validation, retrying missing imports only, and per-item failure isolation. Multiple unresolved verification matches stop automatic completion. The AI prompt uses the exported system instructions and schema with an explicit untrusted-input instruction. Gmail MIME parsing and structured output enforcement may differ from n8n. Do not switch to live while the original writer is enabled.

## Transaction troubleshooting

Use the read-only lookup inside the running processor. It returns private JSON to the operator, including merchant, signed amount in cents, category, account, review reason and decision. Keep that output out of public issues. Combine filters to narrow results.

    kubectl -n automation exec deploy/actual-budget-processor -- python -m budget.trace --item 42
    kubectl -n automation exec deploy/actual-budget-processor -- python -m budget.trace --merchant "Sample Shop" --date 2026-01-01 --cents -2599

Use mail_ref to find all events for one Gmail message, trace_id for a single transaction, and run_id for one job. Events before extraction belong to the whole email. Shared import attempts list the affected item IDs. Pod logs omit amounts, merchant names, full message IDs, raw prompts, model responses, review links and credentials. The saved_transaction summary comes from the persistent record. Older transactions can return no_detailed_trace. Detailed message events are pruned after 30 days on subsequent trace writes. The existing transaction and audit records have separate lifetimes.

    kubectl -n automation logs deploy/actual-budget-processor --since=24h | jq -c 'select(.item == 42 or .event == "job_failed" or .outcome == "with_errors")'

A job finishing with errors may still have recovered. Look for model_failed followed by model_validated, the duplicate_check counts, routing reason, verification attempts and final state_changed. Request durations and model durations overlap. Token counts are available when the upstream model reports usage.

## Pattern learning in dry run

The dry-run poll fingerprints bank, subject family, ordered field labels and HTML layout. Ten parsers cover Chase purchases and pending credits, Citi transactions, Capital One purchases and posted credits, and Wells Fargo summaries, payroll, sent and received Zelle payments and mobile deposits. The existing searches still decide which alerts enter the workflow. An hourly read-only scan of the last two days, including Trash, inventories additional transaction-related subjects from the same senders in layout_sample. These samples never trigger model extraction, reviews or transaction processing.

The SQLite pattern registry tracks observations by distinct Gmail ID. The normal configured model independently extracts and classifies alerts. For unfamiliar single-transaction layouts, the model may select from fixed field labels and directions. These choices cannot contain executable expressions. Unsupported layouts fall back to the normal model. An altered structure gets a separate fingerprint. No raw email body is stored by the learner.

Promotion requires ten distinct messages matching both parsed fields and corresponding Actual imports identified by Gmail ID and transaction index. This assumes n8n remains the only writer. It does not inspect n8n execution logs. The checks cover count, signed cents, account, merchant, date and import identity. Missing or unimported evidence cannot promote a layout. Pending comparisons retry every 15 minutes for 30 days. One mismatch suspends use and two disable the fingerprint. Review clicks do not train financial or review policy.

Only active Chase and Citi purchases with repeated, consistent merchant and category history, an unambiguous verified account, unchanged wording and no hold indicators can skip model extraction. Every fifth observation still uses the model. Other templates retain the model for policy checks. The learner never runs in live mode.

JSON events include pattern_discovered, pattern_comparison, pattern_validation, pattern_writer_comparison, pattern_direct and pattern_outside_queue. Inspect aggregate progress without displaying mail contents using the following query in the dry-run database.

    SELECT bank,kind,fingerprint,status,observations,verified,failures FROM pattern ORDER BY last_seen DESC;

## Extraction recovery

Dry-run parsing runs before extraction and logs pattern_parsed with the candidate count. Only validated purchases meeting the existing direct-processing criteria may skip model checks. The primary MODEL defaults to nemotron-super with a 90-second HTTP timeout. On failure or invalid output the processor tries FALLBACK_MODEL once (gemini-flash-lite, 60 seconds) through the same LiteLLM key. Both routes must be allowed on that key. An empty fallback or the same alias disables the second attempt. These are HTTP operation timeouts, not a deadline for the entire poll. If both models fail the message stays queued. Pattern updates commit before the trace handler writes to SQLite.

## Process lifecycle

The single server process handles SIGTERM and SIGINT directly. It waits for scheduler shutdown, closes the trace handler and HTTP client, then exits without replaying the signal. A graceful exit emits shutdown_started and shutdown_complete. Failures use startup_failed, runtime_failed or shutdown_failed with the exception type, source file, function, line and errno when available. The JSON formatter omits raw exception messages and local variables.
