#!/usr/bin/env python3
"""cron --monitor-script for fix-watch: wakes Sigrid only when a NEW issue starts.

An issue is new when it is active now and was not active during the QUIET window before. Flapping alerts,
resolutions, long-running known problems, info alerts and transient ArgoCD states never change the output,
so they never cost a model call or a message. Issues Jonathan acknowledged (ack.json) are skipped.

State in STATE_DIR (Sigrid's PVC):
  ledger.json  key -> {"last": epoch active, "start": epoch the episode began}
  batch.json   the newest batch of new issues plus all ongoing ones, read by issues_detail.py
  ack.json     key prefix -> {"until": "2027-01-05T00:00", "note": "..."}, written by Sigrid on request
"""
import json, os, subprocess, time
from datetime import datetime, timezone

DIR = os.environ.get("SIGRID_STATE", "/opt/data/sigrid")
SNAP = os.environ.get("ALERTS_SNAPSHOT", "/opt/data/ops/state/alerts.json")  # written by sigrid-ops every 30s
QUIET = 24 * 3600
IGNORE_ALERTS = {"Watchdog", "InfoInhibitor"}
TARGET = ("node", "instance", "deployment", "statefulset", "daemonset", "job_name", "persistentvolumeclaim", "container", "service")
BAD_WAIT = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "CreateContainerError", "RunContainerError"}


def load(name, default):
    try:
        return json.load(open(os.path.join(DIR, name)))
    except (OSError, ValueError):
        return default


def save(name, data):
    tmp = os.path.join(DIR, name + ".tmp")
    json.dump(data, open(tmp, "w"), indent=1)
    os.replace(tmp, os.path.join(DIR, name))


def kget(*args):
    r = subprocess.run(["kubectl", "get", *args, "-o", "json"], capture_output=True, text=True, timeout=60)
    return json.loads(r.stdout)["items"] if r.returncode == 0 else None


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def workload(p):
    """Stable name across pod restarts: the Deployment/StatefulSet/CronJob behind the pod."""
    ref = (p["metadata"].get("ownerReferences") or [{}])[0]
    name = ref.get("name", p["metadata"]["name"])
    head, _, tail = name.rpartition("-")
    if ref.get("kind") == "ReplicaSet" or (ref.get("kind") == "Job" and tail.isdigit()):
        return head
    return name


def issues(now):
    found = {}
    try:
        if now - os.path.getmtime(SNAP) > 300:
            raise OSError
        alerts = json.load(open(SNAP))
    except (OSError, ValueError):
        alerts = []
        found["ops:alert-snapshot-stale"] = {"kind": "ops", "what": "sigrid-ops alert snapshot missing or older than 5 min"}
    for a in alerts:
        l = a["labels"]
        if l.get("alertname") in IGNORE_ALERTS or l.get("severity", "none") in ("info", "none"):
            continue
        target = next((l[k] for k in TARGET if l.get(k)), "")
        found[f"alert:{l['alertname']}:{l.get('namespace', '')}:{target}"] = {
            "kind": "alert", "alertname": l["alertname"], "namespace": l.get("namespace", ""), "target": target}

    pods = kget("pods", "-A")
    for p in pods or []:
        ns, st = p["metadata"]["namespace"], p.get("status", {})
        owner = (p["metadata"].get("ownerReferences") or [{}])[0].get("kind", "")
        probs = set()
        if st.get("phase") == "Pending" and now - ts(p["metadata"]["creationTimestamp"]) > 600:
            probs.add("Pending")
        if st.get("phase") == "Failed" and owner != "Job":
            probs.add("Failed")
        for cs in st.get("containerStatuses") or []:
            w = (cs.get("state", {}).get("waiting") or {}).get("reason")
            if w in BAD_WAIT:
                probs.add(w)
            last = cs.get("lastState", {}).get("terminated") or {}
            if last.get("reason") == "OOMKilled" and last.get("finishedAt") and now - ts(last["finishedAt"]) < 3600:
                probs.add("OOMKilled")
        for pr in probs:
            wl = workload(p)
            found[f"pod:{ns}/{wl}:{pr}"] = {"kind": "pod", "namespace": ns, "workload": wl, "problem": pr}

    apps = kget("applications.argoproj.io", "-n", "argocd")
    for a in apps or []:
        st, name = a.get("status", {}), a["metadata"]["name"]
        health = st.get("health", {}).get("status")
        probs = set()
        if st.get("operationState", {}).get("phase") in ("Failed", "Error"):
            probs.add("syncfailed")
        if health in ("Degraded", "Missing"):
            probs.add(health.lower())
        if any("Error" in c.get("type", "") for c in st.get("conditions", [])):
            probs.add("error")
        for pr in probs:
            found[f"argocd:{name}:{pr}"] = {"kind": "argocd", "app": name, "problem": pr}

    if pods is None or apps is None:
        found["ops:kubectl-failed"] = {"kind": "ops", "what": "kubectl get pods/applications failed"}
    return found


def main():
    os.makedirs(DIR, exist_ok=True)
    now = time.time()
    first_run = not os.path.exists(os.path.join(DIR, "ledger.json"))
    ledger, batch = load("ledger.json", {}), load("batch.json", {"new": {}, "ongoing": {}})
    acks = {k: v for k, v in load("ack.json", {}).items() if ts(v.get("until", "1970-01-01T00:00") + ("" if "+" in v.get("until", "") else "+00:00")) > now}
    active = {k: v for k, v in issues(now).items() if not any(k.startswith(p) for p in acks)}

    new = {}
    for k in sorted(active):
        e = ledger.get(k)
        if e is None or now - e["last"] > QUIET:
            e = {"start": now}
            if not first_run:  # the first run only learns what is already broken
                new[k] = active[k]
        e["last"] = now
        ledger[k] = e
    ledger = {k: e for k, e in ledger.items() if now - e["last"] < 2 * QUIET}
    save("ledger.json", ledger)

    if new:
        batch["new"] = {k: dict(v, since=datetime.fromtimestamp(ledger[k]["start"], timezone.utc).strftime("%Y-%m-%dT%H:%MZ")) for k, v in new.items()}
    batch["ongoing"] = {k: v for k, v in active.items() if k not in batch["new"]}
    save("batch.json", batch)

    for k, v in sorted(batch["new"].items()):
        print(k, v["since"])


if __name__ == "__main__":
    main()
