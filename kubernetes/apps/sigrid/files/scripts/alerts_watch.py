#!/usr/bin/env python3
"""cron --monitor-script: stable list of firing alerts (changes only when an alert starts or resolves)."""
import json, urllib.request
AM = "http://kube-prometheus-stack-alertmanager.kube-prometheus-stack:9093/api/v2/alerts?active=true&silenced=false&inhibited=false"
IGNORE = {"Watchdog", "InfoInhibitor"}
try:
    alerts = json.load(urllib.request.urlopen(AM, timeout=15))
except Exception as e:  # noqa: BLE001
    print(f"alertmanager unreachable: {e.__class__.__name__}")
    raise SystemExit
for a in sorted(alerts, key=lambda a: a["fingerprint"]):
    if a["labels"].get("alertname") not in IGNORE:
        print(a["fingerprint"], a["labels"].get("alertname"), a["labels"].get("namespace", ""))
