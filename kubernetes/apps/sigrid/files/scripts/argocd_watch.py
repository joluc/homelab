#!/usr/bin/env python3
"""cron --monitor-script: stable list of ArgoCD apps that are not Synced+Healthy or whose last sync failed."""
import json, subprocess
apps = json.loads(subprocess.run(["kubectl", "-n", "argocd", "get", "applications.argoproj.io", "-o", "json"],
                                 capture_output=True, text=True, timeout=60).stdout)["items"]
for a in sorted(apps, key=lambda a: a["metadata"]["name"]):
    st = a.get("status", {})
    sync, health = st.get("sync", {}).get("status", "?"), st.get("health", {}).get("status", "?")
    op = st.get("operationState", {}).get("phase", "")
    if sync != "Synced" or health not in ("Healthy",) or op in ("Failed", "Error"):
        print(a["metadata"]["name"], sync, health, op or "-")
