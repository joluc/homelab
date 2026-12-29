# Homelab

My self-hosted infrastructure, fully managed with GitOps. Kubernetes (K3s) orchestrates everything, Ansible provisions the nodes, and ArgoCD keeps it all in sync.

## Architecture

```
Internet → Cloudflare DNS → Caddy (on control-01) → K3s (Control Plane VPS)
                                                      ↓
                                              Tailscale Mesh
                                                      ↓
                                     Workers (Raspberry Pis + amd64 laptop)
```

## Stack

- **Infrastructure**: Ansible, K3s, ArgoCD
- **Networking**: Tailscale, Caddy, Traefik
- **Observability**: Prometheus, Grafana, OpenSearch, Jaeger
- **Security**: UFW, fail2ban, Tailscale ACLs, audit logging

## Structure

```
ansible/          # Node provisioning & K3s setup
kubernetes/
├── infrastructure/   # Core services (ArgoCD, Traefik, OpenBao, Postgres, Redis, Garage, K8up)
├── observability/    # Monitoring stack
└── apps/             # Applications
```

## Usage

```bash
# 1. Provision nodes
cd ansible
ansible-playbook -i inventory playbooks/01-prepare-nodes.yaml
ansible-playbook -i inventory playbooks/02-setup-tailscale.yaml
ansible-playbook -i inventory playbooks/03-setup-gateway.yaml
ansible-playbook -i inventory playbooks/04-install-k3s.yaml
ansible-playbook -i inventory playbooks/05-install-argocd.yaml

# 2. ArgoCD syncs everything else from this repo
```

## Security

The infrastructure is hardened following security best practices:

- **SSH**: Key-based auth only, root login disabled, fail2ban protection
- **Firewall**: UFW enabled with IP allowlisting
- **Network Isolation**: Tailscale ACLs restrict cross-network access
- **Monitoring**: audit logging, security scanning, intrusion detection


## License

MIT
