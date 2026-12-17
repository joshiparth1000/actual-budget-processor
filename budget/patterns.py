"""Parse bank evidence only. Never infer category, approval, or review policy."""

import hashlib
import re
from datetime import datetime
from decimal import Decimal
from email.utils import parseaddr
from html.parser import HTMLParser

from .integrations.litellm import CONTRACT

BANKS = {
    re.search(r"from:\(?([^ )]+)", q)[1]: name
    for q, name in zip(
        CONTRACT["queries"], ("wells", "citi", "chase", "capital"), strict=True
    )
}
SUBJECTS = {
    "wells": {
        "summary": "Your account update is here",
        "payroll": "You just got paid",
        "sent": "You sent money with Zelle",
        "received": "You received money with Zelle",
        "mobile": "We've got your mobile deposit",
    },
    "capital": {
        "purchase": "A new transaction was charged to your account",
        "credit": "You have a credit from ",
    },
    "chase": {"purchase": "You made a $", "credit": "You have a $"},
    "citi": {"purchase": "A $"},
}
USD = r"\$((?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2})(?!\d)"
DAY = r"(\w+\.? \d{1,2}, \d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d\d-\d\d)"
LABELS = (
    "Amount",
    "Transaction amount",
    "Purchase amount",
    "Credit amount",
    "Total",
    "Date",
    "Transaction date",
    "Purchase date",
    "Posted date",
    "Merchant",
    "Merchant name",
    "Payee",
    "Description",
    "Location",
    "Account",
    "Card ending in",
    "Ending in",
    "Account ending in",
    "Card",
    "Time",
    "Balance",
    "Reference",
    "Confirmation",
    "Deposits",
    "Withdrawals",
    "Available",
    "Deposited by",
    "As of",
    "Deposit credit date",
)
LABEL = re.compile(
    r"\b(?:" + "|".join(map(re.escape, sorted(LABELS, key=len, reverse=True))) + r")\b",
    re.I,
)
PROPOSAL = {
    "amount": [
        "Amount",
        "Transaction amount",
        "Purchase amount",
        "Credit amount",
        "Total",
    ],
    "date": ["Date", "Transaction date", "Purchase date", "Posted date"],
    "merchant": ["Merchant", "Merchant name", "Payee", "Description", "Location"],
    "suffix": ["Account", "Card ending in", "Ending in", "Account ending in", "Card"],
    "direction": ["purchase", "credit"],
}


