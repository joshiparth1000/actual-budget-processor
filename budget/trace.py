"""Read a transaction timeline locally. Never print email bodies or review links."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .log import identity


def stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat() if seconds else None


def timeline(path, *, item=None, merchant=None, date=None, cents=None):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        traced = db.execute(
            "select 1 from sqlite_master where type='table' and name='trace'"
        ).fetchone()
        for row in db.execute(
            """select i.*,m.created,p.verdict,p.stamp,p.detail from item i join mail m using(mid)
           left join prediction p on p.item=i.id where (? is null or i.id=?) order by i.id""",
            (item, item),
        ):
            t = json.loads(row["payload"])
            if merchant and merchant.casefold() not in t["merchant"].casefold():
                continue
            if date and t["date"] != date:
                continue
            if cents is not None and t["amount_cents"] != cents:
                continue
            ids = identity(row)
            yield dict(
                event="saved_transaction",
                **ids,
                merchant=t["merchant"],
                amount_cents=t["amount_cents"],
                date=t["date"],
                account=t["account"],
                category=t["category"],
                source=t.get("idempotency_source"),
                classification=t.get("review_classification"),
                review_reason=t.get("review_reason"),
                state=row["state"],
                mode=row["mode"],
                outcome=row["outcome"],
                cleanup=row["cleanup"],
                decision=row["decision"],
                decided_at=stamp(row["decided"]),
                queued_at=stamp(row["created"]),
                predicted_at=stamp(row["stamp"]),
                verdict=row["verdict"],
                reason=row["detail"],
                error=row["error"],
            )
            entries = (
                db.execute(
                    "select entry from trace where mail_ref=? and (item=? or item is null) order by stamp",
                    (ids["mail_ref"], row["id"]),
                )
                if traced
                else ()
            )
            count = 0
            for record in entries:
                data = json.loads(record["entry"])
                if "items" in data and row["id"] not in data["items"]:
                    continue
                yield data
                count += 1
            if not count:
                for old in db.execute(
                    "select stamp,event,detail from audit where item=? order by stamp",
                    (row["id"],),
                ):
                    yield dict(
                        event="saved_audit",
                        **ids,
                        timestamp=stamp(old["stamp"]),
                        action=old["event"],
                        detail=None if old["event"] == "edited" else old["detail"],
                    )
                yield dict(event="no_detailed_trace", **ids)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item", type=int)
    parser.add_argument("--merchant")
    parser.add_argument("--date")
    parser.add_argument("--cents", type=int)
    args = vars(parser.parse_args())
    if all(v is None or v == "" for v in args.values()):
        parser.error("Specify at least one filter")
    path = Path(os.environ.get("DATA_DIR", "/data")) / (
        os.environ.get("MODE", "dry-run") + ".sqlite"
    )
    for entry in timeline(path, **args):
        print(json.dumps(entry))


if __name__ == "__main__":
    main()
