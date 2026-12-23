import json
import time
from collections import defaultdict
from datetime import datetime
from itertools import groupby

import httpx

from . import policy, rules
from .batch import Batch
from .config import Limits
from .integrations.http import segment
from .integrations.litellm import CONTRACT
from .learning import Learner
from .log import context, elapsed, identity, log, ref, traced_rows
from .models import Decision, Outcome, State, Transaction
from .review import Reviews


def error_name(exc):
    return type(exc).__name__ + (
        "-" + str(exc.response.status_code)
        if isinstance(exc, httpx.HTTPStatusError)
        else ""
    )


def body(group):
    txs = [
        Transaction.model_validate(row["t"]).to_actual(row["mid"], row["thread"])
        for row in group
    ]
    return dict(
        transactions=txs,
        defaultCleared=all(x["cleared"] for x in txs),
        dryRun=False,
        reimportDeleted=False,
        payeeNameNormalization="original",
    )


def held_target(row, existing):
    t = row["t"]
    if not t.get("auto_clear_on") or t["amount_cents"] <= 0 or t.get("import_cleared"):
        return None
    hits = rules.exact_rows(t, existing)
    if len(hits) == 1 and rules.same_source(
        hits[0].get("notes") or "", row["mid"], t["index"]
    ):
        return hits[0]["id"]
    return None


