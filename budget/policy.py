"""Only suggest categories from visible Actual categories. Never create rules."""

import json
import re
import time
from datetime import date
from statistics import median

from .config import Limits
from .log import log
from .patterns import digest
from .rules import norm, shift, valid

RISK = re.compile(
    r"\b(hold|temporary|estimated|adjustment|tip|fuel|gas|pump|hotel|rental|reversal|reversed|provisional|verification|refund|deposit|restaurant|may change|not final|preauth\w*)\b",
    re.I,
)


def summary_agrees(parsed, rows, diff):
    """Wells withdrawal descriptions may contain an ACH date and trace identifier."""
    if (
        parsed.kind != "summary"
        or parsed.bank != "wells"
        or not parsed.rows
        or len(parsed.rows) != len(rows)
        or any(
            not re.fullmatch(r"\d+\.(date|merchant|bank_reference)", field)
            for field in diff
        )
    ):
        return False
    for source, t in zip(parsed.rows, rows, strict=True):
        description = norm(source["merchant"])
        merchant = norm(t["merchant"])
        reference = norm(t.get("bank_reference"))
        if (
            not merchant
            or not (description + " ").startswith(merchant + " ")
            or t["amount_cents"] != source["amount_cents"]
            or t.get("imported_id") != f"gmail:{parsed.mail['id']}:txn:{t['index']}"
            or t.get("review_classification") != "none"
            or t["state"] != "ready"
        ):
            return False
        if description == merchant and not reference and t["date"] == source["date"]:
            continue
        # An ACH descriptor must start immediately after the complete merchant.
        detail = re.fullmatch(
            r"(MONEYLINE|PAYMENT) (\d{6}) ([A-Z0-9]+)(?: .*)?",
            description[len(merchant) + 1 :],
        )
        if not detail or not reference or len(reference) < 8:
            return False
        kind, stamp, trace = detail.groups()
        # PAYMENT can append a five-letter name code to a nine-digit trace.
        if trace != reference and not (
            kind == "PAYMENT"
            and re.fullmatch(r"\d{9}", reference)
            and re.fullmatch(reference + r"[A-Z]{5}", trace)
        ):
            return False
        if not valid_summary_date(t, source, stamp):
            return False
    return True


def valid_summary_date(t, source, stamp):
    try:
        embedded = date.fromisoformat(t["date"])
        posted = date.fromisoformat(source["date"])
    except (TypeError, ValueError):
        return False
    return (
        source["amount_cents"] < 0
        and 0 <= (posted - embedded).days <= 3
        and any(embedded.strftime(fmt) == stamp for fmt in ("%y%m%d", "%m%d%y"))
    )


def enrich(store, parsed, observation, rows, refs):
    if not parsed or not observation:
        return
    diff = json.loads(observation.differences)
    financial = any(
        x.split(".")[-1]
        in (
            "count",
            "index",
            "amount_cents",
            "date",
            "account",
            "bank_reference",
            "account_conflict",
            "account_mixed",
        )
        for x in diff
    )
    aligned = (
        financial
        and summary_agrees(parsed, rows, diff)
        and observation.binding
        and store.bindings(observation.binding) == {t["account"] for t in rows}
    )
    if aligned:
        observation = observation._replace(
            raw=observation.differences, differences="[]"
        )
        log("summary_fields_verified", transactions=len(rows))
    for i, t in enumerate(rows):
        if t["state"] == "skipped":
            continue
        if aligned:
            t["date"] = parsed.rows[i]["date"]
        elif financial:
            t.update(
                state="pending",
                requires_review=True,
                review_reason="Bank parser and model disagree. Verify the financial fields.",
            )
        risk = RISK.search(
            parsed.body + " " + t["merchant"] + " " + str(t.get("review_reason"))
        )
        if risk and parsed.kind == "purchase" and t["state"] == "ready":
            t.update(
                state="pending",
                requires_review=True,
                review_reason="Possible temporary amount. Confirm the final charge.",
            )
        if len(parsed.rows) != len(rows) or not valid(t, refs):
            continue
        source = parsed.rows[i]
        if source.get("merchant") and not financial:
            t["imported_payee"] = source["merchant"]
        if not observation.binding or not norm(t["merchant"]):
            continue
        scope = digest(
            json.dumps(
                [parsed.key, observation.binding, t["account"], norm(t["merchant"])]
            )
        )
        t["scope"] = scope
        if diff or risk:
            store.run("delete from exemption where scope=?", (scope,))
            continue
        if abs(t["amount_cents"]) > store.limits.ceiling:
            store.run("delete from exemption where scope=?", (scope,))
            continue
        if (
            parsed.kind != "purchase"
            or len(rows) != 1
            or not source.get("merchant")
            or norm(source["merchant"]) != norm(t["merchant"])
            or t.get("review_classification") in ("ambiguous", "invalid", "duplicate")
            or t["state"] != "pending"
            or not -store.limits.ceiling <= t["amount_cents"] < 0
            or not re.fullmatch(
                r"(?:transaction |purchase |amount |is )*(?:pending|pending authorization|pending purchase)[. ]*",
                str(t.get("review_reason")).lower(),
            )
        ):
            continue
        history = store.run(
            """select decision,json_extract(payload,'$.amount_cents') amount,exists(select 1 from audit a where a.item=item.id and a.event='edited') or exists(select 1 from settlement_change c where c.mid=item.mid) corrected from item
          where (decision='ignored' or state in ('verified','completed')) and decided>? and json_extract(payload,'$.scope')=?""",
            (time.time() - 180 * 86400, scope),
        )
        if len(history) < store.limits.approvals or any(
            x["decision"] != "approved" or x["corrected"] for x in history
        ):
            continue
        if abs(t["amount_cents"]) > 3 * median(abs(x["amount"]) for x in history):
            store.run("delete from exemption where scope=?", (scope,))
            continue
        if store.run("select 1 from exemption where scope=?", (scope,)):
            t.update(
                state="ready", requires_review=False, review_reason=None, exempt=True
            )
            log("exemption_applied")
        else:
            t["remember"] = True

    return observation


