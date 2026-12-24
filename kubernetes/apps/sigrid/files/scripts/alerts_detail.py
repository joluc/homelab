#!/usr/bin/env python3
"""cron --script: details of currently firing alerts for Sigrid's diagnosis."""
import json, urllib.request
AM = "http://kube-prometheus-stack-alertmanager.kube-prometheus-stack:9093/api/v2/alerts?active=true&silenced=false&inhibited=false"
IGNORE = {"Watchdog", "InfoInhibitor"}
alerts = [a for a in json.load(urllib.request.urlopen(AM, timeout=15)) if a["labels"].get("alertname") not in IGNORE]
if not alerts:
    print("NO_FIRING_ALERTS")
for a in alerts:
    l, an = a["labels"], a.get("annotations", {})
    print(f"- {l.get('alertname')} severity={l.get('severity')} since={a.get('startsAt', '')[:16]}")
    print("  labels: " + ", ".join(f"{k}={v}" for k, v in sorted(l.items()) if k not in ("alertname", "severity", "prometheus")))
    for k in ("summary", "description"):
        if an.get(k):
            print(f"  {k}: " + an[k].strip().replace("\n", " ")[:400])
