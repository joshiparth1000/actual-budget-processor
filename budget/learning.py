"""Validate individual parser fields against independent observations."""

import json
import re
import time
from collections import defaultdict
from typing import NamedTuple

from .log import context, log, ref
from .patterns import BANKS, DAY, LABEL, PROPOSAL, USD, digest, identify, learned, parse
from .rules import norm, shift, verified_source

FIELDS = ("count", "account", "date", "amount_cents", "merchant", "bank_reference")
THRESHOLD = {
    "credit": 8,
    "refund": 8,
    "payroll": 5,
    "sent": 5,
    "received": 5,
    "mobile": 5,
}


def field_scores(kind, observations):
    """Only model-checked, externally confirmed examples can promote a field."""
    scores = {f: {"confirmed": 0, "failures": 0, "rows": 0} for f in FIELDS}
    for obs in observations:
        diff = json.loads(obs["differences"]) + json.loads(obs["external"] or "[]")
        failures = {k.split(".")[-1] for k in diff}
        if failures & {"layout", "count", "index"}:
            failures.update(FIELDS)
        if any(k.startswith("account") for k in failures):
            failures.add("account")
        if "imported_id" in failures:
            failures.add("bank_reference")
        for field, score in scores.items():
            if field in failures:
                score["confirmed"] = score["rows"] = 0
                score["failures"] += 1
            elif obs["external"] is not None and obs["method"] == "model":
                score["confirmed"] += 1
                score["rows"] += obs["n"]
    for score in scores.values():
        score["active"] = score["confirmed"] >= THRESHOLD.get(kind, 10) and (
            kind != "summary" or score["rows"] >= 25
        )
        if score["active"]:
            score["failures"] = 0
    return scores


def policy_key(mail, body):
    # Only dates, times and dollar values may vary in a previously validated purchase.
    text = mail["subject"] + " " + body
    for pattern in (USD, DAY, r"\b\d{1,2}:\d\d [AP]M\b"):
        text = re.sub(pattern, "#", text)
    return digest(text)


def compare(rows, transactions):
    if len(rows) != len(transactions):
        return ["count"]
    differences = []
    for index, (source, model) in enumerate(zip(rows, transactions, strict=True), 1):
        for field in ("amount_cents", "date", "merchant", "bank_reference"):
            a, b = source[field], model.get(field)
            if field in ("merchant", "bank_reference"):
                a, b = norm(a), norm(b)
            if a != b:
                differences.append(f"{index}.{field}")
        if model.get("index") != index:
            differences.append(f"{index}.index")
        if not model.get("account"):
            differences.append(f"{index}.account")
    return differences


def evidence(items, receipts):
    """Require the writer's exact Gmail identity and one saved row per index."""
    if not receipts:
        return None
    if len(items) != len(receipts):
        return ["count"]
    differences = []
    for index, tx in enumerate(items, 1):
        hits = [r for i, r in receipts if i == index]
        if len(hits) != 1:
            return ["index"]
        r = hits[0]
        if not r.get("imported_id") or not r.get("imported_payee"):
            return None
        for field, key in (
            ("account", "account"),
            ("amount_cents", "amount"),
            ("date", "date"),
            ("imported_id", "imported_id"),
        ):
            if not tx.get(field) or tx[field] != r.get(key):
                differences.append(f"{index}.{field}")
        if norm(r.get("imported_payee")) not in {
            norm(tx.get("imported_payee")),
            norm(tx.get("merchant")),
        }:
            differences.append(f"{index}.merchant")
    return differences


class Observation(NamedTuple):
    key: str
    bank: str
    kind: str
    rule: str | None
    binding: str | None
    differences: str
    policy: str = ""
    method: str = "model"
    raw: str | None = None


class Parsed(NamedTuple):
    mail: dict
    bank: str
    kind: str
    key: str
    body: str
    old: dict | None
    rows: list


