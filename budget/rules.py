"""Deterministic policy. No I/O, model calls or wall clock."""

import html
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .log import log, ref

ZONE = ZoneInfo("America/Phoenix")


def shift(day, offset):
    return (date.fromisoformat(day) + timedelta(days=offset)).isoformat()


def norm(s):
    return re.sub("[^A-Z0-9]+", " ", (s or "").upper()).strip()


def canonical_id(t, mid):
    if t.get("idempotency_source") == "bank_reference" or (
        t.get("imported_id") or ""
    ).startswith("bank:"):
        reference = t.get("bank_reference")
        if not reference or not norm(reference):
            return ""
        return f"bank:{t['account']}:{t['date']}:{t['amount_cents']}:{reference}"
    return f"gmail:{mid}:txn:{t['index']}"


def valid(t, refs, mid=None):
    try:
        if date.fromisoformat(t["date"]).isoformat() != t["date"]:
            return False
    except (ValueError, TypeError):
        return False
    return bool(
        t["account"]
        in {
            x["id"]
            for x in refs["accounts"]
            if not x.get("closed") and not x.get("tombstone") and not x.get("offbudget")
        }
        and t["merchant"]
        and t["imported_id"]
        and type(t["amount_cents"]) is int
        and t["amount_cents"] != 0
        and (mid is None or t["imported_id"] == canonical_id(t, mid))
    )


def prepare(mail, output, refs):
    text = " ".join(
        html.unescape(
            re.sub(
                "<[^>]*>",
                " ",
                " ".join(
                    mail.get(k, "") for k in ("subject", "text", "html", "snippet")
                ),
            )
        ).split()
    )

    def has(pattern):
        return re.search(pattern, text, re.IGNORECASE)

    day = mail["date"][:10]
    cards = {
        a["id"]
        for a in refs["accounts"]
        if re.search(r"credit\s*card", a["name"], re.IGNORECASE)
    }
    transfers = [
        norm(p["name"])
        for p in refs["payees"]
        if p.get("transfer_acct") in cards and norm(p["name"])
    ]
    credit = has(r"\bdeposit credit date\s*[:#-]?\s*(\d{1,2}/\d{1,2}/\d{4})\b")
    future = None
    if credit and has(
        r"\b(mobile deposit|deposited a check|check deposit|what'?s next for your check)\b"
    ):
        future = datetime.strptime(credit[1], "%m/%d/%Y").date().isoformat()
    available = has(
        r"\b(direct deposit|payroll|paycheck|paid|deposit(?:ed)?|credit(?:ed)?)\b"
    ) and has(
        r"\b(available (?:to (?:use|spend) )?(?:right )?now|can (?:use|spend|access) (?:the |your )?(?:money|funds) now|(?:money|funds) (?:is|are) (?:now )?available|is now in (?:your )?account|has been credited|has been deposited)\b"
    )
    uncertain = has(
        r"\b(scheduled|estimated|estimate only|up to|may change|amount (?:is )?not final|not yet available|currently unavailable|will be available|expected (?:on|by|to)|may be reversed|could be reversed|provisional credit|temporary credit|subject to|if approved|conditional|verification required)\b"
    )
    # The published deposit node changes the envelope and clearing metadata.
    # Explicit per-item review flags take precedence in Prepare Normal REST Import.
    raw_rows = output["transactions"]
    positive = any((t["amount_cents"] or 0) > 0 for t in raw_rows)
    held = bool(future and future > day and positive)
    exact = all(
        (t["amount_cents"] or 0) > 0 and (t["merchant"] or "").strip() for t in raw_rows
    )
    adjust_date = (
        not held
        and exact
        and available
        and not uncertain
        and output.get("requires_review")
        and output.get("review_classification") == "provisional_confident"
        and not has(
            r"\b(transaction|deposit|posted|effective|payment|availability)\s+date\b"
        )
    )
    rows = []
    errors = []
    seen = set()
    for i, raw in enumerate(output["transactions"], 1):
        t = dict(
            raw, index=i, merchant=(raw["merchant"] or "").strip(), import_cleared=True
        )
        # Only policy code and explicit reviewer input may populate these fields.
        for key in (
            "scope",
            "exempt",
            "remember",
            "user_notes",
            "imported_payee",
            "auto_clear_on",
            "category_label",
            "category_source",
        ):
            t.pop(key, None)
        if t["category"] not in {
            c["id"] for c in refs["categories"] if not c.get("hidden")
        }:
            t["category"] = None
        m = norm(t["merchant"])
        payment = m and (
            any(m in p or p in m for p in transfers)
            or re.search(
                r"\b(CHASE|JPMORGAN|CAPITAL ONE|SYNCHRONY|CITI|AMEX|DISCOVER)\b.*\b(CC|CARD|PAYMENT|PYMT|AUTOPAY|CRCARDPMT)\b",
                m,
            )
        )
        skip = payment and (
            (t["date"] or "") > day
            or has(
                r"\b(scheduled|upcoming|will be (sent|processed|withdrawn)|scheduled for|payment date)\b"
            )
        )
        t["imported_id"] = raw["imported_id"].strip()
        expected = canonical_id(t, mail["id"])
        if t["imported_id"] != expected:
            errors.append(f"Inconsistent import identity at {i}")
        t["imported_id"] = expected
        if held and (t["amount_cents"] or 0) > 0:
            t.update(import_cleared=False, auto_clear_on=future)
        elif adjust_date:
            t["date"] = day
            t["imported_id"] = canonical_id(t, mail["id"])
        if not valid(t, refs) or raw["index"] != i:
            errors.append(f"Invalid transaction fields or index at {i}")
        if t["imported_id"] in seen:
            errors.append("Duplicate imported ID in alert")
        seen.add(t["imported_id"])
        t["state"] = (
            "skipped" if skip else "pending" if t["requires_review"] else "ready"
        )
        if (
            t["state"] == "ready"
            and (t["amount_cents"] or 0) < 0
            and has(
                r"\b(?:temporary hold|amount (?:may change|is not final)|preauthorization hold)\b"
            )
        ):
            t.update(
                state="pending",
                requires_review=True,
                review_reason="Possible temporary amount. Confirm the final charge.",
            )
        rows.append(t)
    if not rows:
        raise ValueError("empty extraction")
    if errors:
        for t in rows:
            if t["state"] != "skipped":
                t.update(
                    state="pending",
                    review_reason="; ".join(errors),
                    requires_review=True,
                    review_classification="ambiguous_repeat",
                )
    return rows


