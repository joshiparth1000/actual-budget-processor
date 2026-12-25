"""Account-local statement merchant matching. No writes to Actual rules."""

import hmac
import re
from collections import defaultdict

from .rules import norm


def alias_key(key, account, merchant):
    return hmac.digest(
        key, f"statement-alias/{account}/{norm(merchant)}".encode(), "sha256"
    ).hex()


def merchant_key(name):
    # Remove terminal numbers and common payment-processor decorations.
    text = norm(name)
    text = re.sub(r"^(?:SQ|SP|TST) ", "", text)
    text = re.sub(r"^\d{4,} (?=[A-Z])", "", text)
    text = re.sub(r" (?:US |WHSE )?\d{3,}(?: OUTSIDE)?$", "", text)
    text = re.sub(r"\bDRG\b", "DRUG", text)
    text = re.sub(r"\bAND\b", "", text)
    return text.replace(" ", "")


def brand_prefix(key, normalized_name):
    """Match complete leading words, including possessives split by normalization."""
    if (
        len(key) < 5
        or not key.isalpha()
        or key
        in {
            "PAYMENT",
            "PURCHASE",
            "DEBIT",
            "CREDIT",
            "TRANSFER",
            "ONLINE",
            "STORE",
            "MARKET",
            "SQUARE",
            "PAYPAL",
            "CHECKCARD",
            "RESTAURANT",
        }
    ):
        return False
    prefix = ""
    for word in normalized_name.split()[:-1]:
        prefix += word
        if len(prefix) >= len(key):
            return prefix == key
    return False


def location_base(name):
    """Keep the full merchant before an explicit location, never an arbitrary prefix."""
    base, _, place = norm(name).partition(" AT ")
    if not place or not re.search("[A-Z]", place):
        return None
    key = merchant_key(base)
    return key if len(key) >= 8 else None


def compatible(a, b):
    if not a or not b:
        return False
    if a == b:
        return len(a) >= 4
    short, long = sorted((a, b), key=len)
    return len(short) >= 12 and long.startswith(short) and len(long) - len(short) <= 6


def native_aliases(refs):
    """Only unambiguous, exact imported-payee rules with a set-payee action."""
    payees = {
        p["id"]: p.get("name")
        for p in refs.get("payees", [])
        if not p.get("transfer_acct") and not p.get("tombstone")
    }
    aliases = defaultdict(set)
    for rule in refs.get("rules", []):
        conditions = rule.get("conditions") or []
        if len(conditions) != 1 or rule.get("tombstone") or rule.get("disabled"):
            continue
        condition = conditions[0]
        if condition.get("field") != "imported_payee":
            continue
        values = condition.get("value")
        if condition.get("op") == "is":
            values = [values]
        elif condition.get("op") != "oneOf":
            continue
        if not isinstance(values, list):
            continue
        for action in rule.get("actions") or []:
            target = action.get("value")
            if (
                action.get("op") != "set"
                or action.get("field") != "payee"
                or not isinstance(target, str)
                or target not in payees
            ):
                continue
            for name in values:
                if isinstance(name, str) and norm(name):
                    aliases[norm(name)].add(target)
    return payees, aliases


def bindings(s, account, lines, ledger, refs):
    payees, aliases = native_aliases(refs)
    learned = {
        row["source"]: row["payee"]
        for row in s.store.run("select source,payee from statement_alias")
    }
    for x in ledger:
        x["statement_payee"] = payees.get(x.get("payee"))
    result = {}
    for line in lines:
        name = norm(line.name)
        if name in aliases:
            result[name] = (
                next(iter(aliases[name])) if len(aliases[name]) == 1 else None
            )
        else:
            target = learned.get(alias_key(s.key, account, line.name))
            if target in payees:
                result[name] = target
    return result


def repeated_aliases(lines, ledger):
    """Only infer an abbreviation within this comparison from independent examples."""
    dates = defaultdict(set)
    amounts = defaultdict(set)
    targets = defaultdict(set)
    index = defaultdict(list)
    counts = defaultdict(int)
    for x in ledger:
        index[x["date"], x["amount"]].append(x)
    for line in lines:
        counts[line.date.isoformat(), line.amount] += 1
    for line in lines:
        key = line.date.isoformat(), line.amount
        if counts[key] != 1 or len(index[key]) != 1:
            continue
        x = index[key][0]
        if line.bank_id or x.get("transfer_id") or not x.get("statement_payee"):
            continue
        source = norm(line.name)
        targets[source].add(x["payee"])
        dates[source].add(line.date)
        amounts[source].add(line.amount)
    labels = {x.get("payee"): x.get("statement_payee") for x in ledger}
    recommendations = {}
    for name, ids in targets.items():
        if len(ids) != 1 or len(amounts[name]) < 2 or len(dates[name]) < 3:
            continue
        target = next(iter(ids))
        label = labels[target]
        short = merchant_key(name)
        full = merchant_key(label)
        initials = "".join(re.findall("[A-Z]", label))
        if len(short) >= 2 and short == initials:
            recommendations[name] = (
                target,
                "The initials agree across at least three purchase dates and two amounts.",
            )
        elif (
            len(short) == 2
            and len(dates[name]) >= 5
            and full.startswith(short[0])
            and short[1] in full[2:]
        ):
            recommendations[name] = (
                target,
                "The abbreviation fits and at least five purchase dates and two amounts agree.",
            )
    return recommendations
