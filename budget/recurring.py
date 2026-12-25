"""Generate schedule proposals from posted transactions and monitor native schedules."""

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import median

from .log import log, ref
from .patterns import digest
from .rules import ZONE, shift


def advance(day, frequency, interval=1, anchor=None):
    if frequency == "weekly":
        return day + timedelta(days=7 * interval)
    if frequency == "daily":
        return day + timedelta(days=interval)
    if frequency not in ("monthly", "yearly"):
        raise ValueError("Unknown frequency")
    y, m = divmod(
        day.year * 12 + day.month - 1 + interval * (12 if frequency == "yearly" else 1),
        12,
    )
    return date(y, m + 1, min(anchor or day.day, calendar.monthrange(y, m + 1)[1]))


def cadence(rows):
    days = sorted({date.fromisoformat(r["date"]) for r in rows})
    if len(days) < 3 or len(days) != len(rows):
        return
    for frequency, interval, tolerance in [
        ("weekly", 1, 1),
        ("weekly", 2, 2),
        ("monthly", 1, 3),
    ]:
        if all(
            abs((advance(a, frequency, interval) - b).days) <= tolerance
            for a, b in zip(days[:-1], days[1:], strict=True)
        ):
            return (
                frequency,
                interval,
                advance(
                    days[-1], frequency, interval, round(median(d.day for d in days))
                ),
            )


def amount_range(schedule):
    value = schedule.get("amount")
    if isinstance(value, dict):
        return sorted((value["num1"], value["num2"]))
    return (value, value)


def overlaps(a, b):
    if a.get("account") != b.get("account") or a.get("payee") != b.get("payee"):
        return False
    lo, hi = amount_range(a)
    left, right = amount_range(b)
    return None in (lo, hi, left, right) or max(lo, left) <= min(hi, right)


def proposals(history, names, schedules, today, *, include_anchor=False):
    groups = defaultdict(list)
    for row in history:
        if (
            row.get("cleared") is True
            and row.get("payee") in names
            and row.get("amount")
            and row.get("date", "") <= today.isoformat()
            and not any(
                row.get(k)
                for k in (
                    "tombstone",
                    "error",
                    "is_child",
                    "starting_balance_flag",
                    "transfer_id",
                    "transfer",
                    "parent_id",
                    "schedule",
                )
            )
        ):
            groups[row["account"], row["payee"], row["amount"] > 0].append(row)
    for (account, payee, _), rows in groups.items():
        amounts = defaultdict(list)
        for row in rows:
            amounts[row["amount"]].append(row)
        fixed = [v for v in amounts.values() if cadence(v)]
        if len(fixed) < 2 and not cadence(rows):
            # A single same-day bonus should not erase a long payroll series.
            by_day = defaultdict(list)
            for r in rows:
                by_day[r["date"]].append(r)
            if len(by_day) >= 6 and len(rows) == len(by_day) + 1:
                center = median(v[0]["amount"] for v in by_day.values() if len(v) == 1)
                rows = [
                    min(v, key=lambda r: abs(r["amount"] - center))
                    for v in by_day.values()
                ]
        for series in fixed if len(fixed) > 1 or not cadence(rows) else [rows]:
            timing = cadence(series)
            if not timing:
                continue
            freq, interval, start = timing
            if start < today - timedelta(days=3):
                continue
            anchor = round(median(date.fromisoformat(x["date"]).day for x in series))
            while start < today:
                start = advance(start, freq, interval, anchor)
            values = [r["amount"] for r in series]
            low, high = min(values), max(values)
            key = digest(
                str(
                    (
                        account,
                        payee,
                        low if low == high else "variable",
                        low > 0,
                        freq,
                        interval,
                    )
                )
            )
            proposal = dict(
                name=f"{names[payee]} · {freq} · {key[:6]}",
                account=account,
                payee=payee,
                posts_transaction=False,
                amount=low if low == high else dict(num1=low, num2=high),
                amountOp="is" if low == high else "isbetween",
                date=dict(
                    frequency=freq,
                    interval=interval,
                    start=start.isoformat(),
                    endMode="never",
                ),
            )
            if not any(overlaps(proposal, s) for s in schedules):
                yield (key, proposal, anchor) if include_anchor else (key, proposal)


