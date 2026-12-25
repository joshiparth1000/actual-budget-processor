"""Statement review explanations and proposals."""

from collections import Counter, defaultdict
from datetime import date
from itertools import combinations

from .patterns import digest
from .rules import norm, protected
from .statement_matching import (
    bank_identity,
    compare,
    ledger_rows,
    matches,
    proposal_key,
    target_version,
)
from .statement_merchants import repeated_aliases
from .statement_parser import (
    WINDOW_DAYS,
    ColumnChoice,
    Line,
    StatementError,
    cents,
    day,
    parse,
)

__all__ = [
    "WINDOW_DAYS",
    "ColumnChoice",
    "Line",
    "StatementError",
    "cents",
    "day",
    "parse",
    "compare",
    "matches",
    "discrepancies",
    "ledger_rows",
]


def suggest_variance(line, status, target, kind, repeats, nearby, linked):
    """Describe evidence only. Suggestions never decide or link transactions."""
    if repeats > 1:
        return f"{repeats} statement rows share this date, amount and merchant. Check whether these are separate purchases or overlapping exports."
    if status == "Different transactions":
        return "You ruled out the previous pairing. No other unique match was found. Check the statement and Actual before making changes."
    if status == "Ambiguous":
        return "More than one pairing is possible. Compare the posting dates and bank references before counting this entry."
    if status == "Conflicting bank identifiers":
        return "Bank references differ. Verify both entries in the bank export before treating them as one purchase."
    if status == "Amount differs":
        if line.amount * target["amount"] < 0:
            return "The signs are opposite. Check for a refund or reversed debit and credit columns."
        if protected(target):
            return "Actual protects this entry. Check for a split, transfer or locked transaction before editing."
        return "Compare the settled amount with the original charge. A tip, fee or adjusted authorization may explain the difference."
    available = [x for x in nearby if x.get("id") not in linked]
    if len(available) == 1:
        other = available[0]
        if norm(line.name) in {
            norm(other.get("imported_payee")),
            norm(other.get("statement_payee")),
        }:
            return "The merchant and amount agree. Check the account’s payee rules and bank references before pairing these entries."
        name = other.get("imported_payee") or "an unnamed entry"
        return f"Possible merchant name difference. Actual has the same amount for {name} on {other['date']}. Verify the payee before importing."
    if available:
        return f"{len(available)} unpaired Actual entries have the same amount near these dates. Check their payees before importing."
    if nearby:
        return "A nearby Actual entry with this amount is already paired. Check for a repeated charge or duplicate statement line."
    if kind == "missing":
        return "No nearby entry with this amount. Check other accounts and late postings before choosing Import."
    return "Check the bank reference and transaction date in Actual."


def combined_hints(lines, comparison, ledger):
    """Suggest only unique two-to-one sums among unpaired, same-merchant rows."""
    unpaired = defaultdict(list)
    for j, (line, (status, _)) in enumerate(zip(lines, comparison, strict=True)):
        if not line.bank_id and status in ("No match", "Ambiguous", "Amount differs"):
            unpaired[norm(line.name)].append(j)
    taken = {
        x.get("id") for status, x in comparison if x and status != "Amount differs"
    }
    groups = defaultdict(list)
    for x in ledger:
        name = norm(x.get("imported_payee"))
        if (
            name
            and name in unpaired
            and x.get("id") not in taken
            and not protected(x)
            and not bank_identity(x.get("imported_id"))
        ):
            groups[name].append((date.fromisoformat(x["date"]), x["amount"]))
    hints = defaultdict(list)
    for name, entries in groups.items():
        indexes = unpaired[name]
        if max(len(entries), len(indexes)) > 40:
            continue
        for d, total in entries:
            pairs = [
                (a, b)
                for a, b in combinations(indexes, 2)
                if lines[a].near(d)
                and lines[b].near(d)
                and lines[a].amount * lines[b].amount > 0
                and lines[a].amount + lines[b].amount == total
            ]
            if len(pairs) == 1:
                for j in pairs[0]:
                    hints[j].append(
                        f"Possible combined purchase. Two statement rows add up to Actual’s {total / 100:,.2f} on {d}. Check both before making changes."
                    )
        for j in indexes:
            line = lines[j]
            for (d, a), (e, b) in combinations(entries, 2):
                if line.near(d) and line.near(e) and a * b > 0 and a + b == line.amount:
                    hints[j].append(
                        f"Possible split. Two Actual entries ({a / 100:,.2f} and {b / 100:,.2f}) add up to this statement amount. Check both before making changes."
                    )
    return {j: h[0] for j, h in hints.items() if len(h) == 1}


