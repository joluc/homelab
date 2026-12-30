# Homelab Architecture Guide

This document helps Claude Code understand the architecture, patterns, and conventions used in this homelab infrastructure.

## Overview

Self-hosted Kubernetes infrastructure running on hybrid cloud setup:
- **Control Plane**: K3s on VPS (16Gi RAM, amd64 — heavy workloads pinned here)
- **Workers**: 5x Raspberry Pi (1x Pi 5, 2x Pi 4, 2x Pi 3) + 1x amd64 laptop (redditcomp), on the LAN behind the Express-7 subnet router
- **Storage**: Synology DS918+ (always on)
- **Management**: GitOps with ArgoCD, Ansible for provisioning

### Hardware Inventory

| Node | Model | Arch | RAM | Storage | Tailscale IP | LAN IP |
|---|---|---|---|---|---|---|
| control-01 | VPS (netcup) | amd64 | 16 GB | — | 100.97.29.99 | 159.195.63.121 |
| pi-01 | Raspberry Pi 5 Model B Rev 1.0 | aarch64 | 8 GB | 459 GB SSD | — | 192.168.1.192 |
| pi-02 | Raspberry Pi 4 Model B Rev 1.2 | aarch64 | 2 GB | 59 GB SD | — | 192.168.1.184 |
| pi-03 | Raspberry Pi 4 Model B Rev 1.2 | aarch64 | 4 GB | 59 GB SD | — | 192.168.1.47 |
| pi-04 | Raspberry Pi 3 Model B Rev 1.2 | aarch64 | 1 GB | 29 GB SD | — | 192.168.1.175 |
| pi-05 | Raspberry Pi 3 Model B Plus Rev 1.3 | aarch64 | 1 GB | 59 GB SD | — | 192.168.1.209 |
| redditcomp | bluechip BUSINESSline laptop, i5-6200U (2C/4T) | amd64 | 8 GB | 256 GB SSD | — | 192.168.1.39 |

**Notes**: pi-05 is down and out of the cluster for now (node removed), it will come back. Pi 3 nodes (pi-04, pi-05) have only 1GB RAM — only schedule very lightweight workloads there. The Pis run Debian 13 (trixie) aarch64. redditcomp runs Ubuntu 24.04 amd64 on Ethernet (Wi-Fi 192.168.1.188 as fallback); it is the only amd64 worker, lid close is ignored, UFW is active with k3s rules from `04-install-k3s.yaml`. Worker DNS is pinned to the Express-7 and 1.1.1.1 by `01-prepare-nodes.yaml` (NetworkManager on the Pis, a static `/etc/resolv.conf` on redditcomp) so nodes never depend on AdGuard.

## Architecture Patterns

### Network Flow
```
Internet → Cloudflare DNS (*.joluc.de, DNS only) → Caddy on control-01 (host, TLS)
                                                      ↓ 127.0.0.1:30144 (Traefik NodePort)
                                              Traefik → Services
                                                      ↓
                                              Tailscale Mesh
                                                      ↓
                                         Raspberry Pi Workers (5x)
```

### Service Organization
```
kubernetes/
├── infrastructure/   # Core cluster services (ArgoCD, Traefik, OpenBao, Postgres, Redis)
├── observability/    # Monitoring stack (Prometheus, Grafana, OpenSearch, Jaeger, Pyroscope)
└── apps/            # User-facing applications (26+ services)
```

## Key Technologies

### Core Stack
- **Orchestration**: K3s (lightweight Kubernetes)
- **GitOps**: ArgoCD (automatic deployment from git)
- **Ingress**: Traefik (internal routing, HTTP only)
- **Edge Proxy**: Caddy on the control-01 host (TLS termination), see Edge and ServiceLB below
- **Network Mesh**: Tailscale (secure connectivity)
- **Provisioning**: Ansible

### Authentication & Security
- **Identity Provider**: Pocket ID (OIDC/OAuth2, auth.joluc.de)
- **Service Auth**: OAuth2-Proxy instances (JWT validation)
- **Secrets Management**: OpenBao (Vault fork, secrets.joluc.de)

### Observability (Signal Lab)
- **Metrics**: Prometheus + Thanos (long-term storage)
- **Visualization**: Grafana (multi-source dashboards) + Perses (GitOps dashboards)
- **Tracing**: Jaeger (distributed tracing) + OpenSearch (trace storage)
- **Profiling**: Pyroscope (continuous profiling)
- **Logs**: OpenSearch (log aggregation and search)

