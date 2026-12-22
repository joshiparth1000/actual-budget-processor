"""Provision a dedicated Grafana folder's processor dashboard and alert group."""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1] / "monitoring"


def resources(folder, metrics, logs):
    if not all(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", x) for x in (folder, metrics, logs)
    ):
        raise ValueError("Invalid Grafana UID")
    dashboard = json.loads((ROOT / "dashboards/processor.json").read_text())
    for var, uid in zip(dashboard["templating"]["list"], (metrics, logs), strict=True):
        var["current"] = {"value": uid, "text": uid}
    group = json.loads((ROOT / "alerts/processor.json").read_text())["groups"][0]
    rules = []
    for spec in group["rules"]:
        # Prometheus comparisons filter non-firing series. A missing series is OK
        # here because a dedicated absent() rule watches the scrape target.
        expr = "(" + spec["expr"] + ") * 0 + 1"
        data = [
            dict(
                refId="A",
                relativeTimeRange=dict(**{"from": 600, "to": 0}),
                datasourceUid=metrics,
                model=dict(
                    refId="A",
                    expr=expr,
                    instant=True,
                    range=False,
                    datasource=dict(type="prometheus", uid=metrics),
                    intervalMs=1000,
                    maxDataPoints=43200,
                ),
            ),
            dict(
                refId="B",
                relativeTimeRange={"from": 0, "to": 0},
                datasourceUid="__expr__",
                model=dict(
                    refId="B",
                    type="threshold",
                    expression="A",
                    datasource=dict(type="__expr__", uid="__expr__"),
                    conditions=[
                        dict(
                            type="query",
                            query=dict(params=["B"]),
                            reducer=dict(type="last", params=[]),
                            operator=dict(type="and"),
                            evaluator=dict(type="gt", params=[0]),
                        )
                    ],
                ),
            ),
        ]
        rules.append(
            dict(
                uid="ab-" + spec["alert"].lower(),
                title=spec["alert"],
                ruleGroup=group["name"],
                folderUID=folder,
                condition="B",
                data=data,
                noDataState="OK",
                execErrState="Error",
                **{"for": spec["for"]},
                annotations=spec["annotations"],
                labels=spec["labels"],
            )
        )
    return dict(dashboard=dashboard, folderUid=folder, overwrite=True), dict(
        name=group["name"], folderUid=folder, interval=60, rules=rules
    )


def provision(client, dashboard, group):
    folder = group["folderUid"]
    path = f"/api/v1/provisioning/folder/{folder}/rule-groups/{group['name']}"
    existing = client.get(path)
    if existing.status_code != 404:
        existing.raise_for_status()
        if {r["uid"] for r in existing.json()["rules"]} - {
            r["uid"] for r in group["rules"]
        }:
            raise ValueError("Unmanaged alert rules in group")
    client.post("/api/dashboards/db", json=dashboard).raise_for_status()
    client.put(path, json=group).raise_for_status()
    actual = client.get(path).raise_for_status().json()
    if {r["uid"] for r in actual["rules"]} != {r["uid"] for r in group["rules"]}:
        raise ValueError("Rule verification failed")
    client.get(
        "/api/dashboards/uid/" + dashboard["dashboard"]["uid"]
    ).raise_for_status()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    dashboard, group = resources(
        *(
            os.environ[k]
            for k in (
                "GRAFANA_FOLDER_UID",
                "GRAFANA_PROMETHEUS_UID",
                "GRAFANA_LOKI_UID",
            )
        )
    )
    if args.apply:
        url = os.environ["GRAFANA_URL"]
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Invalid Grafana URL")
        with httpx.Client(
            base_url=url,
            headers={"Authorization": "Bearer " + os.environ["GRAFANA_SERVICE_TOKEN"]},
            trust_env=False,
            timeout=30,
        ) as client:
            provision(client, dashboard, group)
    print(
        json.dumps(
            dict(
                applied=args.apply,
                rules=len(group["rules"]),
                dashboard=dashboard["dashboard"]["uid"],
            )
        )
    )


if __name__ == "__main__":
    main()