class Visible(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = False
        self.words = []
        self.tags = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip = True
        if tag in ("table", "th", "td", "tr"):
            self.tags.append(tag)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.skip = False

    def handle_data(self, data):
        if not self.skip:
            self.words.append(data)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def identify(mail):
    bank = BANKS.get(parseaddr(mail.get("sender", ""))[1].lower())
    if not bank:
        return
    subject = mail["subject"].strip()
    kind = next(
        (k for k, v in SUBJECTS[bank].items() if subject.lower().startswith(v.lower())),
        "unknown",
    )
    parser = Visible()
    parser.feed(mail.get("html") or "")
    plain = mail.get("text") or ""
    body = " ".join(parser.words) if bank == "citi" or not plain else plain
    if not body.strip():
        body = plain
    body = " ".join(re.sub(r"&zwnj;|[\u200b-\u200f\ufeff\u00ad]", " ", body).split())
    shape = (
        kind
        if kind != "unknown"
        else re.sub(r"[^a-z ]+", " ", subject.lower())
        .split(" at ")[0]
        .split(" with ")[0][:60]
        .strip()
    )
    labels = "|".join(LABEL.findall(body)[:80]).lower()
    key = digest(f"v1/{bank}/{shape}/{labels}/{parser.tags[:120]}")
    return bank, kind, key, body


def day(value):
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.replace(".", ""), fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError("date")


def one(pattern, text):
    hits = list(re.finditer(pattern, text, re.I))
    if len(hits) != 1:
        raise ValueError("missing or ambiguous field")
    return hits[0].groups()


def candidate(suffix, date, merchant, amount, sign, reference=None):
    cents = int(Decimal(amount.replace(",", "")) * 100)
    if not cents or not merchant.strip():
        raise ValueError("empty candidate")
    return dict(
        suffix=suffix,
        date=day(date),
        merchant=merchant.strip(),
        amount_cents=sign * cents,
        bank_reference=reference.upper() if reference else None,
    )


def learned(text, rule):
    if (
        not isinstance(rule, dict)
        or rule.keys() != PROPOSAL.keys()
        or any(rule[k] not in options for k, options in PROPOSAL.items())
    ):
        raise ValueError("invalid rule")

    def field(name, pattern):
        anchor = r"\b" + re.escape(rule[name]) + r"\b\s*:?\s*"
        one(anchor, text)
        return one(anchor + pattern, text)[0]

    sign = 1 if rule["direction"] == "credit" else -1
    if bool(re.search(r"\b(credit(?:ed)?|refund(?:ed)?)\b(?! card)", text, re.I)) != (
        sign == 1
    ) or not re.search(r"\b(purchase|transaction|charged|credit|refund)\b", text, re.I):
        raise ValueError("direction")
    return [
        candidate(
            field("suffix", r"[.*x ]*(\d{4})\b"),
            field("date", DAY),
            field("merchant", r"(.{1,150}?)(?= " + LABEL.pattern + r"|$)"),
            field("amount", USD),
            sign,
        )
    ]


def parse(bank, kind, t, stamp):
    sign = 1 if kind in ("credit", "received", "payroll", "mobile") else -1
    reference = None
    if bank == "capital" and kind == "purchase":
        suffix, date, merchant, amount = one(
            r"ending in (\d{4}) .*?on "
            + DAY
            + r", at (.{1,180}?), a pending authorization or purchase in the amount of "
            + USD,
            t,
        )
    elif bank == "capital" and kind == "credit":
        suffix, merchant, amount, date = one(
            r"Card\.{3}(\d{4}) Your credit has posted Hi there, (.{1,180}?) recently credited your account for "
            + USD
            + " on "
            + DAY,
            t,
        )
    elif bank == "chase" and kind in ("purchase", "credit"):
        label = "Credit Amount" if kind == "credit" else "Amount"
        suffix, date, merchant, amount = one(
            r"Account [^(]{1,90}\(\.\.\.(\d{4})\) Date "
            + DAY
            + r" at [^ ]+ [AP]M ET Merchant (.{1,180}?) "
            + label
            + " "
            + USD,
            t,
        )
    elif bank == "citi" and kind == "purchase":
        amount, suffix, merchant, date = one(
            "Amount: "
            + USD
            + r" Card Ending In (\d{4}) Merchant (.{1,180}?) Date "
            + DAY
            + " Time ",
            t,
        )
    elif bank != "wells":
        raise ValueError("unknown")
    elif kind == "payroll":
        suffix, amount, merchant = one(
            r"account \.\.\.(\d{4}) .*?Deposit amount: "
            + USD
            + r" Deposited by: (.{1,250}?) Available balance:",
            t,
        )
        date = stamp[:10]
    elif kind == "sent":
        amount, merchant, date, suffix, reference = one(
            "You sent "
            + USD
            + r" to (.{1,150}?) Date: "
            + DAY
            + r" From account: \.\.\.(\d{4}) Confirmation: ([\w-]+)",
            t,
        )
    elif kind == "received":
        merchant, amount, date, reference = one(
            r"Wells Fargo Alert (?:\d+ )?(.{1,150}?) sent you "
            + USD
            + " Date: "
            + DAY
            + r" Confirmation: ([\w-]+)",
            t,
        )
        suffix = None
    elif kind == "mobile":
        suffix, amount, date, reference = one(
            r"To: \.\.\.(\d{4}) Amount: "
            + USD
            + " Deposit credit date: "
            + DAY
            + r" Available: .{1,250}? Confirmation code: ([\w-]+)",
            t,
        )
        merchant = "Mobile deposit"
    elif kind == "summary":
        suffix, block, date = one(r"account \.\.\.(\d{4}) (.{1,5000}?) As of " + DAY, t)
        sections = re.split(r"\b(Deposits|Withdrawals)\b", block)
        rows = []
        for title, section in zip(sections[1::2], sections[2::2], strict=True):
            start = 0
            for m in re.finditer(USD, section):
                rows.append(
                    candidate(
                        suffix,
                        date,
                        section[start : m.start()],
                        m[1],
                        1 if title == "Deposits" else -1,
                    )
                )
                start = m.end()
            if not start or section[start:].strip():
                raise ValueError("unparsed section")
        if not rows or len(rows) != block.count("$"):
            raise ValueError("partial summary")
        return rows
    else:
        raise ValueError("unknown")
    return [candidate(suffix, date, merchant, amount, sign, reference)]
