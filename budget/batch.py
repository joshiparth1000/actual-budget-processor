"""Short-lived reference and transaction windows for one serialized processing pass."""

from collections import defaultdict

from . import rules
from .models import State


class Batch:
    def __init__(self, api):
        self.api = api
        self._refs = None
        self.windows = defaultdict(list)
        self.cache = {}
        self.planned = defaultdict(list)

    def references(self):
        if self._refs is None:
            self._refs = self.api.references()
        return self._refs

    def invalidate(self, account):
        self._refs = None
        self.cache = {k: v for k, v in self.cache.items() if k[0] != account}

    def plan(self, rows):
        dates = defaultdict(set)
        for row in rows:
            t = row["t"]
            if row["state"] == State.REVIEW or not t["account"] or not t["date"]:
                continue
            dates[t["account"]].add(t["date"])
        for account, days in dates.items():
            windows = self.windows[account]
            for day in sorted(days):
                try:
                    start, end = rules.shift(day, -3), rules.shift(day, 3)
                except ValueError:
                    continue
                if windows and start <= windows[-1][1]:
                    windows[-1] = (windows[-1][0], end)
                else:
                    windows.append((start, end))

    def existing(self, t):
        account = t["account"]
        start, end = rules.shift(t["date"], -3), rules.shift(t["date"], 3)
        left, right = next(
            (a, b) for a, b in self.windows[account] if a <= start and b >= end
        )
        key = (account, left, right)
        if key not in self.cache:
            self.cache[key] = self.api.lookup(*key)
        # Sharing the request must never widen an individual duplicate check.
        return [
            x
            for x in self.cache[key] + self.planned[account]
            if not x.get("date") or start <= x["date"] <= end
        ]

    def remember(self, row):
        t = row["t"]
        self.planned[t["account"]].append(
            dict(
                id="batch-" + str(row["id"]),
                account=t["account"],
                date=t["date"],
                amount=t["amount_cents"],
                imported_payee=t["merchant"],
                imported_id=t["imported_id"],
            )
        )