def anomalies(
    schedule, history, today, grace=3, tolerance=3, fixed_pct=5, variable_pct=50
):
    if (
        schedule.get("completed")
        or not schedule.get("next_date")
        or not schedule.get("payee")
    ):
        return
    due = date.fromisoformat(schedule["next_date"])
    recur = schedule.get("date")
    if isinstance(recur, dict) and due > today + timedelta(days=tolerance):
        due = advance(
            due,
            recur["frequency"],
            -int(recur.get("interval", 1)),
            date.fromisoformat(recur["start"]).day if recur.get("start") else None,
        )
    if (
        isinstance(recur, dict)
        and recur.get("start")
        and due < date.fromisoformat(recur["start"])
    ):
        return
    if not -tolerance <= (today - due).days <= max(31, grace + 1):
        return
    lo, hi = amount_range(schedule)
    rows = [
        r
        for r in history
        if r.get("account") == schedule.get("account")
        and r.get("payee") == schedule["payee"]
        and not any(r.get(k) for k in ("tombstone", "error", "is_child"))
        and r["date"] <= today.isoformat()
        and (lo is None or r["amount"] * lo > 0)
    ]
    near = [
        r for r in rows if abs((date.fromisoformat(r["date"]) - due).days) <= tolerance
    ]
    exact = [r for r in near if lo is None or lo <= r["amount"] <= hi]
    if not near and (today - due).days >= grace:
        yield due, "Expected transaction not observed"
    elif len(exact) > 1:
        yield due, "Possible duplicate charge"
    elif len(near) == 1 and lo is not None:
        amount = abs(near[0]["amount"])
        previous = [
            r for r in rows if r["date"] < (due - timedelta(days=tolerance)).isoformat()
        ]
        if lo == hi and amount > abs(lo) * (1 + fixed_pct / 100):
            yield due, "Recurring amount increased"
        elif lo != hi and len(previous) >= 6 and not exact:
            seasonal = [r for r in previous if r["date"][5:7] == due.isoformat()[5:7]]
            baseline = median(abs(r["amount"]) for r in (seasonal or previous))
            if abs(amount - baseline) > baseline * variable_pct / 100:
                yield due, "Unusual recurring amount"


def scan(s):
    from .actions import offer

    today = datetime.now(ZONE).date()
    refs = s.api.references()
    schedules = s.api.actual("/schedules")
    names = {p["id"]: p["name"] for p in refs["payees"]}
    recommend = today.weekday() == 0 or not s.store.run(
        "select 1 from proposal where kind='schedule' limit 1"
    )
    valid = []
    for schedule in schedules:
        try:
            low, high = amount_range(schedule)
            if any(v is not None and type(v) is not int for v in (low, high)):
                raise ValueError("Invalid schedule amount")
            valid.append(schedule)
        except (ValueError, KeyError, TypeError, AttributeError):
            log("schedule_invalid", error="InvalidSchedule")
    for account in refs["accounts"]:
        if account.get("closed"):
            continue
        aid = account["id"]
        try:
            rows = s.api.lookup(aid, shift(today.isoformat(), -400), today.isoformat())
        except Exception as exc:
            log(
                "schedule_lookup_failed", account_ref=ref(aid), error=type(exc).__name__
            )
            continue
        for schedule in valid:
            if schedule.get("account") != aid:
                continue
            try:
                for due, reason in anomalies(
                    schedule,
                    rows,
                    today,
                    *[
                        int(s.api.env.get(k, v))
                        for k, v in [
                            ("SCHEDULE_GRACE_DAYS", 3),
                            ("SCHEDULE_TOLERANCE_DAYS", 3),
                            ("FIXED_INCREASE_PERCENT", 5),
                            ("VARIABLE_CHANGE_PERCENT", 50),
                        ]
                    ],
                ):
                    key = digest(str((schedule["id"], due, reason)))
                    offer(
                        s.store,
                        key,
                        "exception",
                        dict(label=f"{schedule['name']} · {due} · {reason}"),
                    )
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                log(
                    "schedule_check_failed",
                    account_ref=ref(aid),
                    error=type(exc).__name__,
                )
        if recommend:
            try:
                for key, p, anchor in proposals(
                    rows, names, valid, today, include_anchor=True
                ):
                    low, high = amount_range(p)
                    label = (
                        f"{p['name']} · {account['name']} · {low / 100:,.2f}"
                        + (f" to {high / 100:,.2f}" if low != high else "")
                        + f" · starting {p['date']['start']}"
                    )
                    offer(
                        s.store,
                        key,
                        "schedule",
                        dict(label=label, schedule=p, anchor=anchor),
                    )
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                log(
                    "schedule_recommendation_failed",
                    account_ref=ref(aid),
                    error=type(exc).__name__,
                )
