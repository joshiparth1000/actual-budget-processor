# ActualBudget Import Transaction → Python
Published version 4c23e7f8-e001-4202-a5ce-e5bd2c9a5fcc. This is a migration design, not proof of equivalence. Scope is the one active workflow. Disabled reconciliation, upload and chat workflows are outside it.

## Behavior contract before implementation
* Phoenix time. Discover every quarter hour, process at minutes 05/20/35/50, process decisions at 10/25/40/55, inspect pending reminders every quarter hour after two hours, clear deposits at 23:55. Preserve all four Gmail searches and the queued search. Label queued → processing → review or processed. Requeue failed parsing.
* Preserve the extraction prompt and schema, model, timeout, retry, reference data, message headers and HTML fallback. Treat mail as untrusted. Validate each index, account, visible category, date, cents and identity independently. Use email identity from Gmail. Split mixed results. Defer scheduled card transfers. Apply Phoenix availability dating and future check holds. The model handles round debit holds, with explicit per-item review flags taking precedence over envelope defaults.
* Look up ±3 days. Match amount/account plus imported ID, Gmail note/index, bank reference or same-day cross-source strong payee match (75%). Multiple matches and ambiguous manual entries go to review. Approved payloads bypass only manual ambiguity. Group by account. Preserve import flags, source notes and optional clearing date. Read back ID/account/date/amount and retry missing rows only up to three attempts. Retain evidence. Block unresolved approved imports.
* One durable pending record per item. Compare 365 days through next day, merchant overlap 60%, sign and max($50,50%) tolerance, prior approvals/denials and original confidence thresholds. Preserve evidence, reasons, links, reminder counts, Gmail IDs and timestamps. Retain the published history filter on approved and ignored statuses. Approval revalidates stored payload without AI. Denial skips import.
* GET renders an auto-submitting form. POST consumes a decision-bound token once, pending only. Map deny, denied, discard, discarded and ignored to ignored. Invalid submissions cannot reset state. Retain 404 tolerance only for cleanup. A missing approved source stays unresolved. Preserve source thread TRASH and most recently recorded review thread TRASH. Mixed automatic imports leave pending mail alone.
* Nightly scan open accounts for 45 days through today. Only patch due annotated deposits, excluding cleared, reconciled, deleted, erroneous and split entries.

## Intentional Python differences

Python combines discovery and ingestion every five minutes and queues live decisions immediately on the single worker. Python checks reminders every quarter hour, targeting 6 and 24 hours after the initial transaction review and every 48 hours thereafter, with Phoenix quiet hours from 22:00 to 07:00. Clearing remains unchanged. Python cleans individual review messages, including reminders, and waits for all transactions before trashing a source message. Verified imports survive cleanup retries. The behavior contract above describes the original n8n baseline.

## Node inventory
Numbers are zero-based export positions. Branches are in output order, with true before false. AI links are marked separately.

