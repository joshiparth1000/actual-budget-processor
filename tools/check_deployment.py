"""Validate a rendered or deployed processor Deployment supplied on stdin."""

import argparse
import json
import sys


def check(doc, running):
    containers = doc["spec"]["template"]["spec"]["containers"]
    processor = next(c for c in containers if c["name"] == "processor")
    env = {entry["name"]: entry.get("value") for entry in processor["env"]}
    expected = str(running).lower()
    for name, value in dict(
        MODE="dry-run",
        RECEIPT_MODE="dry-run",
        SCHEDULER_ENABLED=expected,
        SCHEDULER_REQUIRED=expected,
    ).items():
        if env.get(name) != value:
            raise ValueError(f"Expected {name}={value}")
    if "@sha256:" not in processor["image"] or doc["spec"]["replicas"] != 1:
        raise ValueError("Expected one replica using a pinned image")
    return processor["image"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("overlay", choices=["running", "staging"])
    print(check(json.load(sys.stdin), parser.parse_args().overlay == "running"))