class Service:
    def __init__(self, store, api, key):
        self.store = store
        store.limits = Limits.load(api.env)
        self.learner = Learner(store, api)
        self.reviews = Reviews(store, api, key)
        self.api = api
        self.live = api.live
        self.key = key
        if store.mode != ("live" if api.live else "dry-run"):
            raise ValueError("Processor mode mismatch")

    def fail(self, row, e):
        name = error_name(e)
        self.store.failure(row, name)
        log("item_failure", **identity(row), state=row["state"], error=name)

    def discover(self):
        ok = True
        for bank, query in zip(
            ("wells_fargo", "citi", "chase", "capital_one"),
            CONTRACT["queries"],
            strict=True,
        ):
            try:
                found = list(self.api.search(query))
                log("search_result", bank=bank, count=len(found))
                for mid in found:
                    log("discovered", mail_ref=ref(mid), bank=bank)
                    self.store.enqueue(mid)
            except Exception as e:
                ok = False
                log("discovery_failure", bank=bank, error=error_name(e))
        if self.live:
            for row in self.store.queued():
                try:
                    self.api.modify(row["mid"], ["queued"])
                except Exception as e:
                    log(
                        "queue_label_failure",
                        mail_ref=ref(row["mid"]),
                        error=error_name(e),
                    )

        return ok

    def discover_all(self):
        ok = self.discover()
        try:
            queued = self.api.search(CONTRACT["queued"] + " label:activebudget/queued")
            for mid in queued:
                log("queued_message_found", mail_ref=ref(mid))
                self.store.enqueue(mid)
        except Exception as exc:
            log("queue_search_failed", error=error_name(exc))
            return False
        return ok

    def ingest_mail(self, mid, batch):
        start = time.monotonic()
        stage = "fetch"
        log("ingest_started")
        try:
            if self.live:
                self.api.modify(mid, ["processing"])
            mail = self.api.read(mid)
            log(
                "message_fetched",
                thread_ref=ref(mail["threadId"]),
                duration_ms=elapsed(start),
            )
            stage = "references"
            refs = batch.references()
            log(
                "references_loaded",
                accounts=len(refs["accounts"]),
                categories=len(refs["categories"]),
                payees=len(refs["payees"]),
            )
            stage = "extract"
            parsed = direct = None
            try:
                parsed = self.learner.prepare(mail)
                if parsed:
                    direct = self.learner.direct(parsed, refs)
            except Exception as exc:
                log("pattern_fallback", error=error_name(exc))
            output, observation = direct or (self.api.extract(mail, refs), None)
            if parsed and not direct:
                try:
                    observation = self.learner.observe(parsed, output)
                except Exception as exc:
                    log("pattern_fallback", error=error_name(exc))
            stage = "policy"
            rows = rules.prepare(mail, output, refs)
            observation = policy.enrich(self.store, parsed, observation, rows, refs)
            for candidate in rows:
                if candidate["state"] != "skipped":
                    policy.category(candidate, refs, self.api, self.store.limits)
            stage = "save"
            self.store.save(mail, rows, observation)
            log("candidates_saved", count=len(rows), duration_ms=elapsed(start))
            for saved in self.store.items(mid):
                t = rows[saved["idx"] - 1]
                log(
                    "candidate",
                    **identity(saved),
                    transaction_date=t["date"],
                    merchant_ref=ref(t["merchant"]),
                    account_ref=ref(t["account"]),
                    category_ref=ref(t["category"]) if t.get("category") else None,
                    source=t.get("idempotency_source"),
                    classification=t.get("review_classification"),
                    state=t["state"],
                    import_cleared=t.get("import_cleared"),
                    auto_clear_on=t.get("auto_clear_on"),
                )
        except Exception as e:
            self.store.mail_error(mid, error_name(e))
            log(
                "ingest_failure",
                stage=stage,
                duration_ms=elapsed(start),
                retry=True,
                error=error_name(e),
            )
            if self.live:
                try:
                    self.api.modify(mid, ["queued"], ["processing"])
                except Exception as retry:
                    log("requeue_failure", error=error_name(retry))

    def notify(self, initial=False):
        for row in traced_rows(self.store.reviews(), "review"):
            if initial and row["reminder"]:
                continue
            try:
                self.reviews.send(row)
            except Exception as exc:
                self.fail(row, exc)

    def process(self, batch=None, *, effects=True):
        # One-shot jobs select only decisions. The next poll also picks up failed or missed work.
        decisions_only = batch is None
        batch = batch or Batch(self.api)
        rows = self.store.work(decisions_only)
        for row in rows:
            row["t"] = json.loads(row["payload"])
        batch.plan(rows)
        for _, items in groupby(rows, key=lambda row: row["mid"]):
            self.process_mail(items, batch)
        if effects:
            self.notify(initial=True)
            self.reviews.cleanup()

    def route(self, row, batch):
        t = row["t"]
        if row["state"] == State.REVIEW:
            self.store.predict(row, "review", t.get("review_reason"))
            return False
        if row["outcome"] == Outcome.SKIPPED or row["decision"] == Decision.DENY:
            if not self.live:
                self.store.predict(row, "defer", t.get("review_reason"))
            self.store.transition(
                row,
                State.VERIFIED if self.live else State.DONE,
                "skipped",
                Outcome.SKIPPED,
            )
            return False
        approved = row["decision"] == Decision.APPROVE
        if approved:
            self.api.read(row["mid"])
        refs = batch.references()
        if not rules.valid(t, refs, row["mid"]):
            self.store.reopen(
                row, "Invalid transaction fields. Edit or deny this transaction."
            )
            return False
        if t["category"] not in {c["id"] for c in refs["categories"]}:
            t["category"] = None
        start = time.monotonic()
        try:
            existing = batch.existing(t)
        except (httpx.HTTPError, ValueError) as exc:
            log("lookup_failed", error=error_name(exc), duration_ms=elapsed(start))
            if approved:
                raise
            verdict, detail = "review", "Existing transaction lookup failed"
        else:
            log(
                "lookup_finished",
                rows=len(existing),
                since=rules.shift(t["date"], -3),
                until=rules.shift(t["date"], 3),
                duration_ms=elapsed(start),
            )
            verdict, detail = rules.match(t, row["mid"], existing, refs, approved)
        reason = {
            "review": detail,
            "matched": "existing_match",
            "import": "no_blocking_match",
        }[verdict]
        log("routing", verdict=verdict, reason=reason)
        if not self.live:
            self.store.predict(row, verdict, detail)
        if verdict == "review":
            if approved:
                self.store.reopen(row, detail)
                return False
            self.store.run("delete from exemption where scope=?", (t.get("scope"),))
            self.store.transition(row, State.REVIEW, detail)
        elif verdict == "matched":
            self.store.transition(
                row,
                State.VERIFIED if self.live else State.DONE,
                "Matched existing transaction " + detail,
                Outcome.DUPLICATE,
                deposit_target=held_target(row, existing),
            )
        elif not self.live:
            batch.remember(row)
            self.store.transition(row, State.DONE, verdict, Outcome.SIMULATED)
        else:
            return True
        return False

    def process_mail(self, rows, batch):
        groups = defaultdict(list)
        for row in traced_rows(rows, "routing"):
            try:
                if self.route(row, batch):
                    groups[row["t"]["account"]].append(row)
            except Exception as exc:
                self.fail(row, exc)
        for account, group in groups.items():
            try:
                with context(
                    mail_ref=ref(group[0]["mid"]),
                    stage="import",
                    items=[r["id"] for r in group],
                ):
                    self.import_group(account, group)
            except Exception as exc:
                for row in group:
                    self.fail(row, exc)
            finally:
                batch.invalidate(account)

    def import_group(self, account, group):
        path = "/accounts/" + segment(account) + "/transactions/import"
        for attempt in range(1, 4):
            if not group:
                return
            for r in group:
                with context(**identity(r), import_attempt=attempt):
                    self.store.event(r["id"], "import requested", str(attempt))
            try:
                result = self.api.actual(path, "POST", json=body(group)) or {}
            except (httpx.HTTPError, ValueError) as exc:
                log("import_response_failed", attempt=attempt, error=error_name(exc))
                result = {}
            dates = [r["t"]["date"] for r in group]
            saved = self.api.lookup(
                account, rules.shift(min(dates), -3), rules.shift(max(dates), 3)
            )
            missing = []
            for row in group:
                t = row["t"]
                window = [
                    x
                    for x in saved
                    if not x.get("date")
                    or rules.shift(t["date"], -3)
                    <= x["date"]
                    <= rules.shift(t["date"], 3)
                ]
                hits = rules.exact_rows(t, window)
                verdict, _ = rules.match(t, row["mid"], window, {"payees": []}, False)
                log(
                    "verification",
                    **identity(row),
                    matches=len(hits),
                    attempt=attempt,
                    retry=verdict == "import" and attempt < 3,
                )
                if verdict == "import" and not hits:
                    missing.append(row)
                elif (
                    verdict == "matched"
                    and len(hits) == 1
                    and hits[0].get("account") == account
                ):
                    tid = hits[0]["id"]
                    kind = (
                        "created"
                        if tid in (result.get("added") or [])
                        else "updated"
                        if tid in (result.get("updated") or [])
                        else "found"
                    )
                    self.store.transition(
                        row,
                        State.VERIFIED,
                        f"Verified {kind} transaction {tid}",
                        Outcome.DUPLICATE if kind == "found" else Outcome(kind),
                        deposit_target=held_target(row, window),
                    )
                else:
                    self.store.reopen(row, "Conflicting imported transaction")
            group[:] = missing
        for row in group:
            if row["decision"]:
                self.fail(row, ValueError("Approved import unverified"))
            else:
                self.store.transition(
                    row, State.REVIEW, "Import unverified after three attempts"
                )

    def clear(self):
        today = datetime.now(rules.ZONE).date().isoformat()
        failures = 0
        for row in self.store.run(
            """select h.*,i.mid,i.payload from held_deposit h join item i on i.id=h.item
            where h.due<=? and i.state in ('verified','completed')""",
            (today,),
        ):
            try:
                t = json.loads(row["payload"])

                def read_target(t=t, row=row):
                    rows = rules.exact_rows(
                        t, self.api.lookup(t["account"], t["date"], t["date"])
                    )
                    if len(rows) != 1:
                        return None
                    x = rows[0]
                    if (
                        x.get("id") != row["target"]
                        or x.get("account") != t["account"]
                        or x.get("amount") != t["amount_cents"]
                        or x.get("date") != t["date"]
                        or not rules.same_source(
                            x.get("notes") or "", row["mid"], t["index"]
                        )
                    ):
                        return None
                    return x

                x = read_target()
                if not x:
                    log("clear_blocked", item=row["item"])
                    continue
                if x.get("cleared") is not True:
                    if (
                        not rules.due(x, today)
                        or "Auto clear on: " + row["due"] not in x["notes"]
                    ):
                        log("clear_blocked", item=row["item"])
                        continue
                    if not self.live:
                        log("would_clear", item=row["item"])
                        continue
                    self.api.actual(
                        "/transactions/" + segment(x["id"]),
                        "PATCH",
                        json={"transaction": {"cleared": True}},
                    )
                    if (read_target() or {}).get("cleared") is not True:
                        raise ValueError("Unverified clear")
                self.store.run("delete from held_deposit where item=?", (row["item"],))
                log("clear_verified", item=row["item"])
            except Exception as exc:
                failures += 1
                log("clear_failure", item=row["item"], error=error_name(exc))
        if failures:
            raise RuntimeError("Deposit verification incomplete")
