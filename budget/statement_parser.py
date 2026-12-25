"""Bank export formats and statement dates."""

import csv
import io
import re
from datetime import date, datetime
from decimal import Decimal
from html import unescape
from typing import NamedTuple

from .rules import norm

WINDOW_DAYS = 3


class Line(NamedTuple):
    date: date
    amount: int
    name: str
    bank_id: str
    posted: date | None = None

    def window(self):
        return {
            anchor.toordinal() + delta
            for anchor in (self.date, self.posted)
            if anchor
            for delta in range(-WINDOW_DAYS, WINDOW_DAYS + 1)
        }

    def near(self, other):
        return abs((self.date - other).days) <= WINDOW_DAYS or (
            self.posted is not None and abs((self.posted - other).days) <= WINDOW_DAYS
        )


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


class StatementError(ValueError):
    """Safe to display. Never include uploaded values."""


# Match column roles independently of their order, the bank and extra columns.
COLUMNS = {
    "date": (
        "Transaction Date",
        "Trans Date",
        "Txn Date",
        "Purchase Date",
        "Date",
    ),
    "posted": (
        "Posted Date",
        "Post Date",
        "Posting Date",
        "Booking Date",
    ),
    "description": (
        "Description",
        "Transaction Description",
        "Payee",
        "Merchant",
        "Merchant Name",
        "Narrative",
        "Details",
        "Memo",
    ),
    "amount": (
        "Amount",
        "Transaction Amount",
        "Signed Amount",
        "Net Amount",
        "Amount USD",
    ),
    "debit": (
        "Debit",
        "Debits",
        "Debit Amount",
        "Withdrawal",
        "Withdrawals",
        "Money Out",
        "Outflow",
    ),
    "credit": (
        "Credit",
        "Credits",
        "Credit Amount",
        "Deposit",
        "Deposits",
        "Money In",
        "Inflow",
    ),
}


def header_key(text):
    return re.sub(r"[^a-z0-9]", "", text.casefold())


class ColumnChoice(StatementError):
    def __init__(self, headers, selected):
        super().__init__("Choose the CSV columns and compare again.")
        self.headers = headers
        self.selected = selected


def resolve_columns(headers, mapping):
    keys = [header_key(h) for h in headers]
    if not 3 <= len(keys) <= 128 or any(len(h) > 180 for h in headers):
        raise StatementError(
            "Check the CSV header. Use 3 to 128 columns separated by commas, tabs, semicolons or pipes."
        )
    selected = {}
    ambiguous = False
    for role, aliases in COLUMNS.items():
        indices = [
            i
            for alias in aliases
            for i, key in enumerate(keys)
            if key == header_key(alias)
        ]
        if indices:
            selected[role] = indices[0]
            if keys.count(keys[indices[0]]) > 1 or (
                role in ("amount", "debit", "credit") and len(indices) > 1
            ):
                ambiguous = True
    if mapping:
        selected = {k: int(v) for k, v in mapping.items() if k in COLUMNS and v != ""}
        if any(not 0 <= i < len(headers) for i in selected.values()):
            raise StatementError("Choose valid CSV columns.")
    if "date" not in selected and "posted" in selected:
        selected["date"] = selected.pop("posted")
    valid = (set(selected) - {"posted"}) in (
        {"date", "description", "amount"},
        {"date", "description", "debit", "credit"},
    )
    if (mapping is None and (ambiguous or not valid)) or mapping == {}:
        raise ColumnChoice(headers, selected)
    if not valid or len(set(selected.values())) != len(selected):
        raise StatementError(
            "Choose different columns for date, description and either Amount or both Debit and Credit."
        )
    if keys.count("fitid") > 1:
        raise StatementError("CSV has duplicate FITID columns.")
    if "fitid" in keys and keys.index("fitid") not in selected.values():
        selected["fitid"] = keys.index("fitid")
    return selected


def csv_lines(text, mapping):
    first = text.lstrip("\r\n").partition("\n")[0]
    delimiter = max(
        ",;\t|", key=lambda c: len(next(csv.reader([first], delimiter=c), []))
    )
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    try:
        headers = next((r for r in reader if r), [])
        columns = resolve_columns(headers, mapping)
        split = "amount" not in columns
        reverse = mapping and mapping.get("reverse") == "yes"
        if split and reverse:
            raise StatementError(
                "Use the spending sign option only with a single Amount column."
            )
        count = 0
        for fields in reader:
            if not fields:
                continue
            count += 1
            if count > 3000:
                raise StatementError(
                    "Choose a statement with at most 3,000 transactions."
                )
            location = f"CSV row {reader.line_num}"
            if len(fields) != len(headers):
                raise StatementError(f"{location} has the wrong number of columns.")
            row = {role: fields[i].strip() for role, i in columns.items()}
            name = row["description"]
            if not norm(name) or len(name) > 250:
                raise StatementError(
                    f"{location} needs a description of up to 250 characters."
                )
            try:
                posted = day(row["posted"]) if row.get("posted") else None
                when = day(row["date"]) if row["date"] else posted
                if not when:
                    raise ValueError
            except ValueError as exc:
                raise StatementError(
                    f"{location} needs a date in YYYY-MM-DD or MM/DD/YYYY format."
                ) from exc
            try:
                if split:
                    debit, credit = (
                        cents(row[k]) if row[k] else 0 for k in ("debit", "credit")
                    )
                    if min(debit, credit) < 0 or bool(debit) == bool(credit):
                        raise ValueError
                    amount = credit - debit
                else:
                    amount = cents(row["amount"]) * (-1 if reverse else 1)
            except ValueError as exc:
                hint = (
                    "one positive value in either Debit or Credit"
                    if split
                    else "a signed Amount"
                )
                raise StatementError(
                    f"{location} needs {hint} with at most two decimal places."
                ) from exc
            yield Line(when, amount, name, row.get("fitid", ""), posted)
    except csv.Error as exc:
        raise StatementError(f"Check CSV quoting near row {reader.line_num}.") from exc


def parse(filename, data, mapping=None):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise StatementError("Save the statement as UTF-8 and try again.") from exc
    result = []
    if filename.lower().endswith(".csv"):
        result = list(csv_lines(text, mapping))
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
            posted = day(fields["DTPOSTED"][:8])
            result.append(
                Line(
                    day((fields.get("DTUSER") or fields["DTPOSTED"])[:8]),
                    cents(fields["TRNAMT"]),
                    fields.get("NAME") or fields["MEMO"],
                    fields["FITID"],
                    posted,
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