def similar(a, b, history=False):
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    if a == b or (history and (a in b or b in a)):
        return True

    def tokens(s):
        return {x for x in s.split() if history or (len(x) > 1 and x.isalpha())}

    x, y = tokens(a), tokens(b)
    size = min(len(x), len(y))
    return size >= (1 if history else 2) and len(x & y) / size >= (
        0.6 if history else 0.75
    )


def same_source(notes, mid, index):
    return bool(
        re.search(r"Gmail message ID: " + re.escape(mid) + r"\b", notes)
        and re.search(
            r"transaction index:\s*" + str(index) + r"\b", notes, re.IGNORECASE
        )
    )


def bank_id(value):
    found = re.fullmatch(r"bank:[^:]+:\d{4}-\d\d-\d\d:-?\d+:(.+)", value or "")
    return norm(found[1]).replace(" ", "") if found else ""


def exact_rows(t, existing):
    return [
        x
        for x in existing
        if x.get("imported_id") == t["imported_id"] and not x.get("tombstone")
    ]


def verified_source(t, mid, x):
    return bool(
        x.get("id")
        and x.get("account") == t["account"]
        and x.get("amount") == t["amount_cents"]
        and x.get("cleared") is True
        and not any(
            x.get(k)
            for k in (
                "error",
                "tombstone",
                "is_parent",
                "is_child",
                "parent_id",
                "transfer",
                "transfer_id",
            )
        )
        and x.get("imported_id") == t["imported_id"] == f"gmail:{mid}:txn:{t['index']}"
        and same_source(x.get("notes") or "", mid, t["index"])
        and norm(t["merchant"])
        and norm(t["merchant"]) == norm(x.get("imported_payee"))
        and x.get("date") in {shift(t["date"], n) for n in range(4)}
    )


def import_conflict(t, mid, existing, approved):
    """Allow a date discrepancy only for an approved, independently identified posting."""
    rows = exact_rows(t, existing)
    if not rows:
        return False
    if len(rows) != 1:
        return True
    x = rows[0]
    if (
        x.get("amount") != t["amount_cents"]
        or x.get("error")
        or x.get("account", t["account"]) != t["account"]
    ):
        return True
    if x.get("date") == t["date"]:
        return False
    return not (approved and verified_source(t, mid, x))


