"""One-to-one transaction matching and correction identity checks."""

import re
from collections import Counter, defaultdict
from datetime import date

from .patterns import digest
from .rules import norm
from .statement_merchants import brand_prefix, compatible, location_base, merchant_key
from .statement_parser import WINDOW_DAYS, Line


class LedgerIndex:
    """Shared eligible ledger rows for pairing, explanations and totals."""

    def __init__(self, rows):
        self.rows = []
        self.days = []
        self.amounts = defaultdict(list)
        unique = {}
        for x in rows:
            if x.get("tombstone") or x.get("error") or x.get("is_child"):
                continue
            key = x.get("id")
            if key:
                if key in unique:
                    if unique[key] != x:
                        raise ValueError("Conflicting versions of one Actual entry")
                    continue
                unique[key] = x
            day = date.fromisoformat(x["date"])
            self.amounts[x["amount"], day.toordinal()].append(len(self.rows))
            self.rows.append(x)
            self.days.append(day)

    def nearby(self, line):
        for day in line.window():
            yield from self.amounts.get((line.amount, day), ())

    def __iter__(self):
        return iter(self.rows)

    def __getitem__(self, i):
        return self.rows[i]


def ledger_rows(rows):
    return rows if isinstance(rows, LedgerIndex) else LedgerIndex(rows)


TARGET_FIELDS = (
    "account",
    "id",
    "date",
    "imported_id",
    "imported_payee",
    "payee",
    "amount",
    "category",
    "cleared",
)


def target_version(x):
    return digest(str(tuple(x.get(field) for field in TARGET_FIELDS)))


def proposal_key(account, line, target):
    return digest(
        str(
            (
                account,
                line[:4],
                target and target.get("id"),
                target and target["amount"],
            )
        )
    )


def bank_identity(value):
    if not value or value.startswith(("gmail:", "statement:")):
        return None
    if value.startswith("bank:"):
        parts = value.split(":", 4)
        if len(parts) == 5:
            return parts[-1]
    return value


