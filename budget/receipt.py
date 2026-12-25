"""Receipt decisions. Only normalized fingerprints and category totals survive approval."""

import hmac
import json
import re
import time
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .log import log, ref
from .reconciliation import checks, tax_groups
from .rules import ZONE, protected
from .store import trim_learning

Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)]
Cents = Annotated[int, Field(ge=-100_000_000, le=100_000_000)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Item(Record):
    name: Text
    cents: Cents
    category: Text = ""
    taxable: bool | None = None
    confidence: Literal["high", "medium", "low"] = "low"
    page: int = Field(default=1, ge=1, le=5)
    universal: bool = False
    quantity: float | None = Field(default=None, gt=0, le=1000000)
    unit_cents: Cents | None = None
    tax_code: Text | None = None


class Adjustment(Record):
    rate: float | None = Field(default=None, gt=0, le=100)
    tax_code: Text | None = None
    kind: Literal["discount", "tax", "tip", "fee", "membership", "payment", "other"]
    cents: Cents
    category: Text = ""
    item: int | None = Field(default=None, ge=0, lt=100)


class Draft(Record):
    merchant: Text = ""
    date: Text = ""
    number: Text = ""
    subtotal: Cents | None = None
    total: Cents = 0
    currency: Text = "USD"
    items: list[Item] = Field(default_factory=list, max_length=100)
    adjustments: list[Adjustment] = Field(default_factory=list, max_length=30)


class Search(Record):
    merchant: Text = ""
    date: Text = ""
    account: Text = ""
    amount: Cents = 0
    automatic: bool = False


class Target(Record):
    id: Text
    account: Text
    date: Text
    version: Text


class Proposal(Record):
    target: Target
    draft: Draft
    notes: Literal["minimal", "summary", "detailed"] = "minimal"
    overlap_checked: bool = False
    revision: bool = False
    distinct_purchase: bool = False
    fingerprint: Text = ""
    proof: Text = ""


def fingerprint(s, *parts):
    return hmac.digest(
        s.key,
        json.dumps(
            ["receipts-v1", *parts], sort_keys=True, ensure_ascii=False
        ).encode(),
        "sha256",
    ).hex()


def norm(value):
    return " ".join(re.findall(r"\w+", (value or "").casefold()))


def require(test, message, status=422):
    if not test:
        raise HTTPException(status, message)


def references(s, op):
    keys = ["categories"]
    if op in ("search", "preview", "approve"):
        keys.append("accounts")
    if op == "search":
        keys.append("payees")
    return {
        k: {
            a["id"]: a.get("name") or a["id"]
            for a in s.api.actual("/" + k)
            if not (
                a.get("hidden")
                or a.get("closed")
                or a.get("offbudget")
                or a.get("is_income")
                or a.get("transfer_acct")
            )
        }
        for k in keys
    }


def today():
    return datetime.now(ZONE).date()


def usable(x):
    return x.get("cleared") is True and x.get("amount", 0) < 0 and not protected(x)


def search(s, q, refs):
    end = today()
    start = end - timedelta(days=365)
    when = date.fromisoformat(q.date) if q.date else None
    if when:
        delta = timedelta(days=7 if q.automatic else 0)
        start, end = max(start, when - delta), min(end, when + delta)
    elif not q.merchant and not q.amount:
        start = end - timedelta(days=30)
    if start > end:
        return []
    merchant = norm(q.merchant)
    history = (
        {
            x["account"]
            for x in s.store.run(
                "select distinct account from receipt_audit a where merchant=? and id=(select max(id) from receipt_audit where target=a.target)",
                (fingerprint(s, "merchant", merchant),),
            )
        }
        if merchant
        else set()
    )
    candidates = []
    for aid, label in refs["accounts"].items():
        if not q.automatic and q.account and aid != q.account:
            continue
        for x in s.api.lookup(aid, start.isoformat(), end.isoformat()):
            if (
                not usable(x)
                or x.get("account") != aid
                or not start.isoformat() <= x["date"] <= end.isoformat()
            ):
                continue
            amount = -x["amount"]
            name = (
                refs["payees"].get(x.get("payee"))
                or x.get("imported_payee")
                or "Unknown"
            )
            names = [norm(name), norm(x.get("imported_payee"))]
            similarity = (
                max(
                    (1 if merchant in n else SequenceMatcher(None, merchant, n).ratio())
                    for n in names
                )
                if merchant
                else 0
            )
            exact = amount == q.amount
            if q.automatic:
                if not exact and similarity < 0.55:
                    continue
            elif (q.amount and not exact) or (merchant and similarity < 1):
                continue
            distance = abs((date.fromisoformat(x["date"]) - when).days) if when else 8
            score = round(
                40 * exact
                + 25 * similarity
                + 20 * max(0, 1 - distance / 8)
                + 10 * (aid == q.account)
                + 5 * (aid in history)
            )
            candidates.append(
                dict(
                    id=x["id"],
                    account=aid,
                    accountName=label,
                    merchant=name,
                    amount=amount,
                    date=x["date"],
                    category=refs["categories"].get(x.get("category"), "Uncategorized"),
                    version=fingerprint(s, "target", x),
                    score=score,
                    exact=exact,
                )
            )
    return sorted(
        candidates,
        key=lambda a: (a["score"] if q.automatic else 0, a["date"]),
        reverse=True,
    )[:60]


def allocate(amount, weights):
    """Largest remainder, stable in receipt order, including negative discounts."""
    total = sum(weights)
    require(total > 0, "Choose a category for this adjustment.")
    parts = [divmod(abs(amount) * w, total) for w in weights]
    extra = abs(amount) - sum(n for n, _ in parts)
    winners = set(sorted(range(len(parts)), key=lambda i: -parts[i][1])[:extra])
    return [
        (n + (i in winners)) * (-1 if amount < 0 else 1)
        for i, (n, _) in enumerate(parts)
    ]


def allocation_order(a):
    # Apply targeted discounts before basket discounts. Tender comes last.
    priority = ("discount", "tax", "fee", "membership", "tip", "other", "payment")
    return (priority.index(a.kind), a.item is None, a.item or 0, a.category, a.cents)


def allocate_adjustments(d, values, breakdown, extras, cats):
    tax_base = None
    for index, a in sorted(
        enumerate(d.adjustments), key=lambda pair: allocation_order(pair[1])
    ):
        if a.kind == "tax" and tax_base is None:
            tax_base = values.copy()
            scopes = tax_groups(d, tax_base)
        require(
            a.cents and not (a.category and a.item is not None),
            "Choose one allocation per adjustment.",
        )
        if a.kind in ("payment", "discount"):
            require(a.cents < 0, "Discounts and other payments must be negative.")
        if a.item is not None:
            require(a.item < len(values), "Choose an existing item.")
            values[a.item] += a.cents
            breakdown[a.item]["adjustments"][a.kind] += a.cents
        elif a.category:
            require(a.category in cats, "Choose a visible category.")
            extras[a.category] += a.cents
        else:
            require(
                a.kind not in ("membership", "other"),
                "Choose a category for fees or corrections.",
            )
            if a.kind == "tax":
                scope = scopes.get(index)
                weights = [
                    max(0, v)
                    if d.items[n].taxable is not False and (scope is None or n in scope)
                    else 0
                    for n, v in enumerate(tax_base)
                ]
                if scope is None:
                    for detail, weight in zip(breakdown, weights, strict=True):
                        if weight:
                            detail["estimated"] = True
            else:
                weights = [max(0, v) for v in values]
            for n, part in enumerate(allocate(a.cents, weights)):
                values[n] += part
                breakdown[n]["adjustments"][a.kind] += part


def calculate(d, cats, notes, *, draft=False):
    require(d.currency.upper() == "USD", "Only USD receipts are supported.")
    require(d.items, "Enter receipt items.")
    if not draft:
        require(
            norm(d.merchant) and d.total > 0, "Enter the merchant and receipt total."
        )
        date.fromisoformat(d.date)
        if issues := checks(d):
            require(False, issues[0]["message"])
    values = []
    breakdown = [dict(price=i.cents, adjustments=defaultdict(int)) for i in d.items]
    groups = defaultdict(list)
    extras = defaultdict(int)
    complete = True
    for i in d.items:
        complete = complete and bool(norm(i.name)) and i.category in cats
        require(
            i.cents and (draft or complete),
            "Check item amounts, descriptions and categories.",
        )
        values.append(i.cents)
        groups[i.category].append(i)
    allocate_adjustments(d, values, breakdown, extras, cats)
    paid = d.total + sum(a.cents for a in d.adjustments if a.kind == "payment")
    for i, v, detail in zip(d.items, values, breakdown, strict=True):
        detail["total"] = v
        require(
            i.cents * v >= 0,
            "An adjustment reverses an item. Enter a return separately.",
        )
        extras[i.category] += v
    if not (complete and paid > 0 and sum(extras.values()) == paid):
        if draft:
            return [], paid, breakdown
        raise HTTPException(
            422, "Items and adjustments must balance to the receipt total."
        )
    result = []
    for cat, value in extras.items():
        require(
            value >= 0 or any(i.cents < 0 for i in groups[cat]),
            "An adjustment creates a credit without a return.",
        )
        if not value:
            continue
        line = dict(category=cat, amount=-value)
        if notes != "minimal":
            line["notes"] = ", ".join(
                i.name + (f" ({i.cents / 100:.2f})" if notes == "detailed" else "")
                for i in groups[cat]
            )
        result.append(line)
    return result, paid, breakdown


def product(s, merchant, name):
    return fingerprint(s, "product", norm(merchant), norm(name))


def overlaps(items):
    seen = {}
    warnings = []
    for n, i in enumerate(items):
        k = (norm(i.name), i.cents)
        if k in seen and seen[k] != i.page:
            warnings.append(n)
        seen[k] = i.page
    return warnings


# Match complete, normalized product names. A familiar substring in a store
# code or a bundle is not a reliable indication of a transferable category.
COMMON_PRODUCT = re.compile(
    r"(?:(?:ORGANIC|FRESH|WHOLE|SKIM|UNSALTED|SALTED|LARGE|BROWN|WHITE|PLAIN|"
    r"GREEK|GROUND|LIQUID|LACTOSE FREE|ALMOND|OAT|SOY|SLICED|FROZEN|DRIED) )*"
    r"(?:MILK|EGGS?|BREAD|BUTTER|CHEESE|YOGURT|RICE|PASTA|FLOUR|SUGAR|SALT|"
    r"COFFEE|TEA|OLIVE OIL|BANANAS?|APPLES?|ORANGES?|POTATOES|TOMATOES|"
    r"CARROTS|ONIONS|SPINACH|LETTUCE|BROCCOLI|CHICKEN BREAST|BEEF|SALMON|"
    r"TOOTHPASTE|TOOTHBRUSH|SHAMPOO|CONDITIONER|HAND SOAP|DISH SOAP|"
    r"LAUNDRY DETERGENT|PAPER TOWELS|TOILET PAPER|TRASH BAGS|DIAPERS|DOG FOOD|CAT FOOD)"
)


def learning_choices(s, d):
    """Read-only defaults for the form. Only the final checkbox affects learn()."""
    keys = [(product(s, d.merchant, i.name), product(s, "", i.name)) for i in d.items]
    known = category_cache(s, keys)
    choices = defaultdict(set)
    for item, (_, shared) in zip(d.items, keys, strict=True):
        choices[shared].add(item.category)
    result = []
    for item, (local, shared) in zip(d.items, keys, strict=True):
        name = norm(item.name)
        enabled = False
        if not norm(d.merchant) or not name or not item.category:
            reason = "Enter the merchant, item and category first."
        elif item.cents <= 0:
            reason = "Keep returns specific to this store."
        elif (
            len(
                choices[shared]
                | {known[key]["category"] for key in (local, shared) if key in known}
            )
            > 1
        ):
            reason = "Category choices differ for this name."
        elif local != shared and local in known and not known[local]["shared"]:
            reason = "Previously learned for this store only."
        elif shared in known:
            enabled = True
            reason = "Previously shared with this category."
        elif COMMON_PRODUCT.fullmatch(name.upper()):
            enabled = True
            reason = "Recognizable product name."
        else:
            reason = "This name may be specific to this store."
        match = known.get(local) or known.get(shared)
        result.append(
            dict(
                enabled=enabled,
                reason=reason,
                category=match["category"] if match else "",
            )
        )
    return result


def category_cache(s, products):
    keys = {key for row in products for key in row}
    return {
        r["product"]: r
        for r in s.store.run(
            "select * from receipt_learning where product in (select value from json_each(?))",
            (json.dumps(sorted(keys)),),
        )
    }


def suggest(s, d, cats):
    merchants = (d.merchant, "") if norm(d.merchant) else ("",)
    products = [tuple(product(s, m, i.name) for m in merchants) for i in d.items]
    known = category_cache(s, products)
    for i, row in zip(d.items, products, strict=True):
        if i.category not in cats or i.confidence == "low":
            i.category = ""
            i.confidence = "low"
        for key in row:
            record = known.get(key)
            if record and record["category"] in cats:
                i.category = record["category"]
                i.confidence = "high" if record["streak"] >= 3 else "medium"
                break


def learn(db, s, d, *, revision=False):
    """Keep a bounded category cache with no purchase references."""
    require(norm(d.merchant), "Check the merchant name.")
    choices = defaultdict(set)
    share = {}
    for i in d.items:
        key = product(s, d.merchant, i.name)
        choices[key].add(i.category)
        share[key] = share.get(key, True) and i.universal
    for i in d.items:
        local = product(s, d.merchant, i.name)
        if share[local]:
            choices[product(s, "", i.name)].update(choices[local])
    for key, cats in choices.items():
        if len(cats) != 1:
            db.execute("delete from receipt_learning where product=?", (key,))
            continue
        db.execute(
            """insert into receipt_learning(product,category,streak,uses,shared) values(?,?,1,1,?)
            on conflict(product) do update set
            streak=case when category=excluded.category then min(3,streak+?) else 1 end,
            uses=min(1000000,uses+?), category=excluded.category,shared=excluded.shared""",
            (key, next(iter(cats)), share.get(key, False), not revision, not revision),
        )
    trim_learning(db)


def plan(s, p, refs, session):
    d, t = p.draft, p.target
    require(t.account in refs["accounts"], "Select an open budget account.")
    when = date.fromisoformat(t.date)
    require(
        0 <= (today() - when).days <= 365, "Select a transaction within the last year."
    )
    matches = [
        x
        for x in s.api.lookup(t.account, t.date, t.date)
        if x.get("id") == t.id
        and x.get("account") == t.account
        and x.get("date") == t.date
    ]
    require(
        len(matches) == 1 and usable(matches[0]),
        "Transaction missing, uncleared, protected or already split.",
        409,
    )
    x = matches[0]
    require(
        fingerprint(s, "target", x) == t.version,
        "Transaction changed. Search again.",
        409,
    )
    # Only fall back after verifying the selected ledger row and its version.
    if not d.date:
        d.date = x["date"]
    lines, paid, breakdown = calculate(d, refs["categories"], p.notes)
    require(
        paid == -x["amount"],
        "The amount must match the posted charge. Explain any difference first.",
    )
    require(
        p.overlap_checked or not overlaps(d.items),
        "Check repeated items across pages before proceeding.",
    )
    merchant = norm(d.merchant)
    basket = fingerprint(
        s,
        "content",
        merchant,
        d.date,
        d.total,
        sorted((norm(i.name), i.cents) for i in d.items),
    )
    numbered = bool(norm(d.number))
    matches_sql = "select target,numbered from receipt_basket where content=? and target<>? order by target"
    similar = s.store.run(matches_sql, (basket, t.id))
    require(
        not similar or (numbered and all(r["numbered"] for r in similar)),
        "Matching basket. Both purchases need distinct receipt numbers.",
        409,
    )
    # Recognize pre-upgrade content fingerprints conservatively.
    keys = []
    if s.store.run(
        "select 1 from receipt_seen where fingerprint=? and target<>?", (basket, t.id)
    ):
        raise HTTPException(409, "This basket matches an earlier receipt.")
    if norm(d.number):
        keys.append(fingerprint(s, "number", merchant, norm(d.number)))
    if p.fingerprint:
        require(
            session["image"] == p.fingerprint,
            "Receipt image changed. Process the pages again.",
            409,
        )
        keys.append(p.fingerprint)
    previous = s.store.run(
        "select * from receipt_audit where target=? order by id desc limit 1", (t.id,)
    )
    for key in keys:
        require(
            not s.store.run(
                "select 1 from receipt_seen where fingerprint=? and target<>?",
                (key, t.id),
            ),
            "Receipt matches a previous transaction. Verify the source.",
            409,
        )
    if previous:
        require(
            previous[0]["version"] == t.version,
            "Previously reviewed transaction changed. Revision blocked.",
            409,
        )
    kind = (
        "split"
        if len(lines) > 1
        else "recategorize"
        if x.get("category") != lines[0]["category"]
        else "notes"
        if p.notes != "minimal"
        else "confirm"
    )
    summary = dict(
        operation=kind,
        similar=bool(similar),
        lines=lines,
        previous=json.loads(previous[0]["totals"]) if previous else None,
    )
    proof = fingerprint(
        s,
        "preview",
        session["id"],
        p.model_dump(exclude={"proof", "revision", "distinct_purchase"}),
        summary,
        similar,
        previous[0]["id"] if previous else None,
    )
    if not p.proof:
        return dict(**summary, proof=proof, breakdown=breakdown)
    require(
        p.proof.isascii() and hmac.compare_digest(proof, p.proof),
        "Preview changed. Review it again.",
        409,
    )
    require(
        not previous or p.revision, "Confirm revision of the existing simulation.", 409
    )
    require(
        not similar or p.distinct_purchase, "Confirm these are separate purchases.", 409
    )
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        require(
            [dict(r) for r in db.execute(matches_sql, (basket, t.id))] == similar,
            "Basket matches changed. Preview again.",
            409,
        )
        db.execute(
            "insert or replace into receipt_basket values(?,?,?)",
            (t.id, basket, numbered),
        )
        finish(db, session["id"])
        last = db.execute(
            "select max(id) from receipt_audit where target=?", (t.id,)
        ).fetchone()[0]
        require(
            last == (previous[0]["id"] if previous else None),
            "Review changed. Preview again.",
            409,
        )
        db.execute("delete from receipt_seen where target=?", (t.id,))
        for key in keys:
            db.execute("insert or ignore into receipt_seen values(?,?)", (key, t.id))
            require(
                db.execute(
                    "select target from receipt_seen where fingerprint=?", (key,)
                ).fetchone()[0]
                == t.id,
                "Receipt already used.",
                409,
            )
        totals = json.dumps([{k: r[k] for k in ("category", "amount")} for r in lines])
        db.execute(
            "insert into receipt_audit(target,version,merchant,account,totals,stamp,operation) values(?,?,?,?,?,?,?)",
            (
                t.id,
                t.version,
                fingerprint(s, "merchant", merchant),
                t.account,
                totals,
                time.time(),
                kind,
            ),
        )
        learn(db, s, d, revision=bool(previous))
    log(
        "receipt_simulated", target_ref=ref(t.id), operation=kind, categories=len(lines)
    )
    return {"saved": True}


def finish(db, sid):
    now = time.time()
    require(
        db.execute(
            "delete from receipt_session where id=? and expires>? and started+3600>?",
            (sid, now, now),
        ).rowcount,
        "Session expired.",
        410,
    )