def match(t, mid, existing, refs, approved):
    if import_conflict(t, mid, existing, approved):
        return "review", "Existing transaction has conflicting financial fields"
    names = {p["id"]: p["name"] for p in refs["payees"]}
    hits = []
    manual = False
    key = t["imported_id"]
    reference = norm(t.get("bank_reference")).replace(" ", "") or bank_id(key)
    for x in existing:
        if x.get("tombstone"):
            continue
        other = x.get("imported_id") or ""
        notes = x.get("notes") or ""
        source = same_source(notes, mid, t["index"])
        other_ref = bank_id(other)
        same_ref = bool(reference and reference == other_ref)
        if (
            x.get("account", t["account"]) != t["account"]
            or x.get("amount") != t["amount_cents"]
            or x.get("error")
            or not x.get("id")
        ):
            if source or same_ref or key == other:
                return "review", "Existing identity has conflicting financial fields"
            continue
        same = any(
            similar(t["merchant"], s)
            for s in (x.get("imported_payee"), names.get(x.get("payee")))
        )
        pair = {key.partition(":")[0], other.partition(":")[0]} == {"bank", "gmail"}
        weak = pair and same and x.get("date") == t["date"]
        if (weak or source) and reference and other_ref and not same_ref:
            return "review", "Conflicting bank references"
        if key == other or source or same_ref or weak:
            log(
                "duplicate_candidate",
                actual_ref=ref(x.get("id")),
                rule="imported_id"
                if key == other
                else "gmail_index"
                if source
                else "bank_reference"
                if same_ref
                else "same_day_cross_alert",
            )
            hits.append(x)
        if (
            same
            and not other
            and not re.search(
                "Gmail message ID:|transaction index:", notes, re.IGNORECASE
            )
        ):
            manual = True
    log(
        "duplicate_check",
        deterministic_matches=len(hits),
        manual_similarity=manual,
        approved=approved,
        stable_reference=bool(reference or key.startswith("bank:")),
    )
    if len(hits) > 1:
        return "review", "Multiple deterministic matches"
    if hits:
        return "matched", hits[0]["id"]
    if manual and not approved and not reference and not key.startswith("bank:"):
        return "review", "Possible manually entered duplicate"
    return "import", None


def recommend(t, history, decisions):
    n = 0
    for x in history:
        if (
            any(x.get(k) for k in ("error", "tombstone", "is_parent"))
            or x.get("account", t["account"]) != t["account"]
        ):
            continue
        a, b = x.get("amount"), t["amount_cents"]
        if a is None or b is None or a * b <= 0 or abs(a - b) > max(5000, abs(b) * 0.5):
            continue
        if any(
            similar(t["merchant"], x.get(k), True)
            for k in ("payee_name", "imported_payee", "payee", "notes")
        ):
            n += 1
    yes, no = decisions.count("approved"), decisions.count("ignored")
    total = yes + no
    result = "keep_in_review"
    confidence = (
        "high" if t["review_classification"] == "provisional_confident" else "low"
    )
    if n >= 3 and yes >= 3 and not no:
        result, confidence = "likely_approve", "high"
    elif no >= 3 and not yes:
        result, confidence = "likely_deny", "high"
    elif n >= 2 and total >= 3 and (yes / total >= 0.8 or yes / total <= 0.2):
        result, confidence = ("likely_approve" if yes > no else "likely_deny"), "medium"
    return f"{result} ({confidence}). {n} similar transactions, {yes} approvals, {no} denials."


def protected(tx):
    return any(
        tx.get(k)
        for k in (
            "reconciled",
            "locked",
            "is_parent",
            "is_child",
            "parent_id",
            "subtransactions",
            "transfer_id",
            "transfer",
            "error",
            "tombstone",
            "starting_balance_flag",
        )
    ) or not tx.get("id")


def due(x, today):
    marker = re.search(
        r"\bAuto clear on:\s*(\d{4}-\d\d-\d\d)\b", x.get("notes") or "", re.IGNORECASE
    )
    return bool(
        marker
        and marker[1] <= today
        and x.get("amount", 0) > 0
        and not protected(x)
        and x.get("cleared") is False
    )