class Learner:
    def __init__(self, store, api):
        self.store = store
        self.api = api

    def prepare(self, mail):
        found = identify(mail)
        if not found:
            return
        bank, kind, key, body = found
        old = self.store.pattern(key)
        if not old:
            log("pattern_discovered", bank=bank, kind=kind, pattern=key)
        try:
            rows = (
                learned(body, json.loads(old["rule"]))
                if old and old["rule"]
                else parse(bank, kind, body, mail["date"])
            )
        except ValueError:
            rows = []
        log(
            "pattern_parsed",
            bank=bank,
            kind=kind,
            pattern=key,
            transactions=len(rows),
            status=old["status"] if old else "new",
        )
        return Parsed(mail, bank, kind, key, body, old, rows)

    def direct(self, parsed, refs):
        mail, bank, kind, key, body, old, rows = parsed
        if (
            not old
            or old["status"] != "active"
            or (old["observations"] + 1) % (20 if old["verified"] >= 50 else 5) == 0
        ):
            return
        if kind not in (
            "purchase",
            "credit",
            "payroll",
            "mobile",
            "received",
            "sent",
            "unknown",
        ):
            return
        if len(rows) != 1:
            return
        source = rows[0]
        if (
            not source["amount_cents"]
            or (kind == "purchase" and source["amount_cents"] % 100 == 0)
            or source["bank_reference"]
            or not source["suffix"]
        ):
            return
        if re.search(
            r"\b(hold|pending|temporary|verification|estimated|adjusted|authorization|preauthorization|gas|fuel|pump|hotel|rental|tip|kiosk|reference|confirmation|refund|reversed|scheduled|provisional|adjustment|trace|transaction id)\b",
            body + " " + mail["subject"],
            re.I,
        ):
            return
        binding = digest(bank + "/" + source["suffix"])
        accounts = self.store.bindings(binding)
        if len(accounts) != 1:
            return
        account = next(iter(accounts))
        if not any(
            a["id"] == account and not a.get("closed") for a in refs["accounts"]
        ):
            return
        history = self.store.verified_examples(key, binding, policy_key(mail, body))
        if len(history) < 2:
            return
        # A merchant label can drift independently of the signed financial fields.
        merchant = source["merchant"]
        if self.store.run(
            "select 1 from reliability where fingerprint=? and field='merchant' and active=0",
            (key,),
        ):
            choices = {norm(x["merchant"]): x["merchant"] for x in history}
            resolved = self.api.resolve_merchant(merchant, list(choices.values()))
            if not isinstance(resolved, str) or norm(resolved) not in choices:
                return
            merchant = choices[norm(resolved)]
        category = history[0]["category"]
        if category and not any(
            c["id"] == category and not c.get("hidden") for c in refs["categories"]
        ):
            return
        if any(
            x["merchant"] != merchant
            or x["category"] != category
            or x["account"] != account
            or x["requires_review"]
            or x["review_classification"] != "none"
            or x["amount_cents"] * source["amount_cents"] <= 0
            or x.get("bank_reference")
            or x.get("idempotency_source") != "gmail_fallback"
            for x in history
        ):
            return
        tx = dict(
            index=1,
            account=account,
            merchant=merchant,
            category=category,
            amount_cents=source["amount_cents"],
            date=source["date"],
            bank_reference=None,
            imported_id=f"gmail:{mail['id']}:txn:1",
            idempotency_source="gmail_fallback",
            cleared=False,
            transaction_id=None,
            transaction_created=False,
            duplicate_found=False,
            requires_review=False,
            review_reason=None,
            review_classification="none",
            message="Verified bank template",
        )
        log("pattern_direct", pattern=key, bank=bank)
        return {"transactions": [tx], "requires_review": False}, Observation(
            key,
            bank,
            kind,
            old["rule"],
            binding,
            "[]",
            policy_key(mail, body),
            "direct",
        )

    def observe(self, parsed, output):
        mail, bank, kind, key, body, old, rows = parsed
        rule = json.loads(old["rule"]) if old and old["rule"] else None
        if not rows:
            if (not old or (not old["rule"] and old["observations"] % 3 == 0)) and len(
                output["transactions"]
            ) == 1:
                labels = LABEL.findall(body)[:80]
                if all(
                    any(label.lower() == v.lower() for v in options for label in labels)
                    for k, options in PROPOSAL.items()
                    if k != "direction"
                ):
                    try:
                        suggestion = self.api.propose(labels, PROPOSAL)
                        rows = learned(body, suggestion)
                        rule = suggestion
                    except Exception as exc:
                        log(
                            "pattern_proposal_rejected",
                            pattern=key,
                            reason=type(exc).__name__,
                        )
        txs = output["transactions"]
        diff = compare(rows, txs) if rows else ["layout"]
        suffix = rows[0]["suffix"] if rows else None
        binding = digest(bank + "/" + suffix) if suffix else None
        if not binding:
            diff.append("account_unresolved")
        if len({x.get("account") for x in txs}) != 1:
            diff.append("account_mixed")
        accounts = self.store.bindings(binding) if binding else set()
        if accounts and accounts != {txs[0].get("account")}:
            diff.append("account_conflict")
        log(
            "pattern_comparison",
            pattern=key,
            kind=kind,
            bank=bank,
            method="model",
            differences=diff,
            transactions=len(rows),
        )
        return Observation(
            key,
            bank,
            kind,
            json.dumps(rule) if rule else None,
            binding,
            json.dumps(diff),
            policy_key(mail, body),
            "model",
        )

    def reconcile(self):
        from .validation import replay

        replay(self)
        pending = self.store.unverified(time.time())
        if not pending:
            return
        by_account = defaultdict(list)
        for row in pending:
            tx = json.loads(row["payload"])
            if tx.get("account") and tx.get("date"):
                by_account[tx["account"]].append(tx["date"])
        receipts = defaultdict(list)
        for account, dates in by_account.items():
            try:
                history = self.api.lookup(
                    account, shift(min(dates), -3), shift(max(dates), 3)
                )
            except Exception as exc:
                log(
                    "account_reconciliation_failed",
                    account_ref=ref(account),
                    error=type(exc).__name__,
                )
                continue
            for r in history:
                if r.get("tombstone") or r.get("error"):
                    continue
                match = re.search(
                    r"Gmail message ID: ([^; ]+); Gmail thread ID: [^; ]+; transaction index: (\d+)\b",
                    r.get("notes") or "",
                )
                if match:
                    receipts[match[1]].append((int(match[2]), r))
        groups = defaultdict(list)
        for row in pending:
            groups[row["mid"]].append(json.loads(row["payload"]))
        for mid, items in groups.items():
            with context(mail_ref=ref(mid)):
                observed = receipts[mid]
                # Children can inherit the parent notes. Count only a linked parent
                # with its own complete source identity, never arbitrary equal amounts.
                parents = {
                    (i, x["id"])
                    for i, x in observed
                    if x.get("id") and x.get("is_parent")
                }
                observed = [
                    (i, x)
                    for i, x in observed
                    if (i, x.get("parent_id")) not in parents
                ]
                diff = evidence(items, observed)
                adjustments = []
                if diff and all(x.endswith(".date") for x in diff):
                    for idx, posting in observed:
                        tx = items[idx - 1]
                        if tx["date"] != posting.get("date") and verified_source(
                            tx, mid, posting
                        ):
                            adjustments.append(
                                dict(
                                    index=idx, source=tx["date"], posted=posting["date"]
                                )
                            )
                    if len(adjustments) == len(diff):
                        diff = []
                    else:
                        adjustments = []
                self.store.verify_pattern(mid, diff, adjustments, observed)

    def scout(self):
        """Inventory missed templates only. No enqueue, AI extraction or notifications."""
        now = time.time()
        if not self.store.scout_due(now):
            return
        for sender in BANKS:
            query = f'from:{sender} newer_than:2d in:anywhere -in:spam {{subject:transaction subject:purchase subject:credit subject:deposit subject:charged subject:payment subject:paid subject:Zelle subject:refund subject:"account update"}}'
            for mid in self.api.search(query):
                if self.store.seen_layout(mid):
                    continue
                with context(mail_ref=ref(mid)):
                    try:
                        mail = self.api.read(mid)
                        result = identify(mail)
                        if not result:
                            continue
                        bank, kind, key, body = result
                        try:
                            count = len(parse(bank, kind, body, mail["date"]))
                        except ValueError:
                            count = 0
                        self.store.record_layout(mid, bank, kind, key, count, now)
                        log(
                            "pattern_outside_queue",
                            bank=bank,
                            kind=kind,
                            pattern=key,
                            candidates=count,
                        )
                    except Exception as exc:
                        log("pattern_scan_skipped", reason=type(exc).__name__)
        self.store.scanned(now)