def matches(lines, ledger, *, aliases=None, account=None, rejected=()):
    """Reserve bank IDs first, then accept only uncontested best pairs."""
    aliases = aliases or {}
    lines = [Line(*raw) for raw in lines]
    ids = defaultdict(list)
    names = defaultdict(list)
    imported = {}
    labels = {}
    ledger = ledger_rows(ledger)
    days = ledger.days
    nearby = ledger.nearby
    for i, x in enumerate(ledger):
        ids[bank_identity(x.get("imported_id"))].append(i)
        imported[i] = norm(x.get("imported_payee"))
        names[imported[i].replace(" ", "")[:12]].append(i)
        labels[i] = [
            (norm(n), merchant_key(n))
            for n in (x.get("imported_payee"), x.get("statement_payee"))
            if norm(n)
        ]

    normalized = [norm(line.name) for line in lines]
    merchant_keys = {
        name: (merchant_key(name), location_base(name)) for name in set(normalized)
    }
    reserved = set()
    results = [("No match", None)] * len(lines)
    retry = set()
    refs = Counter(line.bank_id for line in lines if line.bank_id)
    for j, line in enumerate(lines):
        if line.bank_id and (refs[line.bank_id] > 1 or ids.get(line.bank_id)):
            group = ids[line.bank_id]
            reserved.update(group)
            if len(group) != 1 or refs[line.bank_id] > 1:
                results[j] = ("Ambiguous", None)
            else:
                x = ledger[group[0]]
                if rejected and proposal_key(account, line, x) in rejected:
                    results[j] = ("Different transactions", None)
                    continue
                results[j] = (
                    "Matched" if x["amount"] == line.amount else "Amount differs",
                    x,
                )

    def rank(j, line, claims, attempt):
        name = normalized[j]
        key, base = merchant_keys[name]
        fallbacks = []
        payment = line.amount > 0 and re.search(
            r"\b(AUTOPAY|AUTO PAY|PYMT|CARD PAYMENT|PAYMENT THANK YOU)\b", name
        )
        if payment:
            payment = sum(bool(ledger[i].get("transfer_id")) for i in nearby(line)) == 1
        best = None
        winner = None
        for i in nearby(line):
            day = days[i]
            x = ledger[i]
            if name in aliases and aliases[name] != x.get("payee"):
                continue
            if any(name == n for n, _ in labels[i]):
                tier = 0
            elif aliases.get(name) and aliases[name] == x.get("payee"):
                tier = 1
            elif (base and any(base == k for _, k in labels[i])) or (
                day == line.date
                and not payment
                and any(brand_prefix(key, n) for n, _ in labels[i])
            ):
                if not x.get("transfer_id") and i not in reserved:
                    fallbacks.append(i)
                continue
            elif any(compatible(key, k) for _, k in labels[i]):
                tier = 2
            elif payment and x.get("transfer_id") and not attempt:
                tier = 3
            else:
                continue
            results[j] = ("Ambiguous", None)
            if i in reserved:
                continue
            if tier <= 2:
                retry.add(j)
            purchase = abs((line.date - day).days)
            score = (
                min(purchase, abs(((line.posted or line.date) - day).days)),
                purchase,
                tier,
            )
            if best is None or score < best:
                best, winner = score, i
            elif score == best:
                winner = None
        if fallbacks and results[j][0] == "No match":
            results[j] = ("Ambiguous", None)
            if len(fallbacks) == 1 and days[fallbacks[0]] in (line.date, line.posted):
                # An explicit merchant match always outranks a brand or location inference.
                claims[fallbacks[0]].append(((WINDOW_DAYS + 1, 0, 0), j))
        if winner is not None:
            claims[winner].append((best, j))

    # Retry only amounts for which a stronger claim changed availability.
    # Bound work on dense exports and leave unresolved ties for review.
    pending = [j for j, (status, _) in enumerate(results) if status == "No match"]
    for attempt in range(8):
        claims = defaultdict(list)
        for j in pending:
            rank(j, lines[j], claims, attempt)
        matched_amounts = set()
        for i, group in claims.items():
            group.sort()
            if len(group) > 1 and group[0][0] == group[1][0]:
                continue
            j = group[0][1]
            x = ledger[i]
            other = bank_identity(x.get("imported_id"))
            conflict = lines[j].bank_id and other and lines[j].bank_id != other
            results[j] = ("Conflicting bank identifiers" if conflict else "Matched", x)
            reserved.add(i)
            if not conflict:
                matched_amounts.add(lines[j].amount)
        if not matched_amounts:
            break
        pending = [
            j
            for j in retry
            if results[j][0] == "Ambiguous" and lines[j].amount in matched_amounts
        ]
        if not pending:
            break
    corrections = defaultdict(list)
    contested = set()
    for j, line in enumerate(lines):
        if results[j][0] != "No match":
            continue
        name = normalized[j]
        compact = name.replace(" ", "")
        candidates = [
            i
            for i in names.get(compact[:12], ())
            if i not in reserved
            and line.near(days[i])
            and ledger[i]["amount"] != line.amount
            and (
                name == imported[i]
                or (
                    len(compact) >= 12
                    and compatible(compact, imported[i].replace(" ", ""))
                )
            )
        ]
        if rejected and candidates:
            candidates = [
                i
                for i in candidates
                if proposal_key(account, line, ledger[i]) not in rejected
            ]
            if not candidates:
                results[j] = ("Different transactions", None)
        if not candidates:
            continue
        results[j] = ("Ambiguous", None)
        if len(candidates) == 1 and not any(i not in reserved for i in nearby(line)):
            corrections[candidates[0]].append(j)
        else:
            contested.update(candidates)
    for i, group in corrections.items():
        if i in contested or len(group) != 1:
            continue
        j = group[0]
        other = bank_identity(ledger[i].get("imported_id"))
        conflict = lines[j].bank_id and other and lines[j].bank_id != other
        results[j] = (
            "Conflicting bank identifiers" if conflict else "Amount differs",
            ledger[i],
        )
    yield from results


def compare(lines, ledger):
    for status, _ in matches(lines, ledger):
        yield status
