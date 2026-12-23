#!/usr/bin/env bash
# Run the read-only mailbox census as a Job on control-01 and copy the results here.
#
#   ./run.sh               full census incl. content samples
#   MODE=quick ./run.sh    only latency, quota and folder stats (minutes)
#   ./run.sh --local       run on this machine instead (compare connection speed)
#   SCRIPT=tickets.py ./run.sh   ticket mails (PDF/pkpass) only
#   SCRIPT=dryrun.py ./run.sh    dry run of the butler rules (plan.jsonl, nothing changed)
#
# The IMAP password is asked once and stored as Secret hermes-agent/mail-census-imap.
set -euo pipefail

cd "$(dirname "$0")"
KUBECONFIG_FILE="${KUBECONFIG_FILE:-$HOME/.kube/homelab.yaml}"
CONTEXT="${CONTEXT:-homelab}"
NS=hermes-agent
IMAP_USER="${IMAP_USER:?set IMAP_USER, e.g. you@example.com}"
export MODE="${MODE:-full}"
export SAMPLE_SENDERS="${SAMPLE_SENDERS:-300}"
export EXECUTE="${EXECUTE:-0}"
export SCRIPT="${SCRIPT:-census.py}"
export RUN_ID="$(date +%Y%m%d-%H%M%S)"
k() { kubectl --kubeconfig "$KUBECONFIG_FILE" --context "$CONTEXT" "$@"; }

if [[ "${1:-}" == "--local" ]]; then
  read -rsp "IMAP password for $IMAP_USER: " IMAP_PASSWORD; echo
  IMAP_USER="$IMAP_USER" IMAP_PASSWORD="$IMAP_PASSWORD" OUTPUT_DIR="./census-out/local-$RUN_ID" \
    python3 -I census.py
  exit
fi

if ! k -n "$NS" get secret mail-census-imap >/dev/null 2>&1; then
  read -rsp "IMAP password for $IMAP_USER: " IMAP_PASSWORD; echo
  k -n "$NS" create secret generic mail-census-imap \
    --from-literal=IMAP_USER="$IMAP_USER" --from-literal=IMAP_PASSWORD="$IMAP_PASSWORD" >/dev/null
  unset IMAP_PASSWORD
  echo "created secret $NS/mail-census-imap"
fi

k -n "$NS" create configmap mail-census-script --from-file=census.py --from-file=tickets.py --from-file=dryrun.py --from-file=backup.py --from-file=execute.py \
  --dry-run=client -o yaml | k apply -f - >/dev/null
envsubst '${RUN_ID} ${MODE} ${SAMPLE_SENDERS} ${SCRIPT} ${EXECUTE}' < job.yaml | k apply -f -

echo "waiting for pod..."
k -n "$NS" wait --for=condition=Ready pod -l job-name="mail-census-$RUN_ID" --timeout=180s >/dev/null || true
k -n "$NS" logs -f "job/mail-census-$RUN_ID" || true

# Copy results through the hermes pod (same PVC).
mkdir -p "census-out/$RUN_ID"
k -n "$NS" exec deploy/hermes-agent -- tar -C "/opt/data/butler/census/$RUN_ID" -cf - . \
  | tar -C "census-out/$RUN_ID" -xf -
echo "results: $(pwd)/census-out/$RUN_ID"