def discrepancies(
    account, lines, ledger, complete=None, *, comparison=None, aliases=None
):

    lines = [Line(*line) for line in lines]
    ledger = ledger_rows(ledger)

    def candidates(line):
        return (ledger[i] for i in ledger.nearby(line))

    occurrences = Counter((r[0], r[1], norm(r[2])) for r in lines)
    references = Counter(r[3] for r in lines if r[3])
    if comparison is None:
        comparison = list(matches(lines, ledger, aliases=aliases))
    seen = {target.get("id") for _, target in comparison if target}
    hints = combined_hints(lines, comparison, ledger)
    inferred = repeated_aliases(lines, ledger)
    copies = Counter()
    demand = Counter(
        x.get("id")
        for line, (_, target) in zip(lines, comparison, strict=True)
        if not target
        for x in candidates(line)
    )
    for j, (line, (status, target)) in enumerate(zip(lines, comparison, strict=True)):
        day, amount, name, bank_id = line[:4]
        if status == "Matched":
            continue
        nearby = list(candidates(line))
        repeats = occurrences[day, amount, norm(name)]
        kind = "investigate"
        payload = dict(
            account=account,
            date=day.isoformat(),
            posted=line.posted.isoformat() if line.posted else None,
            merchant=name,
            amount=amount,
            bank_id=bank_id,
        )
        if (
            status == "No match"
            and amount
            and repeats == 1
            and references[bank_id] <= 1
            and not nearby
        ):
            kind = "missing"
        if (
            status == "Amount differs"
            and references[bank_id] <= 1
            and repeats == 1
            and line.near(date.fromisoformat(target["date"]))
            and not protected(target)
            and amount * target["amount"] > 0
        ):
            kind = "correction"
            payload.update(
                target=target["id"],
                before=target["amount"],
                target_version=target_version(target),
            )
        label = f"{day} · {name} · {amount / 100:,.2f} · {status}"
        if target:
            label += f" · Actual {target['amount'] / 100:,.2f}"
        payload["reason"] = status
        payload["suggestion"] = suggest_variance(
            line, status, target, kind, repeats, nearby, seen
        )
        if target:
            payload.update(actual_amount=target["amount"], actual_date=target["date"])
        available = [x for x in nearby if x.get("id") not in seen]
        if j in hints:
            kind = "investigate"
            payload.pop("target", None)
            payload.pop("before", None)
            payload.pop("target_version", None)
            payload["suggestion"] = hints[j]
        elif (
            status == "No match"
            and len(available) == 1
            and norm(name) not in (aliases or {})
            and repeats == 1
            and amount
        ):
            other = available[0]
            payee = other.get("statement_payee")
            if (
                payee
                and norm(name) not in {norm(payee), norm(other.get("imported_payee"))}
                and demand[other["id"]] == 1
                and not other.get("transfer_id")
                and not (bank_id and bank_identity(other.get("imported_id")))
            ):
                confident = (
                    inferred.get(norm(name), (None, None))[0] == other["payee"]
                    and other["date"] == day.isoformat()
                )
                payload.update(alias_payee=other["payee"], recommend_alias=confident)
                advice = (
                    f"Remember recommended. {inferred[norm(name)][1]}"
                    if confident
                    else "Leave pending unless you recognize both names. The amount and date alone cannot confirm a merchant."
                )
                payload["suggestion"] = (
                    f"Possible merchant name difference. Actual has {payee} on {other['date']} for the same amount. {advice} Saving Remember applies this name to {payee} on this account in future comparisons."
                )
        if kind == "correction":
            payload["reason"] = "Possible amount adjustment"
            if target.get("imported_payee"):
                payload["suggestion"] = (
                    f"Actual lists {target['imported_payee']}. " + payload["suggestion"]
                )
        payload["label"] = label
        key = proposal_key(account, line, target)
        copies[key] += 1
        if copies[key] > 1:
            key = digest(f"{key}/copy/{copies[key]}")
        yield key, kind, payload
    if complete:
        start, end = complete
        for x in ledger:
            if start <= x["date"] <= end and x.get("id") not in seen:
                yield (
                    digest(str((account, x["id"], start, end))),
                    "investigate",
                    dict(
                        account=account,
                        actual_id=x["id"],
                        coverage=[start, end],
                        actual_amount=x["amount"],
                        actual_date=x["date"],
                        merchant=x.get("imported_payee") or "Actual transaction",
                        reason="Not matched in statement",
                        suggestion="Check adjacent statements for late postings and check Actual for a manual or duplicate entry.",
                        label=f"{x['date']} · {x.get('imported_payee') or 'Actual transaction'} · {x['amount'] / 100:,.2f} · Not matched in statement",
                    ),
                )
