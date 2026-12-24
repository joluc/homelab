#!/usr/bin/env python3
"""cron --monitor-script: stable list of stuck pods (output changes only when the set of problems changes).
Stuck = CrashLoopBackOff/ImagePullBackOff/ErrImagePull/CreateContainerConfigError, Pending > 10 min,
Failed (not Completed job pods), or OOMKilled/restarts in the last hour. No restart counts in the output (stable)."""
import json, subprocess
from datetime import datetime, timezone
now = datetime.now(timezone.utc)
pods = json.loads(subprocess.run(["kubectl", "get", "pods", "-A", "-o", "json"], capture_output=True, text=True, timeout=60).stdout)["items"]
BAD_WAIT = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "CreateContainerError", "RunContainerError"}
out = set()
for p in pods:
    ns, name, st = p["metadata"]["namespace"], p["metadata"]["name"], p.get("status", {})
    owner = (p["metadata"].get("ownerReferences") or [{}])[0].get("kind", "")
    phase = st.get("phase")
    age_min = (now - datetime.fromisoformat(p["metadata"]["creationTimestamp"].replace("Z", "+00:00"))).total_seconds() / 60
    if phase == "Pending" and age_min > 10:
        out.add(f"{ns}/{name} Pending")
    if phase == "Failed" and owner != "Job":
        out.add(f"{ns}/{name} Failed:{st.get('reason', '')}")
    for cs in st.get("containerStatuses", []) or []:
        w = (cs.get("state", {}).get("waiting") or {}).get("reason")
        if w in BAD_WAIT:
            out.add(f"{ns}/{name} {w}")
        last = (cs.get("lastState", {}).get("terminated") or {})
        if last.get("reason") == "OOMKilled" and last.get("finishedAt"):
            if (now - datetime.fromisoformat(last["finishedAt"].replace("Z", "+00:00"))).total_seconds() < 3600:
                out.add(f"{ns}/{name} OOMKilled-recently")
for line in sorted(out):
    print(line)