DEFAULT_LIMITS = Limits()


def category(t, refs, api, limits=DEFAULT_LIMITS):
    if "rules" not in refs:
        return
    t.pop("category", None)
    suggestion = None
    t["category"] = None
    raw = t.get("imported_payee") or t["merchant"]
    names = {p["id"]: p for p in refs["payees"]}
    cats = {
        x["id"]: x.get("name", "") for x in refs["categories"] if not x.get("hidden")
    }
    uncertain = False
    for rule in refs["rules"]:
        if rule.get("actions") and all(
            a.get("op") == "link-schedule" for a in rule["actions"]
        ):
            continue
        conditions = rule.get("conditions", [])
        if len(conditions) != 1 or conditions[0].get("field") != "imported_payee":
            uncertain = True
            continue
        c = conditions[0]
        op, v = c.get("op"), c.get("value")
        if op == "oneOf" and isinstance(v, list):
            match = norm(raw) in [norm(x) for x in v]
        elif op == "contains" and isinstance(v, str):
            match = norm(v) in norm(raw)
        else:
            uncertain = True
            continue
        if match:
            for a in rule["actions"]:
                if a.get("field") == "category":
                    t["category_label"] = cats.get(a.get("value"), "Actual rule")
                    t["category_source"] = "Actual rule"
                    return
                if a.get("field") != "payee" or names.get(a.get("value"), {}).get(
                    "transfer_acct"
                ):
                    return
    if (
        not valid(t, refs)
        or not cats
        or any(
            p.get("transfer_acct")
            and norm(p.get("name")) in (norm(raw), norm(t["merchant"]))
            for p in names.values()
        )
        or re.search(r"\b(transfer|autopay|payment|pymt)\b", raw, re.I)
    ):
        return
    try:
        examples = []
        for x in sorted(
            api.lookup(t["account"], shift(t["date"], -365), shift(t["date"], -1)),
            key=lambda x: x.get("date", ""),
            reverse=True,
        ):
            if (
                x.get("tombstone")
                or x.get("transfer_id")
                or x.get("category") not in cats
                or x.get("date", "") >= t["date"]
            ):
                continue
            if norm(raw) == norm(x.get("imported_payee")) or norm(
                t["merchant"]
            ) == norm(names.get(x.get("payee"), {}).get("name")):
                examples.append(x["category"])
                if len(examples) == 20:
                    break
        result = api.suggest(raw, cats, examples)
        suggestion = result["category"]
        score = result["confidence"]
        if (
            type(score) not in (float, int)
            or not 0 <= score <= 1
            or suggestion not in cats
        ):
            return
        if (
            not uncertain
            and score >= limits.confidence / 100
            and len(examples) >= 3
            and examples.count(suggestion) == len(examples)
        ):
            t["category"] = suggestion
    except Exception as exc:
        log("category_unavailable", error=type(exc).__name__)
        return
    if suggestion in cats:
        t.update(category_label=cats[suggestion], category_source="AI suggestion")
