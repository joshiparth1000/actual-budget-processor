"""Transient receipt arithmetic. No merchant rules or database access."""

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations, product
from math import prod


def rounded(value):
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def quantity_notes(d):
    """The extended line amount always controls the split."""
    for n, i in enumerate(d.items):
        if i.quantity is not None and i.unit_cents is not None:
            expected = rounded(Decimal(str(i.quantity)) * i.unit_cents)
            if expected != i.cents:
                yield (
                    n,
                    f"{i.quantity:g} × ${i.unit_cents / 100:.2f} suggests ${expected / 100:.2f}. Using the entered amount of ${i.cents / 100:.2f}.",
                )


def checks(d, *, include_total=False):
    issues = []
    items = sum(i.cents for i in d.items)
    discounts = sum(a.cents for a in d.adjustments if a.kind == "discount")
    if d.subtotal is not None and d.subtotal not in (items, items + discounts):
        issues.append(
            dict(
                message=f"Items add to ${items / 100:.2f}. Printed subtotal ${d.subtotal / 100:.2f}. Check prices and discounts."
            )
        )
    total = items + sum(a.cents for a in d.adjustments if a.kind != "payment")
    if include_total and d.total and total != d.total:
        issues.append(
            dict(
                message=f"Items and adjustments are ${abs(d.total - total) / 100:.2f} {'short' if total < d.total else 'over'}. Check against the receipt."
            )
        )
    return issues


def tax_groups(d, base):
    """Use printed groups or a unique rate match. Ambiguous scopes stay proportional."""
    groups = defaultdict(set)
    for n, i in enumerate(d.items):
        if base[n] > 0 and i.taxable is not False:
            groups[i.tax_code or n].add(n)
    scopes = {}
    candidates = {}
    for k, a in sorted(enumerate(d.adjustments), key=lambda pair: not pair[1].tax_code):
        if a.kind != "tax" or a.category or a.item is not None:
            continue
        rate = Decimal(str(a.rate)) / 100 if a.rate else None
        if a.tax_code:
            scope = groups.get(a.tax_code)
            if scope and (
                not rate or rounded(sum(base[n] for n in scope) * rate) == a.cents
            ):
                scopes[k] = scope
        elif rate and len(groups) <= 10:
            matches = []
            for size in range(1, len(groups) + 1):
                for subset in combinations(groups.values(), size):
                    scope = set.union(*subset)
                    if rounded(sum(base[n] for n in scope) * rate) == a.cents:
                        matches.append(scope)
                if len(matches) > 128:
                    return scopes
            if matches:
                candidates[k] = matches
    # Several rounded tax amounts can match individually. Require a unique
    # disjoint assignment across rates and bound work for large baskets.
    if not candidates or prod(map(len, candidates.values())) > 4096:
        return scopes
    reserved = set().union(*scopes.values())
    solution = None
    for assignment in product(*candidates.values()):
        used = reserved.copy()
        for group in assignment:
            if group & used:
                break
            used.update(group)
        else:
            if solution is not None:
                return scopes
            solution = dict(zip(candidates, assignment, strict=True))
    return scopes | (solution or {})
