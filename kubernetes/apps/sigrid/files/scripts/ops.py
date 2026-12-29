#!/usr/bin/env python3
"""sigrid-ops: the only component that changes the cluster on Sigrid's behalf. No AI.

Sigrid writes requests to OPS_DIR/requests/<name>.json; results go to OPS_DIR/done/<name>.json.

Free actions (run immediately):
  {"action": "restart", "kind": "deployment|statefulset|daemonset", "namespace": "...", "name": "..."}
  {"action": "delete_pod", "namespace": "...", "name": "..."}
  {"action": "argocd_sync", "app": "..."}
  {"action": "argocd_refresh", "app": "..."}
Confirm actions (the broker sends Jonathan a 4-char code via Telegram; Sigrid never sees it):
  {"action": "scale", "kind": "deployment|statefulset", "namespace": "...", "name": "...", "replicas": 0..10}
  {"action": "cordon" | "uncordon" | "drain", "node": "..."}
  {"action": "delete_job", "namespace": "...", "name": "..."}
  {"action": "rollout_undo", "kind": "deployment|statefulset|daemonset", "namespace": "...", "name": "..."}
  then {"action": "confirm", "code": "K7Q2"} with the code Jonathan typed.
Alertmanager (only the broker can reach it; a NetworkPolicy blocks Sigrid):
  every 30s the broker writes OPS_DIR/state/alerts.json and state/silences.json for Sigrid to read.
  {"action": "silence", "matchers": {"alertname": "...", "namespace": "..."}, "hours": 4, "reason": "..."}
     exact-match labels only, alertname required; up to 24h free (Jonathan is notified), 24h-7d needs a code.
  {"action": "unsilence", "id": "..."}   only silences created by Sigrid.
At most 2 restarts/pod deletions per workload in 6h.
Never: Secrets, deleting PVCs/namespaces/nodes, RBAC, anything in PROTECTED_NAMESPACES.
Only the broker's own service account (RBAC) can do these verbs at all.
"""

from __future__ import annotations

import glob
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time
import urllib.parse
import urllib.request

OPS_DIR = os.environ.get("OPS_DIR", "/data/ops")
REQ, DONE, PENDING = (os.path.join(OPS_DIR, d) for d in ("requests", "done", "pending"))
KUBECTL = os.environ.get("KUBECTL", "kubectl")
KEY = os.environ.get("OPS_KEY", "").encode()
PROTECTED = {n.strip() for n in os.environ.get("PROTECTED_NAMESPACES", "").split(",") if n.strip()}
NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
FREE = {"restart", "delete_pod", "argocd_sync", "argocd_refresh", "silence", "unsilence"}
AM = os.environ.get("ALERTMANAGER_URL", "http://kube-prometheus-stack-alertmanager.kube-prometheus-stack:9093")
STATE = os.path.join(OPS_DIR, "state")
LABEL_VALUE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,128}$")
LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
CONFIRM = {"scale", "cordon", "uncordon", "drain", "delete_job", "rollout_undo"}
KINDS = {"deployment", "statefulset", "daemonset"}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def telegram(text: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_ALLOWED_USERS", "").split(",")[0].strip()
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
    for _ in range(3):
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).read()
            return
        except Exception as e:  # noqa: BLE001
            log(f"telegram failed: {e.__class__.__name__}")
            time.sleep(3)


def kubectl(*args: str) -> str:
    r = subprocess.run([KUBECTL, *args], capture_output=True, text=True, timeout=300)
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0:
        raise RuntimeError(out[-500:])
    return out[-1500:]


