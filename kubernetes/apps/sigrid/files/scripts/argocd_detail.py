#!/usr/bin/env python3
"""cron --script: details for unhealthy/out-of-sync ArgoCD apps (conditions, failed sync message, affected resources)."""
import json, subprocess
apps = json.loads(subprocess.run(["kubectl", "-n", "argocd", "get", "applications.argoproj.io", "-o", "json"],
                                 capture_output=True, text=True, timeout=60).stdout)["items"]
bad = []
for a in apps:
    st = a.get("status", {})
    sync, health = st.get("sync", {}).get("status", "?"), st.get("health", {}).get("status", "?")
    op = st.get("operationState", {})
    if sync != "Synced" or health != "Healthy" or op.get("phase") in ("Failed", "Error"):
        bad.append((a["metadata"]["name"], sync, health, op, st))
if not bad:
    print("ALL_APPS_SYNCED_AND_HEALTHY")
for name, sync, health, op, st in sorted(bad)[:15]:
    print(f"- {name}: sync={sync} health={health} lastOp={op.get('phase', '-')} at {op.get('finishedAt', '-')}")
    if op.get("phase") in ("Failed", "Error"):
        print("  sync error: " + op.get("message", "")[:400].replace("\n", " "))
    for c in st.get("conditions", [])[:2]:
        print(f"  condition {c.get('type')}: " + c.get("message", "")[:300].replace("\n", " "))
    res = [r for r in st.get("resources", []) if r.get("status") == "OutOfSync" or (r.get("health") or {}).get("status") not in (None, "Healthy")]
    for r in res[:5]:
        print(f"  resource {r.get('kind')}/{r.get('namespace', '')}/{r.get('name')}: sync={r.get('status')} health={(r.get('health') or {}).get('status', '-')} {(r.get('health') or {}).get('message', '')[:120]}")
