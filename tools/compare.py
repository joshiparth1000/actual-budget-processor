"""Offline migration check. No credentials, cluster access or remote side effects."""

import argparse
import json
import sqlite3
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


def compare(path, baseline, *, start=None, end=None):
    if (start is None) != (end is None) or (start is not None and start >= end):
        raise ValueError("Supply an increasing pair of UTC Unix timestamps")
    window = start is not None
    bounds = (start, end) if window else ()
    edited = 0
    final = Counter()
    decisions = Counter()
    evidence = Counter()
    validation = Counter()
    changes = Counter()
    versions = Counter()
    expected = defaultdict(list)
    for row in baseline:
        if window:
            if type(row.get("observed_at")) not in (int, float):
                raise ValueError(
                    "Windowed comparison requires observed_at in each baseline row"
                )
            if not start <= row["observed_at"] < end:
                continue
        expected[row["mid"], row["index"]].append(row)
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        actual = {}
        where = " and m.created>=? and m.created<?" if window else ""
        query = """select i.mid,i.idx,i.payload,p.verdict,i.decision,i.error,i.outcome,o.external,
            (select a.detail from audit a where a.item=i.id and a.event='edited' order by a.id limit 1)
            from item i join mail m on m.mid=i.mid left join observation o on o.mid=i.mid left join prediction p on i.id=p.item where 1"""
        for (
            mid,
            idx,
            payload,
            verdict,
            decision,
            error,
            outcome,
            external,
            original,
        ) in db.execute(query + where, bounds):
            decisions[decision or "none"] += 1
            evidence[
                "missing"
                if external is None
                else "consistent"
                if external == "[]"
                else "differences"
            ] += 1
            edited += int(original is not None)
            final[outcome or "unresolved_or_legacy"] += 1
            actual[mid, idx] = dict(
                json.loads(original or payload),
                verdict=verdict,
                decision=decision,
                error=error,
            )
        if db.execute(
            "select 1 from sqlite_master where name='validation_event'"
        ).fetchone():
            for row in db.execute(
                """select o.parser_version,o.validation_version,o.differences,o.external,
                (select differences from validation_event v where v.mid=o.mid order by id limit 1),
                (select external from validation_event v where v.mid=o.mid and v.external is not null order by id limit 1)
                from observation o join mail m using(mid) where 1"""
                + where,
                bounds,
            ):
                parser, policy, diff, external, first, prior = row
                versions[f"parser_{parser}_policy_{policy}"] += 1
                for stage, fields, ledger in [
                    ("original", first, prior),
                    ("current", diff, external),
                ]:
                    state = (
                        "unknown"
                        if fields is None or ledger is None
                        else "aligned"
                        if fields == ledger == "[]"
                        else "different"
                    )
                    validation[stage + "_" + state] += 1
            changes.update(
                r[0]
                for r in db.execute(
                    "select kind from ledger_change join mail m using(mid) where 1"
                    + where,
                    bounds,
                )
            )
        queued = db.execute(
            "select count(*) from mail m where state='queued'" + where, bounds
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
        "message_validation": dict(validation),
        "validation_versions": dict(versions),
        "ledger_changes": dict(changes),
        "decisions": dict(decisions),
        "message_evidence_by_item": dict(evidence),
        "edited_items": edited,
        "final_outcomes": dict(final),
        "different_fields": dict(mismatches),
        "unparsed_messages": queued,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("baseline")
    parser.add_argument("--start", type=int)
    parser.add_argument("--end", type=int)
    args = parser.parse_args()
    with open(args.baseline, encoding="utf8") as source:
        print(
            json.dumps(
                compare(
                    args.database,
                    (json.loads(line) for line in source if line.strip()),
                    start=args.start,
                    end=args.end,
                )
            )
        )