### Data Layer
- **Database**: PostgreSQL (shared, kubernetes/infrastructure/postgres)
- **Cache**: Redis (kubernetes/infrastructure/redis)
- **Object Storage**: Garage S3-compatible (kubernetes/infrastructure/garage)
- **Backups**: K8up (kubernetes/infrastructure/k8up)

### Applications
- **Automation**: n8n (workflow automation, n8n.joluc.de)
- **Home Automation**: Home Assistant (ha.joluc.de, hostNetwork enabled for WOL)
- **Photos**: Immich (photos.joluc.de, GPU transcoding)
- **Documents**: Paperless (docs.joluc.de)
- **Notes**: HedgeDoc (notes.joluc.de): custom URLs for logged-in users, guests edit only notes set to "Freely"
- **DNS**: AdGuard Home (dns.joluc.de, behind Pocket ID), the LAN resolver, see AdGuard below
- **Network**: UniFi Network app on the Express-7 gateway (local only, https://192.168.1.1; no public hostname), metrics via unpoller
- **Status**: Uptime Kuma (status.joluc.de)
- **Dashboard**: Homepage (home.joluc.de, Tailscale-only), config in values.yaml, widget keys from OpenBao via ESO
- **Gaming**: Minecraft Java (minecraft.joluc.de)
- **Email aliases**: addy.io (alias.joluc.de UI/API; mail on a separate alias domain, see Edge)
- **Inventory**: Homebox (stuff.joluc.de), Pocket ID only; OIDC creates accounts on first login, so the Pocket ID client's allowed groups decide who gets in. API keys (`hb_`) are refused on the public host; Bjørn uses his key "bjorn" (OpenBao `secret/apps/hermes-agent` `HOMEBOX_API_KEY`) via the in-cluster host `homebox-agent.internal` on Traefik, which passes only read/create/update of items, locations and tags (`templates/agent-route.yaml`); a NetworkPolicy admits only Traefik and Homepage
- **Subscriptions**: Wallos (subs.joluc.de), Pocket ID only, no auto-created users. `registration.php` and `api/users/register.php` are blocked at the ingress (the first account becomes admin); new accounts only via `kubectl -n wallos port-forward deploy/wallos 8282:80`. Bjørn (hermes-agent) adds and edits subscriptions with Jonathan's API key (OpenBao `secret/apps/hermes-agent` `WALLOS_API_KEY`) through the wrapper `files/wallos/subs.py` and the `subscriptions` skill; it goes through Traefik (`traefik.traefik.svc`, Host `subs.joluc.de`) because the ingress blocks `/api/admin/`, `/api/users/`, `/api/data/` and a NetworkPolicy only admits Traefik

## Code Conventions

### Helm Chart Structure
Each service follows this pattern:
```
kubernetes/apps/service-name/
├── Chart.yaml          # Helm chart metadata and dependencies
├── values.yaml         # Service configuration (secrets marked for override)
├── templates/          # Optional custom templates
└── README.md          # Optional service documentation
```

### Values File Pattern
- New services: no homelab-secrets file, secrets from OpenBao via an ExternalSecret (the ApplicationSet has `ignoreMissingValueFiles`). See `docs/adding-a-service.md`.
- Older services still use placeholder comments: `""  # will be overridden in homelab-secrets`, until migrated
- Resources always specified with requests and limits
- Ingress uses Traefik IngressClass (`ingressClassName: traefik`)
- Storage uses `local-path` storageClass for local volumes

### Common Patterns
```yaml
# Resource limits (adjust based on service needs)
resources:
  requests:
    cpu: 50m
    memory: 64Mi
  limits:
    cpu: 200m
    memory: 128Mi

# Ingress pattern
ingress:
  enabled: true
  className: traefik
  hosts:
    - host: ""  # will be overridden in homelab-secrets

# Persistence pattern
persistence:
  enabled: true
  storageClass: local-path
  size: 5Gi
```

## Authentication Architecture

### Pocket ID only (no local passwords)
- **Argo CD:** local `admin` off (`admin.enabled: "false"`), OIDC client + RBAC in homelab-secrets (only `auth@joluc.de` is admin). Break-glass: pause auto-sync of the `argocd` app, then set `admin.enabled=true` in `argocd-cm`.
- **Paperless:** regular login off, redirect to SSO, no signups; no user has a usable password (`/admin/` and the API would still take one). `/admin/` is Tailscale-only. Share links `/share/<slug>` stay public.
- **Nextcloud:** `hide_login_form`, no password reset (values `oidc-only.config.php`), user_oidc `allow_multiple_user_backends=0`. Local `admin` is disabled (`occ user:enable admin` to break glass), the `paperless` user has an unknown random password and is used only through an app password (paperless inbox sidecar). Share links `/s/` stay public.
- New local accounts in these apps must not get a known password; integrations use app passwords or API tokens.

### OIDC + JWT Flow
1. User accesses service (e.g., prometheus.joluc.de)
2. OAuth2-Proxy intercepts request
3. Redirects to Pocket ID (auth.joluc.de) if not authenticated
4. Pocket ID issues JWT token after successful login
5. OAuth2-Proxy validates JWT and proxies to upstream service
6. Service receives authenticated requests

### OAuth2-Proxy Pattern
Used to protect observability services:
- `oauth2-proxy/` - Protects Prometheus
- `oauth2-proxy-alertmanager/` - Protects Alertmanager
- `oauth2-proxy-thanos/` - Protects Thanos Query
- `apps/oauth2-proxy-adguard/` - AdGuard UI (its own login stays as a second layer)
- `apps/oauth2-proxy-addy/`, `apps/oauth2-proxy-website-preview/`
- `apps/oauth2-proxy-spliit/` - only group creation: a Traefik IngressRoute sends `/groups/create`, `/oauth2/` and tRPC `groups.create` to the proxy, the rest stays public. Keep IngressRoute `match` rules on one line: Traefik silently drops a rule with newlines and keeps routing the old way.

Common configuration:
```yaml
extraArgs:
  provider: oidc
  oidc-issuer-url: https://auth.joluc.de
  redirect-url: https://service.joluc.de/oauth2/callback
  cookie-secure: true
  cookie-samesite: lax
  email-domain: "*"
  upstream: http://backend-service.namespace.svc:port
```

## Deployment Workflow

### GitOps Process
1. Make changes to YAML files in this repo
2. Commit and push to git
3. ArgoCD automatically detects changes
4. Services are updated/deployed automatically
5. No manual helm/kubectl commands needed

### Infrastructure Setup (Ansible)
```bash
# One-time setup (already done)
ansible-playbook -i inventory playbooks/01-prepare-nodes.yaml
ansible-playbook -i inventory playbooks/02-setup-tailscale.yaml
ansible-playbook -i inventory playbooks/03-setup-gateway.yaml
ansible-playbook -i inventory playbooks/04-install-k3s.yaml
ansible-playbook -i inventory playbooks/05-install-argocd.yaml
ansible-playbook -i inventory playbooks/08-bootstrap-secrets.yaml  # bootstrap-tier Secrets (OpenBao seal key), values in secret.yaml
```

### Manual Operations
```bash
# Check ArgoCD app status
kubectl get applications -n argocd

# Force sync an application
kubectl patch application n8n -n argocd -p '{"metadata":{"annotations":{"argocd.argoproj.io/refresh":"normal"}}}' --type merge

# View helm releases
helm list -A

# Check pod status
kubectl get pods -A | grep service-name
```

## Resource Allocation Strategy

### Node Selectors
- Heavy/amd64-only workloads: `kubernetes.io/hostname: control-01` (Minecraft, Immich; OpenSearch runs one node on control-01 and one on pi-01)
- amd64-only custom images: `kubernetes.io/arch: amd64` (cph-metro-exporter, icebreaker-exporter)
- Default lightweight workloads: `node-role.kubernetes.io/worker: "true"` to spread across Pi workers
- Home Assistant requires `hostNetwork: true` for WOL functionality

### Edge and ServiceLB
- Caddy runs on the control-01 host (not in k8s), managed by `ansible/playbooks/03-setup-gateway.yaml` (group `gateways`). Pinned to 2.10.2 and held: 2.11.6+ caps request headers at 16 KiB and adds 1-minute idle timeouts, so upgrade deliberately.
- Caddy proxies to Traefik's web NodePort `127.0.0.1:30144` (pinned in `kubernetes/infrastructure/traefik/values.yaml`; loopback so sites don't depend on tailscaled). `kino`/`nas` go to `192.168.1.102` over the Tailscale subnet route. Add new hosts to the `subdomains` list in 03 and rerun it.
- DNS: one Cloudflare wildcard `*.joluc.de` → `159.195.63.121` (DNS only). `minecraft.joluc.de` has its own record (Java on 25565, not via Caddy).
- ServiceLB node pools: all nodes carry `svccontroller.k3s.cattle.io/enablelb=true`, the LAN workers also `lbpool=lan`. The Traefik Service has `lbpool: lan`, so its svclb (hostPort 80/443) stays off control-01 and Caddy owns those ports.
- **Rule:** any new `LoadBalancer` Service on port 80 or 443 must carry the label `svccontroller.k3s.cattle.io/lbpool: lan`. Without it, servicelb also puts it on control-01 and its hostPort DNAT silently steals Caddy's traffic.
- **Never remove the `enablelb` labels.** servicelb ignores nodes without the label, so its DaemonSets keep the `enablelb=true` selector and every svclb pod (Traefik, Minecraft) disappears. If they must go: remove all, then restart k3s on control-01.
- servicelb only redeploys a DaemonSet when the Service's annotations change, not its labels. When changing a pool label, also change an annotation.
- **In-cluster DNS override (live only, not in git):** ConfigMap `kube-system/coredns-custom`, key `joluc.server`, pins `auth.joluc.de` → `100.97.29.99` (control-01's Tailscale IP, Caddy listens there too) so in-cluster OIDC clients (oauth2-proxies, Grafana, ArgoCD) reach Pocket ID internally. It used to point at the IONOS gateway; forgetting it caused a 5-minute in-cluster auth outage on 2026-12-25. Update it if the edge moves again.
- History and verification: `docs/plans/caddy-to-control-01.md` (IONOS gateway retired 2026-12-25).
- **Tailscale-only UIs:** `argocd`, `secrets`, `home` (Homepage) and the n8n editor carry a Traefik `tailscale-only` ipAllowList (100.64.0.0/10, 192.168.1.0/24, `ipStrategy.depth: 1` = the client IP Caddy writes into X-Forwarded-For). n8n's `/webhook/`, `/webhook-waiting/`, `/form/`, `/form-waiting/` stay public. Clients reach them through AdGuard rewrites (git, `rewrites` in adguard-home values) to `100.97.29.99`; away from home that needs Tailscale split DNS `joluc.de` → `192.168.1.192`. The allowlist only holds while NodePorts stay off the public IP (`nodeport-addresses` in 04). Public probes expect 403 (blackbox `http_403`, Gatus `sites_403`); backend health is probed in-cluster.
- **SMTP (addy):** inbound :25 via `hostPort: 25` on the addy pod (pinned to control-01), outbound direct from control-01 (PTR = the MX host). Not a ServiceLB LoadBalancer: klipper's svclb masquerades the client IP even with `externalTrafficPolicy: Local` (seen as the svclb pod IP), which breaks SPF/DMARC checks and RBLs. The same applies to any service that needs real client IPs. The host's own Postfix must stay `loopback-only` (06), or it answers public SMTP with "relay access denied" when the addy pod is down. The alias domain and MX host are **never written to this public repo**: they live in homelab-secrets only. Plan/runbook: `docs/plans/addy-email-aliases.md`.

### Watchtower (outside monitoring)
- Gatus on the IONOS box `watch-01` (85.215.234.172), status page `https://watch.joluc.de` behind Caddy basic auth (user/password in the ansible secret.yaml; not Pocket ID, so it works when the cluster is down), own Cloudflare A record. Only the Watchdog push path is open, guarded by its bearer token. Independent of the cluster: other provider, network and DNS. Managed by `ansible/playbooks/07-setup-watchtower.yaml`; Gatus is built from the tagged source (no upstream binaries), pinned `gatus_version`, secrets in `/etc/gatus/env`.
- Checks: the same 29 sites as the in-cluster blackbox exporter (same healthy status codes, plus cert > 14 days), and control-01 ping, SSH, Minecraft, plus `k3s-api-not-public` (alerts if public :6443 opens again). Group `webhosting`: the netcup webhosting sites (+ joluc.de) and netcup mail (`mxe97a.netcup.net` 993/465/587 TLS); the same targets are blackbox probes `webhosting*` (label `group=webhosting`, excluded from `EndpointManyDown`). Uptime Kuma (`status.joluc.de`) is only the public status page for these sites, configured in its UI. No SMTP check: IONOS blocks outbound port 25 from watch-01; addy SMTP is covered by the in-cluster blackbox probe `addy-smtp`.
- Dead man's switch: Alertmanager routes the always-firing `Watchdog` alert (receiver `deadmans-switch`, in homelab-secrets) to Gatus every 2m. No push for 10m → Telegram alert from outside: cluster, Prometheus or Alertmanager is down.
- Alerts use Alertmanager's Telegram bot (`joluc_homelab_bot`, send-only). If that token is rotated, update both homelab-secrets and `gatus_telegram_token` in the ansible secret.yaml, then rerun 07.
- When adding a site to the blackbox probes, add it to `sites_2xx_3xx` / `sites_401` / `sites_403` in 07 as well.

### Flannel Networking
- VXLAN overlay runs over Tailscale mesh (`flannel-iface: tailscale0`)
- Control plane `node-ip: 100.97.29.99` (Tailscale IP, not public IP)
- Required so VXLAN tunnels route through Tailscale instead of public internet
- k3s API (:6443) is Tailscale-only (UFW in 06). kubectl uses `https://100.97.29.99:6443`, so the `homelab` Tailscale profile must be active.

### AdGuard is the LAN DNS (critical SPoF)
- The Express-7 DHCP hands out `192.168.1.192` (pi-01) as the only DNS. AdGuard runs there with `hostNetwork` (real client IPs, no servicelb), web UI on host port 3000 because servicelb's Traefik hostPort owns :80 on LAN nodes. If the pod or pi-01 is down, the house has no DNS. Quick rollback: set DNS back to Auto in the Express-7 network settings.
- Monitoring: adguard-exporter (own AdGuard user `exporter`, live in AdGuardHome.yaml, password in homelab-secrets), Grafana dashboard, alerts `AdGuardNotRunning`/`AdGuardProtectionDisabled`, blackbox probes `adguard-dns` (resolves) and `adguard-blocking` (doubleclick.net → 0.0.0.0).
- Work Macs with Cisco Umbrella bypass it, so test blocking from another device.

### Tailscale Topology (critical SPoF)
- **The Pi workers do NOT run Tailscale.** The UniFi **Express-7 gateway** (`192.168.1.1`, Tailscale IP `100.106.47.19`) is the **subnet router**, advertising `192.168.1.0/24` into the tailnet. All worker→control-plane connectivity depends on this one box's Tailscale tunnel.
- If Express-7's Tailscale tunnel wedges, every worker loses the control plane (`100.97.29.99` becomes unroutable) and goes NotReady — even though the Pis, LAN, and control plane are all individually healthy. "All workers down at once, control plane fine" → suspect Express-7 / Tailscale first.
- Liveness test for the subnet router: from control-01, `ping 100.106.47.19`. Console "Connected" status is NOT proof the data plane works. See `docs/incident-2026-11-tailscale-subnet-router.md` for the full recovery runbook.

### Storage Strategy
- **Local volumes**: `local-path` StorageClass for most services
- **Shared storage**: Synology NAS (always on)
- **Object storage**: Garage S3-compatible for backups and media
- **Database**: Shared PostgreSQL instance for multiple services

### Memory Guidelines
- Lightweight services: 64Mi request, 128Mi limit
- Standard services: 256Mi request, 512Mi limit
- Heavy services: 1Gi+ (OpenSearch 3Gi, Minecraft 2Gi heap/3Gi limit, Immich 2Gi)
- **VPS has 16Gi total** - typically runs at 85-90% memory. Check `kubectl top nodes` before adding heavy services.
- **Pi 3 nodes have 1GB RAM** - only very lightweight services (≤128Mi limit)

## Security Practices

### Network Security
- External traffic → Cloudflare → Caddy (TLS termination) → Traefik (internal routing)
- Tailscale mesh for secure node-to-node communication
- UFW firewall on all nodes
- Fail2ban for SSH protection
- SSH key-based auth only, root login disabled

### Secrets Management
- **OpenBao** (secrets.joluc.de, Tailscale/LAN only, Pocket ID login = admin) unseals itself: static seal with the key from Secret `openbao/openbao-seal-key` (ansible playbook 08, value in the gitignored secret.yaml and the password manager). The old Shamir unseal keys are recovery keys (password manager only). Runs on pi-01, storage in the shared Postgres.
- **External Secrets Operator** (kubernetes/infrastructure/external-secrets) reads OpenBao via `ClusterSecretStore openbao` (kubernetes auth, role `eso`, read-only `secret/data/*`). Migration off homelab-secrets: `docs/plans/openbao-external-secrets.md`.
- OpenBao (Vault fork) for secret storage (secrets.joluc.de)
- External Secrets Operator pattern (if implemented)
- Never commit secrets to git (use placeholder comments)
- Secrets injected via environment variables or mounted files

### Authentication
- Pocket ID (OIDC provider) for SSO across services
- OAuth2-Proxy for protecting web UIs
- JWT tokens for stateless authentication
- Admin access to critical services protected by auth

## Common Tasks

### Adding a New Service
Full walkthrough (hostname, Caddy, secrets via OpenBao/ESO, probes): `docs/adding-a-service.md`.
1. Create directory: `kubernetes/apps/new-service/`
2. Add `Chart.yaml` with helm dependencies
3. Add `values.yaml` with configuration
4. Mark secrets with override comments
5. Set appropriate resource limits
6. Configure ingress with Traefik
7. Commit and push - ArgoCD handles deployment

### Updating a Service
1. Edit `values.yaml` or `Chart.yaml`
2. Commit and push changes
3. ArgoCD auto-syncs (or manual sync if needed)

### Adding OAuth2 Protection
1. Copy pattern from `kubernetes/observability/oauth2-proxy/`
2. Update service-specific values (redirect-url, upstream)
3. Deploy alongside the service

### Troubleshooting
```bash
# Check pod logs
kubectl logs -n namespace pod-name

# Describe pod for events
kubectl describe pod -n namespace pod-name

# Check ingress configuration
kubectl get ingress -n namespace

# Check ArgoCD sync status
kubectl get application service-name -n argocd -o yaml

# View ArgoCD logs
kubectl logs -n argocd deployment/argocd-application-controller
```

## Resource Links

`docs/` is gitignored: these exist only in the local checkout.

### Documentation
- [Security Summary](docs/SECURITY-SUMMARY.md) - Security overview
- [Security Report](docs/SECURITY-REPORT.md) - Complete security audit
- [Services Quick Reference](docs/SERVICES-QUICK-REF.md) - All service URLs and configs
- [OpenBao + ESO plan](docs/plans/openbao-external-secrets.md) - Secret management: OpenBao, External Secrets Operator, migration off homelab-secrets
- [Network Architecture](docs/network/README.md) - Network topology and routing

### Important Files
- `ansible/inventory/hosts.yaml` - Infrastructure inventory
- `kubernetes/bootstrap/` - ArgoCD bootstrap configuration
- `.github/workflows/` - CI/CD automation (if present)

## Design Principles

1. **GitOps First**: All changes via git commits, ArgoCD handles deployment
2. **Resource Efficiency**: Optimize for Raspberry Pi constraints (memory, storage)
3. **Observability**: Comprehensive monitoring, tracing, and profiling (Signal Lab)
4. **Security**: Defense in depth (network, application, auth layers)
5. **Simplicity**: Choose lightweight alternatives (Pocket ID over Keycloak)
6. **Documentation**: Keep docs up to date with architecture changes
7. **Automation**: Use n8n for workflow automation, Ansible for provisioning

## Notes for Claude Code

- Always check existing patterns before creating new configurations
- Resource limits are critical due to Raspberry Pi constraints
- Secrets are managed separately - never expose in values.yaml
- Traefik is internal routing only; Caddy on the control-01 host handles TLS
- Home Assistant needs special `hostNetwork: true` for WOL
- Heavy workloads (Minecraft, Immich, OpenSearch) need node selectors
- ArgoCD is the source of truth for deployments - avoid manual kubectl apply
- When adding auth, follow OAuth2-Proxy pattern from observability services
- All external services should have descriptive URLs (*.joluc.de)
- Consider memory impact when adding new services
