"""Offline migration check. No credentials, cluster access or remote side effects."""

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

FIELDS = (
    "verdict",
    "account",
    "date",
    "merchant",
    "amount_cents",
    "category",
    "imported_id",
    "review_classification",
    "import_cleared",
    "auto_clear_on",
)


def compare(path, baseline):
    expected = defaultdict(list)
    for row in baseline:
        expected[row["mid"], row["index"]].append(row)
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        actual = {
            (mid, idx): dict(
                json.loads(payload), verdict=verdict, decision=decision, error=error
            )
            for mid, idx, payload, verdict, decision, error in db.execute(
                "select mid,idx,payload,verdict,decision,error from item left join prediction on item.id=prediction.item"
            )
        }
        queued = db.execute(
            "select count(*) from mail where state='queued'"
        ).fetchone()[0]
    counts = Counter()
    mismatches = Counter()
    for key in expected.keys() | actual.keys():
        if key not in expected:
            counts["python_only"] += 1
        elif key not in actual:
            counts["n8n_only"] += 1
        elif len(expected[key]) != 1:
            counts["ambiguous_baseline"] += 1
        else:
            a, b = actual[key], expected[key][0]
            if a["error"] or not a["verdict"] or any(k not in b for k in FIELDS):
                counts["insufficient_evidence"] += 1
                continue
            fields = [k for k in FIELDS if a.get(k) != b[k]]
            if "decision" in b and a["decision"] != b["decision"]:
                fields.append("decision")
            counts["different" if fields else "matched"] += 1
            mismatches.update(fields)
    return {
        "outcomes": dict(counts),
        "different_fields": dict(mismatches),
        "unparsed_messages": queued,
    }


if __name__ == "__main__":
    with open(sys.argv[2], encoding="utf8") as source:
        print(
            json.dumps(
                compare(
                    sys.argv[1], (json.loads(line) for line in source if line.strip())
                )
            )
        )
