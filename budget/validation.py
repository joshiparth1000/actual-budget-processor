"""Versioned evidence updates. Never dispatch operational work from historical data."""

import json
import time
from contextlib import closing

from .log import log, ref
from .patterns import digest
from .policy import PARSER_REVIEW, confirmed_dates

# Increment the relevant parser version or the shared validation policy version.
PARSERS = {("wells", "summary"): 2}
POLICY = 2


def version(bank, kind):
    return PARSERS.get((bank, kind), 1)


def snapshot(db, mid, stage):
    db.execute(
        """insert into validation_event(mid,stamp,stage,parser,policy,differences,external,posting_dates)
        select mid,?, ?, parser_version,validation_version,differences,external,posting_dates
        from observation where mid=?""",
        (time.time(), stage, mid),
    )


def ledger_snapshot(observed):
    # Keep only hashed ledger identifiers, never notes, payee names or receipt details.
    return {
        str(idx): {k: digest(str(row.get(k))) for k in ("id", "payee", "category")}
        for idx, row in observed
    }


def adjustments_for(baseline, observed, diff):
    if (
        not observed
        or diff is None
        or any(x.split(".")[-1] not in ("amount_cents", "merchant") for x in diff)
    ):
        return []
    changes = set()
    current = ledger_snapshot(observed)
    for idx, row in observed:
        key = str(idx)
        if (
            not row.get("id")
            or key not in baseline
            or current[key]["id"] != baseline[key]["id"]
        ):
            return []
        if any(
            row.get(k)
            for k in ("is_parent", "is_child", "parent_id", "subtransactions")
        ):
            changes.add("split")
        for field in ("payee", "category"):
            if current[key][field] != baseline[key][field]:
                changes.add(field)
    for field in diff:
        changes.add("amount" if field.endswith(".amount_cents") else "merchant")
    return sorted(changes)


def record_change(db, mid, kinds):
    for kind in kinds:
        db.execute(
            "insert or ignore into ledger_change values(?,?,unixepoch())", (mid, kind)
        )
    if set(kinds) & {"split", "merchant", "amount", "payee"}:
        db.execute(
            "insert or ignore into settlement_change values(?,?,unixepoch())",
            (mid, json.dumps(kinds)),
        )
        db.execute(
            "delete from exemption where scope in (select json_extract(payload,'$.scope') from item where mid=?)",
            (mid,),
        )


def prior_match(db, row):
    # Legacy observations overwrote external evidence. Require an earlier clean trace.
    return db.execute(
        """select stamp from trace where mail_ref=? and stamp>=? and stamp<?
        and json_extract(entry,'$.event')='pattern_writer_comparison'
        and json_extract(entry,'$.differences')='[]' order by stamp limit 1""",
        (ref(row["mid"]), row["created"], row["checked"]),
    ).fetchone()


def replay(learner):
    store = learner.store
    versions = json.dumps({f"{bank}/{kind}": n for (bank, kind), n in PARSERS.items()})
    for row in store.run(
        """select o.*,p.bank,p.kind from observation o join pattern p using(fingerprint)
        left join json_each(?) v on v.key=p.bank||'/'||p.kind
        where (validation_version<? or parser_version<coalesce(v.value,1))
        and replay_after<=unixepoch() order by o.created limit 50""",
        (versions, POLICY),
    ):
        try:
            update(learner, row)
        except Exception as exc:
            store.run(
                "update observation set replay_after=unixepoch()+86400 where mid=?",
                (row["mid"],),
            )
            log(
                "validation_replay_deferred",
                mail_ref=ref(row["mid"]),
                error=type(exc).__name__,
            )


def update(learner, row):
    from .learning import compare

    store = learner.store
    mid = row["mid"]
    parser = version(row["bank"], row["kind"])
    diff = row["differences"]
    external = row["external"]
    raw = row["raw_differences"]
    if row["method"] == "model" and (
        row["parser_version"] < parser
        or (
            row["validation_version"] < POLICY
            and diff != "[]"
            and row["kind"] == "summary"
        )
    ):
        parsed = learner.prepare(learner.api.read(mid))
        if not parsed or parsed.key != row["fingerprint"] or not parsed.rows:
            raise ValueError("Unverified historical layout")
        items = store.run(
            """select coalesce((select detail from audit where item=i.id and event='edited' order by id limit 1),payload) payload
            from item i where mid=? order by idx""",
            (mid,),
        )
        txs = [json.loads(i["payload"]) for i in items]
        fields = compare(parsed.rows, txs)
        fields.extend(x for x in json.loads(diff) if x.startswith("account_"))
        raw = raw or diff
        for t in txs:
            policy_review = t.get("review_reason") == PARSER_REVIEW
            t["state"] = (
                "ready" if policy_review or not t.get("requires_review") else "pending"
            )
        if confirmed_dates(store, parsed, txs, fields, row["binding"]):
            fields = []
        diff = json.dumps(fields)
    with closing(store.connect()) as db, db:
        db.execute("begin immediate")
        current = db.execute("select * from observation where mid=?", (mid,)).fetchone()
        if any(
            current[k] != row[k]
            for k in ("external", "parser_version", "validation_version", "differences")
        ):
            return
        original = (
            prior_match(db, row)
            if row["validation_version"] == 1 and external and external != "[]"
            else None
        )
        if original:
            db.execute(
                """insert into validation_event(mid,stamp,stage,parser,policy,differences,external) values(?,?,'legacy_verified',1,1,?,'[]')""",
                (mid, original[0], row["differences"]),
            )
        snapshot(db, mid, "before_replay")
        if (
            row["validation_version"] == 1
            and external
            and json.loads(external)
            and all(x.endswith(".amount_cents") for x in json.loads(external))
            and original
        ):
            record_change(db, mid, ["amount"])
            external = "[]"
        db.execute(
            """update observation set differences=?,raw_differences=?,external=?,parser_version=?,validation_version=?,replay_after=0 where mid=?""",
            (diff, raw, external, parser, POLICY, mid),
        )
        snapshot(db, mid, "replay")
        validation = store.refresh_pattern(db, row["fingerprint"])
    log(
        "validation_replayed",
        mail_ref=ref(mid),
        parser_version=parser,
        validation_version=POLICY,
        **validation,
    )
