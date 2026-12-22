"""Operator-only failed extraction inspection and replay. Run inside the processor."""

import argparse
import json
import os
from contextlib import closing
from pathlib import Path

from .log import ref
from .store import Store


def retry(store, identifier):
    with closing(store.connect()) as db, db:
        db.execute("begin immediate")
        row = db.execute(
            "select * from failed_job where id=? and kind='extract'", (identifier,)
        ).fetchone()
        if not row:
            return False
        db.execute(
            "insert or ignore into work(kind,target,lane,created,due) values(?,?,?,unixepoch(),unixepoch())",
            (row["kind"], row["target"], row["lane"]),
        )
        db.execute("delete from failed_job where id=?", (identifier,))
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--retry", type=int)
    args = parser.parse_args()
    mode = os.environ.get("MODE", "dry-run")
    path = Path(os.environ.get("DATA_DIR", "/data")) / (mode + ".sqlite")
    if not path.is_file():
        raise SystemExit("Missing processor database")
    store = Store(path, mode)
    if args.retry is not None:
        print(json.dumps({"id": args.retry, "queued": retry(store, args.retry)}))
    else:
        for row in store.run("select * from failed_job order by stamp"):
            row["mail_ref"] = ref(row.pop("target"))
            print(json.dumps(row))


if __name__ == "__main__":
    main()
