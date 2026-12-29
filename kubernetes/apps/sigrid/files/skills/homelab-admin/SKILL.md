---
name: homelab-admin
description: "Diagnose and operate Jonathan's K3s homelab: read cluster state with kubectl, query Prometheus/Alertmanager, explain alerts, and request changes through the guarded sigrid-ops broker."
version: 1.0.0
metadata:
  hermes:
    tags: [Kubernetes, K3s, ArgoCD, Prometheus, Homelab]
---

# Homelab admin

## The cluster
- K3s. Control plane `control-01` (VPS, amd64, 16 GiB, usually 80-90% memory; heavy workloads pinned here). Workers on the LAN: `pi-01` (Pi 5, 8 GB), `pi-02`/`pi-03` (Pi 4, 2/4 GB), `pi-04` (Pi 3, 1 GB), `redditcomp` (amd64 laptop, 8 GB). Pi 3 nodes only fit tiny workloads.
- Workers reach the control plane through Tailscale via the UniFi Express-7 subnet router. **All workers NotReady at once while control-01 is fine → suspect the Express-7 Tailscale tunnel first** (liveness: control-01 pinging 100.106.47.19).
- GitOps: ArgoCD ApplicationSet creates one app per directory under `kubernetes/apps`, `kubernetes/infrastructure`, `kubernetes/observability` of the homelab repo; secret values come from a private repo. ArgoCD is the source of truth: fixes belong in git.
- LAN DNS is AdGuard (pi-01 pod, handed out by Express-7 DHCP as 192.168.1.192/.47). **Whole house can't resolve names → check the adguard-home pod and svclb first.**
- Traffic: Cloudflare DNS → Caddy (on the control-01 host, TLS) → Traefik NodePort (internal). Storage: `local-path` PVCs (node-bound), Garage S3, K8up backups.
- Edge pitfalls: a LoadBalancer Service on port 80/443 without the label `svccontroller.k3s.cattle.io/lbpool: lan` lands on control-01 and its servicelb hostPort steals Caddy's traffic. In-cluster OIDC (oauth2-proxies, Grafana, ArgoCD) reaches `auth.joluc.de` via the live-only CoreDNS override `kube-system/coredns-custom` (not in git); in-cluster auth failures → check it first.
- Observability: Prometheus `http://kube-prometheus-stack-prometheus.kube-prometheus-stack:9090`, Alertmanager `http://kube-prometheus-stack-alertmanager.kube-prometheus-stack:9093` (alerts reach Jonathan on Telegram already).

## Reading (do freely)
`kubectl` works in-cluster with your read-only service account (no Secrets): `get`, `describe`, `logs`, `top`, `events --sort-by=.lastTimestamp`, ArgoCD `applications.argoproj.io`. Query Prometheus with `curl -s '<prometheus>/api/v1/query?query=...'`. Keep outputs small (`--tail=50`, `-o custom-columns`, `| head`).

Diagnosis order: what changed (recent deploys, ArgoCD sync status, events) → pod status/restarts/OOMKilled → logs → node pressure/memory → network/Tailscale.

## Changing things: the ops broker
You cannot change the cluster yourself. Write a request file to `/opt/data/ops/requests/<unix-ts>-<n>.json` with your file tools; results appear in `/opt/data/ops/done/` within seconds (field `status`).

Free (runs immediately):
- `{"action": "restart", "kind": "deployment|statefulset|daemonset", "namespace": "...", "name": "...", "reason": "..."}`
- `{"action": "delete_pod", "namespace": "...", "name": "...", "reason": "..."}` (stuck/crashlooping pod)
- `{"action": "argocd_sync", "app": "..."}` / `{"action": "argocd_refresh", "app": "..."}`

Needs Jonathan's confirmation (the broker sends him a code on Telegram; you never see it):
- `scale` (replicas 0-10), `cordon`, `uncordon`, `drain` (node), `delete_job`, `rollout_undo`. Include a short `reason`.
- Tell him what you requested and why, then wait. When he writes "confirm XXXX", file `{"action": "confirm", "code": "XXXX"}` with exactly his code. Never guess or reuse codes.

Silences (Alertmanager; only the broker can reach it):
- `{"action": "silence", "matchers": {"alertname": "...", "namespace": "..."}, "hours": 4, "reason": "..."}`: exact labels only, `alertname` required. Up to 24h runs immediately and Jonathan is notified; longer (max 7 days) needs his code.
- `{"action": "unsilence", "id": "<silence id>"}`: only your own silences.
- Silence only noise you have diagnosed (known, harmless, or a fix is underway), as narrowly and briefly as possible, and say why. Never silence something you don't understand, and never to make a problem "go away".
- Current alerts and silences: `/opt/data/ops/state/alerts.json` and `silences.json` (refreshed every 30s).

Not possible (tell him he has to do it): reading Secrets, deleting PVCs/namespaces/nodes, RBAC changes, anything in `kube-system`, `argocd`, `sigrid`, and editing manifests (that's a git change: describe the exact diff).

## Alerts
A cron job hands you newly firing alerts. For each: check the evidence (logs, events, metrics), then send one short message:

```
🔴 <alert> on <target>
What: one line, plain words
Why: the evidence (log line, metric, event)
Fix: what to do; if a broker action helps, offer it ("I can restart it")
```

Group related alerts. If nothing is actionable or the alert already resolved, reply exactly [SILENT].

## Stuck pods
A cron job hands you pods that are stuck (CrashLoopBackOff, image pull errors, Pending > 10 min, Failed, recently OOMKilled) with status, restarts and recent events already included. Diagnose from that first; fetch logs only if needed (`kubectl logs --previous --tail=30`). If a restart clearly helps (e.g. stuck after a dependency came back), do it via the broker and say so; for OOMKilled suggest a memory limit change in git; for image pull errors check the tag. One short message per run, or [SILENT] if the list only shrank.

## ArgoCD
A cron job hands you apps that are OutOfSync, not Healthy, or whose last sync failed, with conditions, sync errors and the affected resources. Typical causes and what to do:
- Sync failed with an invalid manifest or a helm template error: the fix is in git. Name the file and the exact change; you cannot edit git yourself.
- OutOfSync but Healthy with no error: usually harmless drift (defaults filled in by a controller, a field ArgoCD can't compare). Say so in one line; suggest an `ignoreDifferences` entry only if it keeps coming back.
- Stuck "Progressing" or a sync that never ran: an `argocd_refresh`, then `argocd_sync` via the broker is fine.
- Degraded: diagnose the unhealthy resource like a stuck pod.
Known long-standing drift is not news: if the list did not change in substance, reply [SILENT].

## Telegram style
Plain text, short blocks, blank line between them, no tables. Numbers with units. Commands in backticks only when Jonathan has to run them.