| # | Published node | Python responsibility | Outputs |
|---|---|---|---|
| 0 | AI Agent | integrations.litellm.extract | 79 / 82 |
| 1 | LiteLLM Import Model | integrations.litellm.extract | ai_languageModel 0 |
| 2 | Schedule Trigger | processor.ingest_mail | 10 |
| 3 | Wells Fargo | processor.discover | 9 |
| 4 | Citi | processor.discover | 9 |
| 5 | Loop Over Items | processor.ingest_mail | end / 14 |
| 6 | Chase | processor.discover | 9 |
| 7 | Structured Output Parser | integrations.litellm.extract | ai_outputParser 0 |
| 8 | Schedule Trigger1 | processor.discover | 3,4,6,51 |
| 9 | Add label to message | processor.discover | end |
| 10 | Queued | processor.ingest_mail | 5 |
| 11 | Trash processed message | review.cleanup | 5 |
| 12 | Remove queued label | review.cleanup | 11 |
| 13 | Add processed label | review.cleanup | 16 |
| 14 | Add processing label | processor.ingest_mail | 15 |
| 15 | Get queued message body | processor.ingest_mail | 52 |
| 16 | Remove processing label | review.cleanup | 12 |
| 17 | Prepare Review Row | processor.notify | 95 |
| 18 | Review Remove processing label | processor.notify | 19 |
| 19 | Review Remove queued label | processor.notify | 20 |
| 20 | Add review label | processor.notify | 21 |
| 21 | Insert pending review row | processor.notify | 22 |
| 22 | Send review email | processor.notify | 39 |
| 23 | Review Confirm Webhook | web.review | 92 |
| 24 | Review Decision Webhook | web.review | 44 |
| 25 | Record review decision | web.review | 26 |
| 26 | Review decision response | web.review | end |
| 27 | Review Processor Schedule | processor.process | 28 |
| 28 | Get decided review rows | processor.process | 29 |
| 29 | Approved decision? | processor.process | 30 / 35 |
| 30 | Get approved Gmail message body | processor.process | 99 |
| 31 | Approved remove review label | review.cleanup | 100 |
| 32 | Approved add processed label | review.cleanup | 101 |
| 33 | Approved trash message | review.cleanup | 102 |
| 34 | Mark approved row processed | review.cleanup | end |
| 35 | Ignored remove review label | review.cleanup | 103 |
| 36 | Ignored add processed label | review.cleanup | 104 |
| 37 | Ignored trash message | review.cleanup | 105 |
| 38 | Mark ignored row processed | review.cleanup | end |
| 39 | Store review email ids | processor.notify | 5 |
| 40 | Approved review email stored? | review.cleanup | 41 / 34 |
| 41 | Trash approved review message | review.cleanup | 106 |
| 42 | Ignored review email stored? | review.cleanup | 43 / 38 |
| 43 | Trash ignored review message | review.cleanup | 107 |
| 44 | Normalize review decision | web.review | 25 |
| 45 | Review Reminder Schedule | processor.notify | 46 |
| 46 | Get pending review reminders | processor.notify | 47 |
| 47 | Prepare due review reminder | processor.notify | 48 |
| 48 | Review reminder due? | processor.notify | 49 |
| 49 | Send review reminder email | processor.notify | 50 |
| 50 | Store review reminder email ids | processor.notify | end |
| 51 | Capital One | processor.discover | 9 |
| 52 | Mark Normal Import Source | processor.ingest_mail | 54 |
| 53 | Mark Approved Import Source | processor.process | 54 |
| 54 | Actual Budget Config | integrations.actual.references | 55 |
| 55 | Get Actual Budget Accounts | integrations.actual.references | 56 |
| 56 | Get Actual Budget Payees | integrations.actual.references | 57 |
| 57 | Get Actual Budget Categories | integrations.actual.references | 58 |
| 58 | Prepare Actual Budget Context | integrations.actual.references | 59 |
| 59 | Approved Import Source? | processor.process | 61 / 0 |
| 60 | Prepare Normal REST Import | rules.prepare | 94 |
| 61 | Prepare Approved REST Import | processor.process | 62 |
| 62 | Approved Payload Valid? | processor.process | 64 / 78 |
| 63 | Pre-import Review Required? | processor.process | 17 / 64 |
| 64 | Prepare Existing Transaction Lookups | rules.match | 65 |
| 65 | Lookup Existing Transactions | rules.match | 66 |
| 66 | Evaluate Duplicate Collisions | rules.match | 80 |
| 67 | Ready For REST Import? | processor.process | 68 / 17 |
| 68 | Prepare Account Import Groups | processor.import_group | 69 |
| 69 | Import Actual Budget Transactions | processor.import_group | 70 |
| 70 | Prepare Import Verification | processor.import_group | 71 |
| 71 | Lookup Imported Transactions | processor.import_group | 72 |
| 72 | Validate REST Import | processor.import_group | 73 |
| 73 | REST Import Verified? | processor.import_group | 76 / 74 |
| 74 | Retry REST Import? | processor.import_group | 75 / 77 |
| 75 | Prepare REST Import Retry | processor.import_group | 68 |
| 76 | Approved Import Complete? | processor.process | 31 / 91 |
| 77 | Approved REST Failure? | processor.process | 78 / 17 |
| 78 | Stop Approved Import Failure | processor.process | end |
| 79 | Apply Available Deposit Policy | rules.prepare | 60 |
| 80 | All Transactions Already Matched? | processor.process | 81 / 67 |
| 81 | Finalize Matched Duplicates | processor.process | 76 |
| 82 | AI Failure Requeue Message | processor.ingest_mail | 83 |
| 83 | AI Failure Remove Processing Label | processor.ingest_mail | 5 |
| 84 | Auto Clear Deposits Schedule | processor.clear | 85 |
| 85 | Auto Clear Config | processor.clear | 86 |
| 86 | Auto Clear Get Accounts | processor.clear | 87 |
| 87 | Prepare Auto Clear Account Lookups | processor.clear | 88 |
| 88 | Lookup Auto Clear Candidates | processor.clear | 89 |
| 89 | Prepare Due Auto Clear Patches | processor.clear | 90 |
| 90 | Patch Auto Clear Transaction | processor.clear | end |
| 91 | Pending Reviews Remain? | review.cleanup | 5 / 13 |
| 92 | Build Review Confirmation Page | web.review | 93 |
| 93 | Review confirmation response | web.review | end |
| 94 | Skip Future Credit Payments? | processor.process | 13 / 63 |
| 95 | Get historical review decisions | rules.recommend | 96 |
| 96 | Prepare Review History Lookups | rules.recommend | 97 |
| 97 | Lookup Review History Transactions | rules.recommend | 98 |
| 98 | Build Assisted Review Context | rules.recommend | 18 |
| 99 | Check Get approved Gmail message body | processor.process | 53 |
| 100 | Check Approved remove review label | review.cleanup | 32 |
| 101 | Check Approved add processed label | review.cleanup | 33 |
| 102 | Check Approved trash message | review.cleanup | 40 |
| 103 | Check Ignored remove review label | review.cleanup | 36 |
| 104 | Check Ignored add processed label | review.cleanup | 37 |
| 105 | Check Ignored trash message | review.cleanup | 42 |
| 106 | Check Trash approved review message | review.cleanup | 34 |
| 107 | Check Trash ignored review message | review.cleanup | 38 |

## Processor safeguards to account for during comparison

Python rebuilds identifiers, rejects zero amounts and closed or off-budget accounts, and checks a three-day margin around import dates for conflicts. Automatic clearing requires a tracked deposit. A verified posting from the same Gmail source can resolve a pending review as a duplicate without recording approval. Compare original predictions separately from subsequent decisions and outcomes. Use the same observation window for both systems. A missing external observation provides no evidence of agreement.

Versioned re-evaluation changes template scores only. Compare the original predictions with n8n separately from the latest parser agreement. An earlier match followed by a ledger adjustment preserves the earlier extraction score. When older evidence is unavailable the report uses the earliest retained validation. A normalized description does not resolve a conflicting import ID.