def am(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(AM + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=15) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def snapshot() -> None:
    os.makedirs(STATE, exist_ok=True)
    alerts = am("GET", "/api/v2/alerts?active=true&silenced=false&inhibited=false")
    sil = [{"id": x["id"], "matchers": x["matchers"], "endsAt": x["endsAt"], "createdBy": x.get("createdBy"),
            "comment": x.get("comment", "")[:200]} for x in am("GET", "/api/v2/silences") if x["status"]["state"] == "active"]
    for name, obj in (("alerts.json", alerts), ("silences.json", sil)):
        tmp = os.path.join(STATE, name + ".tmp")
        json.dump(obj, open(tmp, "w"))
        os.replace(tmp, os.path.join(STATE, name))


def check_silence(req: dict) -> float:
    m = req.get("matchers")
    if not isinstance(m, dict) or "alertname" not in m or not 1 <= len(m) <= 5:
        raise ValueError("matchers must be a dict with alertname and at most 5 labels")
    for k, v in m.items():
        if not LABEL_NAME.match(str(k)) or not LABEL_VALUE.match(str(v)):
            raise ValueError(f"invalid matcher {k}")
    hours = float(req.get("hours", 0))
    if not 0.25 <= hours <= 168:
        raise ValueError("hours must be 0.25..168")
    if not str(req.get("reason", "")).strip():
        raise ValueError("a reason is required")
    return hours


def check_names(req: dict) -> None:
    for k in ("namespace", "name", "node", "app"):
        if k in req and not NAME.match(str(req[k])):
            raise ValueError(f"invalid {k}")
    if req.get("namespace") in PROTECTED:
        raise ValueError(f"namespace {req['namespace']} is protected")
    if "kind" in req and req["kind"] not in KINDS:
        raise ValueError("invalid kind")


def describe(req: dict) -> str:
    a = req["action"]
    if a in ("cordon", "uncordon", "drain"):
        return f"{a} node {req['node']}"
    if a == "scale":
        return f"scale {req['kind']} {req['namespace']}/{req['name']} to {req['replicas']} replicas"
    if a == "delete_job":
        return f"delete job {req['namespace']}/{req['name']}"
    if a == "rollout_undo":
        return f"roll back {req['kind']} {req['namespace']}/{req['name']} to the previous version"
    if a == "silence":
        labels = ", ".join(f"{k}={v}" for k, v in req["matchers"].items())
        return f"silence {labels} for {req['hours']:g}h"
    return a


def execute(req: dict) -> str:
    a = req["action"]
    if a == "restart":
        return kubectl("-n", req["namespace"], "rollout", "restart", f"{req['kind']}/{req['name']}")
    if a == "delete_pod":
        return kubectl("-n", req["namespace"], "delete", "pod", req["name"], "--wait=false")
    if a == "argocd_sync":
        return kubectl("-n", "argocd", "patch", "application", req["app"], "--type", "merge",
                       "-p", json.dumps({"operation": {"initiatedBy": {"username": "sigrid"}, "sync": {}}}))
    if a == "argocd_refresh":
        return kubectl("-n", "argocd", "annotate", "application", req["app"], "argocd.argoproj.io/refresh=hard", "--overwrite")
    if a == "scale":
        n = int(req["replicas"])
        if not 0 <= n <= 10:
            raise ValueError("replicas must be 0..10")
        return kubectl("-n", req["namespace"], "scale", f"{req['kind']}/{req['name']}", f"--replicas={n}")
    if a in ("cordon", "uncordon"):
        return kubectl(a, req["node"])
    if a == "drain":
        return kubectl("drain", req["node"], "--ignore-daemonsets", "--delete-emptydir-data", "--timeout=240s")
    if a == "delete_job":
        return kubectl("-n", req["namespace"], "delete", "job", req["name"], "--wait=false")
    if a == "rollout_undo":
        return kubectl("-n", req["namespace"], "rollout", "undo", f"{req['kind']}/{req['name']}")
    if a == "silence":
        hours = check_silence(req)
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        r = am("POST", "/api/v2/silences", {
            "matchers": [{"name": k, "value": str(v), "isRegex": False, "isEqual": True} for k, v in req["matchers"].items()],
            "startsAt": iso(now), "endsAt": iso(now + hours * 3600), "createdBy": "sigrid", "comment": str(req["reason"])[:300]})
        telegram(f"🔕 Sigrid silenced {describe(req)[8:]}\nWhy: {str(req['reason'])[:300]}\nTo lift it, tell Sigrid \"unsilence\".")
        snapshot()
        return f"silence {r.get('silenceID')}"
    if a == "unsilence":
        sid = str(req.get("id", ""))
        if not re.fullmatch(r"[0-9a-f-]{36}", sid):
            raise ValueError("invalid silence id")
        sil = am("GET", f"/api/v2/silence/{sid}")
        if sil.get("createdBy") != "sigrid":
            raise ValueError("only silences created by Sigrid can be lifted")
        am("DELETE", f"/api/v2/silence/{sid}")
        telegram(f"🔔 Sigrid lifted a silence: {', '.join(m['name'] + '=' + m['value'] for m in sil.get('matchers', []))}")
        snapshot()
        return f"silence {sid} expired"
    raise ValueError("unknown action")


def limit_restarts(req: dict) -> None:
    """At most 2 restarts/pod deletions per workload in 6h: if that didn't fix it, a restart is not the fix."""
    path = os.path.join(OPS_DIR, "restarts.json")
    try:
        hist = {k: [t for t in v if time.time() - t < 6 * 3600] for k, v in json.load(open(path)).items()}
    except (OSError, ValueError):
        hist = {}
    name = req["name"] if req["action"] == "restart" else re.sub(r"(-[a-z0-9]{8,10})?-[a-z0-9]{5}$", "", req["name"])
    key = f"{req['namespace']}/{name}"
    if len(hist.get(key, [])) >= 2:
        raise ValueError(f"{key} was already restarted twice in 6h; find the real fix")
    hist.setdefault(key, []).append(time.time())
    json.dump({k: v for k, v in hist.items() if v}, open(path, "w"))


def code_hash(code: str) -> str:
    return hmac.new(KEY, code.encode(), hashlib.sha256).hexdigest()


def handle(req: dict) -> str:
    a = req.get("action")
    if a == "confirm":
        if not KEY:
            return "rejected: broker has no OPS_KEY"
        code = str(req.get("code", "")).strip().upper()
        fails_path = os.path.join(OPS_DIR, "confirm-failures.json")
        try:
            fails = [t for t in json.load(open(fails_path)) if time.time() - t < 86400]
        except (OSError, ValueError):
            fails = []
        if len(fails) >= 5:
            return "rejected: confirmations locked after 5 wrong codes today"
        h = code_hash(code)
        for f in glob.glob(os.path.join(PENDING, "*.json")):
            p = json.load(open(f))
            if p.get("code_hmac") == h and time.time() - p.get("created", 0) < 3600:
                os.remove(f)
                out = execute(p["request"])
                telegram(f"✅ Done: {describe(p['request'])}")
                return f"confirmed and executed: {out[:300]}"
        fails.append(time.time())
        json.dump(fails, open(fails_path, "w"))
        if len(fails) >= 5:
            telegram("⚠️ Sigrid's confirmations are locked for 24h: 5 wrong codes today. If that wasn't you, check Sigrid.")
        return "rejected: no pending action with this code (codes expire after 1 hour)"
    if a not in FREE | CONFIRM:
        return "rejected: action not allowed"
    check_names(req)
    long_silence = a == "silence" and check_silence(req) > 24
    if a in ("restart", "delete_pod"):
        limit_restarts(req)
    if a in FREE and not long_silence:
        out = execute(req)
        return f"done: {out[:300]}"
    if not KEY:
        return "rejected: broker has no OPS_KEY"
    code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
    os.makedirs(PENDING, exist_ok=True)
    pid = f"{int(time.time())}-{secrets.token_hex(3)}"
    clean = {k: req[k] for k in ("action", "kind", "namespace", "name", "node", "replicas", "matchers", "hours", "reason") if k in req}
    json.dump({"id": pid, "code_hmac": code_hash(code), "created": time.time(), "request": clean},
              open(os.path.join(PENDING, pid + ".json"), "w"))
    reason = str(req.get("reason", ""))[:300]
    telegram(f"🔐 Sigrid wants to: {describe(clean)}\n{('Why: ' + reason) if reason else ''}\n\nTo allow it, reply to Sigrid:  confirm {code}\n(valid for 1 hour)")
    return "waiting for Jonathan's confirmation (code sent via Telegram)"


def main() -> None:
    for d in (REQ, DONE, PENDING):
        os.makedirs(d, exist_ok=True)
    log(f"sigrid-ops ready, protected namespaces: {sorted(PROTECTED)}")
    last_snap = 0.0
    while True:
        if time.time() - last_snap > 30:
            try:
                snapshot()
            except Exception as e:  # noqa: BLE001
                log(f"alertmanager snapshot failed: {e.__class__.__name__}")
            last_snap = time.time()
        for f in sorted(glob.glob(os.path.join(REQ, "*.json")))[:20]:
            try:
                req = json.load(open(f))
                status = handle(req)
            except Exception as e:  # noqa: BLE001
                req, status = locals().get("req", {}), f"error: {str(e)[:300]}"
            log(f"{os.path.basename(f)}: {req.get('action')} -> {status[:160]}")
            req.update(status=status, processed=time.strftime("%Y-%m-%dT%H:%M:%S"))
            json.dump(req, open(os.path.join(DONE, os.path.basename(f)), "w"), indent=1)
            os.remove(f)
        time.sleep(5)


if __name__ == "__main__":
    main()
