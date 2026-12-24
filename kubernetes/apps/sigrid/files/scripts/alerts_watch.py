#!/usr/bin/env python3
"""cron --monitor-script: stable list of firing alerts (changes only when an alert starts or resolves)."""
import json
SNAP = "/opt/data/ops/state/alerts.json"  # written by sigrid-ops every 30s; Sigrid cannot reach Alertmanager
IGNORE = {"Watchdog", "InfoInhibitor"}
import os, time
try:
    if time.time() - os.path.getmtime(SNAP) > 300:
        print("alert snapshot stale (sigrid-ops down?)")
        raise SystemExit
    alerts = json.load(open(SNAP))
except (OSError, ValueError) as e:
    print(f"alert snapshot unavailable: {e.__class__.__name__}")
    raise SystemExit
for a in sorted(alerts, key=lambda a: a["fingerprint"]):
    if a["labels"].get("alertname") not in IGNORE:
        print(a["fingerprint"], a["labels"].get("alertname"), a["labels"].get("namespace", ""))
