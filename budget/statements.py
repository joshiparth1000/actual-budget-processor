"""Read-only statement comparison. Each ledger row can satisfy at most one line."""

import csv
import io
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from html import unescape

from .rules import norm


def cents(value):
    value = re.sub(r"^([+-]?)\$", r"\1", value.strip())
    if not re.fullmatch(
        r"[+-]?(?:\d{1,10}|\d{1,3}(?:,\d{3}){1,3})(?:\.\d{1,2})?", value
    ):
        raise ValueError("Invalid amount")
    return int(Decimal(value.replace(",", "")) * 100)


def day(value):
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            pass
    raise ValueError("Invalid date")


def parse(filename, data):
    text = data.decode("utf-8-sig")
    result = []
    if filename.lower().endswith(".csv"):
        reader = csv.DictReader(io.StringIO(text), strict=True)
        reader.fieldnames = [x.strip().lower() for x in reader.fieldnames or []]
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError
        for r in reader:
            if None in r or None in r.values():
                raise ValueError
            result.append(
                (
                    day(r.get("transaction date") or r["date"]),
                    cents(r["amount"]),
                    r.get("description") or r["payee"],
                    r.get("fitid", ""),
                )
            )
    elif filename.lower().endswith((".ofx", ".qfx")):
        if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
            raise ValueError
        blocks = re.split("<STMTTRN>", text, flags=re.I)
        if len(re.findall(r"<ACCTID>", text, re.I)) > 1:
            raise ValueError
        for block in blocks[1:]:
            if "</STMTTRN>" not in block.upper():
                raise ValueError
            fields = {
                k.upper(): unescape(v.strip())
                for k, v in re.findall(
                    r"<(\w+)>([^<\r\n]+)", re.split("</STMTTRN>", block, flags=re.I)[0]
                )
            }
            result.append(
                (
                    day(fields["DTPOSTED"][:8]),
                    cents(fields["TRNAMT"]),
                    fields.get("NAME") or fields["MEMO"],
                    fields["FITID"],
                )
            )
    ids = [x[3] for x in result if x[3]]
    if (
        not 0 < len(result) <= 3000
        or len(set(ids)) != len(ids)
        or any(
            not norm(x[2])
            or len(x[2]) > 250
            or len(x[3]) > 160
            or x[3].startswith(("gmail:", "bank:", "statement:"))
            for x in result
        )
    ):
        raise ValueError
    return result


def bank_identity(value):
    if not value or value.startswith(("gmail:", "statement:")):
        return None
    if value.startswith("bank:"):
        parts = value.split(":", 4)
        if len(parts) == 5:
            return parts[-1]
    return value


def matches(lines, ledger):
    ledger = [
        x
        for x in ledger
        if not x.get("tombstone") and not x.get("error") and not x.get("is_child")
    ]
    by_id = {}
    by_name = {}
    for i, x in enumerate(ledger):
        by_id.setdefault(bank_identity(x.get("imported_id")), []).append(i)
        by_name.setdefault(norm(x.get("imported_payee")), []).append(
            (date.fromisoformat(x["date"]), i)
        )
    candidates = []
    for when, amount, name, bank_id in lines:
        matches = by_id.get(bank_id, []) if bank_id else []
        if not matches:
            matches = [
                i
                for day, i in by_name.get(norm(name), [])
                if abs((when - day).days) <= 3
            ]
            matches = [i for i in matches if ledger[i]["amount"] == amount] or matches
        candidates.append(matches)

    counts = Counter(i for group in candidates for i in group)
    for (_, amount, _, bank_id), group in zip(lines, candidates, strict=True):
        if not group:
            yield "No match", None
        elif len(group) > 1 or counts[group[0]] > 1:
            yield "Ambiguous", None
        elif (
            bank_id
            and (other := bank_identity(ledger[group[0]].get("imported_id")))
            and other != bank_id
        ):
            yield "Conflicting bank identifiers", ledger[group[0]]
        elif ledger[group[0]]["amount"] != amount:
            yield "Amount differs", ledger[group[0]]
        else:
            yield "Matched", ledger[group[0]]


def compare(lines, ledger):
    for status, _ in matches(lines, ledger):
        yield status


def protected(tx):
    return any(
        tx.get(k)
        for k in (
            "reconciled",
            "locked",
            "is_parent",
            "is_child",
            "transfer_id",
            "transfer",
            "error",
            "tombstone",
        )
    ) or not tx.get("id")


def discrepancies(account, lines, ledger, complete=None, *, comparison=None):
    from .patterns import digest

    seen = set()
    by_amount = {}
    for x in ledger:
        by_amount.setdefault(x.get("amount"), set()).add(date.fromisoformat(x["date"]))
    occurrences = Counter((d, a, norm(n)) for d, a, n, _ in lines)
    references = Counter(key for _, _, _, key in lines if key)
    if comparison is None:
        comparison = matches(lines, ledger)
    for line, (status, target) in zip(lines, comparison, strict=True):
        day, amount, name, bank_id = line
        if target:
            seen.add(target.get("id"))
        if status == "Matched":
            continue
        kind = "investigate"
        payload = dict(
            account=account,
            date=day.isoformat(),
            merchant=name,
            amount=amount,
            bank_id=bank_id,
        )
        if (
            status == "No match"
            and amount
            and occurrences[day, amount, norm(name)] == 1
            and references[bank_id] <= 1
            and not any(
                abs((other - day).days) <= 3 for other in by_amount.get(amount, ())
            )
        ):
            kind = "missing"
        if (
            status == "Amount differs"
            and references[bank_id] <= 1
            and occurrences[day, amount, norm(name)] == 1
            and abs((date.fromisoformat(target["date"]) - day).days) <= 3
            and not protected(target)
            and amount * target["amount"] > 0
        ):
            kind = "correction"
            payload.update(target=target["id"], before=target["amount"])
        label = f"{day} · {name} · {amount / 100:,.2f} · {status}"
        if target:
            label += f" · Actual {target['amount'] / 100:,.2f}"
        payload["label"] = label
        yield (
            digest(
                str(
                    (
                        account,
                        line,
                        target and target.get("id"),
                        target and target["amount"],
                    )
                )
            ),
            kind,
            payload,
        )
    if complete:
        start, end = complete
        for x in ledger:
            if (
                start <= x["date"] <= end
                and x.get("id") not in seen
                and not x.get("is_child")
                and not x.get("tombstone")
            ):
                yield (
                    digest(str((account, x["id"], start, end))),
                    "investigate",
                    dict(
                        label=f"{x['date']} · {x.get('imported_payee') or 'Actual transaction'} · {x['amount'] / 100:,.2f} · Not matched in statement"
                    ),
                )
