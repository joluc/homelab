#!/usr/bin/env python3
"""cron --script: details for stuck pods (status, restarts, last termination, recent events) so the agent needs few tool calls."""
import json, subprocess
def k(*a):
    return subprocess.run(["kubectl", *a], capture_output=True, text=True, timeout=60).stdout
watch = subprocess.run(["python3", "-I", "/opt/data/scripts/sigrid/pods_watch.py"], capture_output=True, text=True, timeout=90).stdout.split("\n")
watch = [w for w in watch if w.strip()]
if not watch:
    print("NO_STUCK_PODS")
    raise SystemExit
for line in watch[:15]:
    ref, problem = line.split(" ", 1)
    ns, name = ref.split("/", 1)
    print(f"- {ref}: {problem}")
    try:
        p = json.loads(k("-n", ns, "get", "pod", name, "-o", "json"))
    except ValueError:
        print("  (pod gone)")
        continue
    print(f"  node={p['spec'].get('nodeName', '-')} owner={(p['metadata'].get('ownerReferences') or [{}])[0].get('kind', '')}/{(p['metadata'].get('ownerReferences') or [{}])[0].get('name', '')}")
    for cs in p.get("status", {}).get("containerStatuses", []) or []:
        last = (cs.get("lastState", {}).get("terminated") or {})
        print(f"  container {cs['name']}: restarts={cs.get('restartCount')} last={last.get('reason', '-')} exit={last.get('exitCode', '-')}")
    ev = k("-n", ns, "get", "events", "--field-selector", f"involvedObject.name={name}", "--sort-by=.lastTimestamp", "-o",
           "custom-columns=T:.lastTimestamp,R:.reason,M:.message", "--no-headers").strip().splitlines()[-3:]
    for e in ev:
        print("  event: " + e[:200])
