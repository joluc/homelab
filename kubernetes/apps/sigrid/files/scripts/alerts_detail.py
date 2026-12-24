#!/usr/bin/env python3
"""cron --script: details of currently firing alerts for Sigrid's diagnosis."""
import json
SNAP = "/opt/data/ops/state/alerts.json"  # written by sigrid-ops every 30s; Sigrid cannot reach Alertmanager
IGNORE = {"Watchdog", "InfoInhibitor"}
alerts = [a for a in json.load(open(SNAP)) if a["labels"].get("alertname") not in IGNORE]
if not alerts:
    print("NO_FIRING_ALERTS")
for a in alerts:
    l, an = a["labels"], a.get("annotations", {})
    print(f"- {l.get('alertname')} severity={l.get('severity')} since={a.get('startsAt', '')[:16]}")
    print("  labels: " + ", ".join(f"{k}={v}" for k, v in sorted(l.items()) if k not in ("alertname", "severity", "prometheus")))
    for k in ("summary", "description"):
        if an.get(k):
            print(f"  {k}: " + an[k].strip().replace("\n", " ")[:400])

try:
    sil = json.load(open("/opt/data/ops/state/silences.json"))
except (OSError, ValueError):
    sil = []
if sil:
    print("\nActive silences:")
    for x in sil:
        print(f"- id={x['id']} by={x.get('createdBy')} until={x['endsAt'][:16]} " + ", ".join(m["name"] + "=" + m["value"] for m in x["matchers"]) + f" ({x.get('comment', '')[:80]})")
