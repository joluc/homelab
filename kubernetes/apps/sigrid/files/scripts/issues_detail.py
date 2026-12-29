#!/usr/bin/env python3
"""cron --script for fix-watch: evidence for the NEW issues from issues_watch.py, so Sigrid needs few tool calls,
plus a one-line list of ongoing issues she must not mention again."""
import json, os, subprocess

DIR = os.environ.get("SIGRID_STATE", "/opt/data/sigrid")
SNAP = os.environ.get("ALERTS_SNAPSHOT", "/opt/data/ops/state/alerts.json")


def k(*a):
    return subprocess.run(["kubectl", *a], capture_output=True, text=True, timeout=60).stdout


def kj(*a):
    try:
        return json.loads(k(*a, "-o", "json"))
    except ValueError:
        return {}


def events(ns, name, n=3):
    out = k("-n", ns, "get", "events", "--field-selector", f"involvedObject.name={name}", "--sort-by=.lastTimestamp",
            "-o", "custom-columns=T:.lastTimestamp,R:.reason,M:.message", "--no-headers").strip().splitlines()
    return ["  event: " + e[:200] for e in out[-n:]]


def alert(v):
    try:
        alerts = json.load(open(SNAP))
    except (OSError, ValueError):
        return ["  (alert snapshot unavailable)"]
    for a in alerts:
        l, an = a["labels"], a.get("annotations", {})
        if l.get("alertname") == v["alertname"] and l.get("namespace", "") == v["namespace"] and v["target"] in l.values():
            out = [f"  severity={l.get('severity')} since={a.get('startsAt', '')[:16]}",
                   "  labels: " + ", ".join(f"{x}={y}" for x, y in sorted(l.items()) if x not in ("alertname", "severity", "prometheus"))]
            out += [f"  {x}: " + an[x].strip().replace("\n", " ")[:300] for x in ("summary", "description") if an.get(x)]
            return out
    return ["  (already resolved)"]


def pod(v):
    pods = [p for p in kj("-n", v["namespace"], "get", "pods").get("items", []) if p["metadata"]["name"].startswith(v["workload"])]
    if not pods:
        return ["  (no pods left)"]
    out = []
    for p in pods[:2]:
        ref = (p["metadata"].get("ownerReferences") or [{}])[0]
        out.append(f"  pod {p['metadata']['name']} node={p['spec'].get('nodeName', '-')} phase={p['status'].get('phase')} owner={ref.get('kind', '')}/{ref.get('name', '')}")
        for cs in p["status"].get("containerStatuses") or []:
            last = cs.get("lastState", {}).get("terminated") or {}
            out.append(f"  container {cs['name']}: ready={cs.get('ready')} restarts={cs.get('restartCount')} last={last.get('reason', '-')} exit={last.get('exitCode', '-')}")
        out += events(v["namespace"], p["metadata"]["name"])
    return out


def argocd(v):
    st = kj("-n", "argocd", "get", "applications.argoproj.io", v["app"]).get("status", {})
    op = st.get("operationState", {})
    out = [f"  sync={st.get('sync', {}).get('status')} health={st.get('health', {}).get('status')} lastOp={op.get('phase', '-')} at {op.get('finishedAt', '-')}"]
    if op.get("phase") in ("Failed", "Error"):
        out.append("  sync error: " + op.get("message", "")[:400].replace("\n", " "))
    out += [f"  condition {c.get('type')}: " + c.get("message", "")[:300].replace("\n", " ") for c in st.get("conditions", [])[:2]]
    for r in [r for r in st.get("resources", []) if (r.get("health") or {}).get("status") not in (None, "Healthy")][:5]:
        h = r.get("health") or {}
        out.append(f"  resource {r.get('kind')}/{r.get('namespace', '')}/{r.get('name')}: health={h.get('status')} {h.get('message', '')[:120]}")
    return out


try:
    batch = json.load(open(os.path.join(DIR, "batch.json")))
except (OSError, ValueError):
    batch = {"new": {}, "ongoing": {}}

print("NEW ISSUES" if batch["new"] else "NO_NEW_ISSUES")
for key, v in sorted(batch["new"].items()):
    print(f"- {key} (since {v['since']})")
    try:
        print("\n".join({"alert": alert, "pod": pod, "argocd": argocd}.get(v["kind"], lambda v: ["  " + v.get("what", "")])(v)))
    except Exception as e:  # noqa: BLE001
        print(f"  (details failed: {e.__class__.__name__})")
if batch["ongoing"]:
    print("\nONGOING, already known, do not mention: " + ", ".join(sorted(batch["ongoing"])))
