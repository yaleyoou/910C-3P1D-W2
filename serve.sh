#!/usr/bin/env bash
# Start the PD-offload serving cluster (Master + P + D + Proxy) and leave it running
# without executing any benchmark/replay. Stop later with: bash stop.sh
#
# Usage:
#   bash serve.sh B3P3D_3T
#   bash serve.sh B3P3D_3T my_tag
set -euo pipefail
[[ -d /home/miniconda3/bin ]] && export PATH="/home/miniconda3/bin:$PATH"
cd "$(dirname "$0")"; base=$PWD
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}

group=${1:?CASE (e.g. B3P3D_3T)}
tag=${2:-serve_$(date +%Y%m%d_%H%M%S)}

[[ $group =~ ^[A-Za-z0-9_-]+$ && $tag =~ ^[A-Za-z0-9_-]+$ ]]
awk -v g="$group" '$1 !~ /^#/ && $1 != "case" && $1==g{found=1}END{exit !found}' cases.tsv || {
  echo "Unknown case '$group' in cases.tsv" >&2; exit 1
}

roles=(p1)
hosts=(localhost)
p_addrs=("$P1:8100")
if [[ -n ${P2:-} ]]; then roles+=(p2); hosts+=("${SSH_P2:-$P2}"); p_addrs+=("$P2:8100"); fi
if [[ -n ${P3:-} ]]; then roles+=(p3); hosts+=("${SSH_P3:-$P3}"); p_addrs+=("$P3:8100"); fi
if [[ -n ${P4:-} ]]; then roles+=(p4); hosts+=("${SSH_P4:-$P4}"); p_addrs+=("$P4:8100"); fi
p_cnt=${#p_addrs[@]}
d_addrs=("$D:8200")
roles+=(d); hosts+=("${SSH_D:-$D}")
if [[ -n ${D2:-} ]]; then roles+=(d2); hosts+=("${SSH_D2:-$D2}"); d_addrs+=("$D2:8200"); fi
if [[ -n ${D3:-} ]]; then roles+=(d3); hosts+=("${SSH_D3:-$D3}"); d_addrs+=("$D3:8200"); fi
d_cnt=${#d_addrs[@]}
n_nodes=${#roles[@]}
name=glm52-3p1d
dkr=(docker)
[[ -z ${DOCKER_HOST:-} ]] || dkr=(docker -H "$DOCKER_HOST")

on() {
  local i=$1; shift
  if [[ $i == 0 ]]; then "$@"; else ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" "$(printf '%q ' "$@")"; fi
}
for ((i=1; i<n_nodes; i++)); do
  if ! ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" true 2>/dev/null; then
    echo "Passwordless SSH from P1 to ${roles[$i]} (${hosts[$i]}) failed." >&2
    exit 1
  fi
done

NEED_SUDO_PASS=0
for ((i=0; i<n_nodes; i++)); do
  if ! on "$i" sh -c '[ "$(id -u)" = 0 ] || sudo -n true' >/dev/null 2>&1; then
    NEED_SUDO_PASS=1
    break
  fi
done
SUDO_PASS=${SUDO_PASS:-}
if ((NEED_SUDO_PASS)) && [[ -z $SUDO_PASS ]]; then
  if [[ -r /dev/tty ]]; then
    read -rsp "Enter sudo password for $(whoami) (shared across $n_nodes nodes): " SUDO_PASS </dev/tty
    echo >/dev/tty
  else
    read -rsp "Enter sudo password for $(whoami): " SUDO_PASS
    echo >&2
  fi
fi

as_root() {
  if [[ $EUID -eq 0 ]]; then
    "$@"
  elif ((NEED_SUDO_PASS == 0)) && sudo -n true 2>/dev/null; then
    sudo -n -- "$@"
  else
    printf '%s\n' "$SUDO_PASS" | sudo -k -S -p '' -- "$@"
  fi
}
on_root() {
  local i=$1; shift
  if [[ $i == 0 ]]; then
    as_root "$@"
  elif ((NEED_SUDO_PASS == 0)); then
    ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" "if [ \"\$(id -u)\" = 0 ]; then $(printf '%q ' "$@"); else sudo -n -- $(printf '%q ' "$@"); fi"
  else
    printf '%s\n' "$SUDO_PASS" | ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" \
      "if [ \"\$(id -u)\" = 0 ]; then cat >/dev/null; $(printf '%q ' "$@"); elif sudo -n true 2>/dev/null; then cat >/dev/null; sudo -n -- $(printf '%q ' "$@"); else sudo -k -S -p '' -- $(printf '%q ' "$@"); fi"
  fi
}
ready() {
  local url=$1
  for j in {1..450}; do
    if curl --noproxy '*' -fsS --max-time 5 "$url" >/dev/null 2>&1; then return; fi
    sleep 8
  done
  echo "Readiness timed out: $url" >&2; return 1
}

for ((i=0; i<n_nodes; i++)); do
  on_root "$i" true
done

echo "=== Starting serving cluster: case=$group tag=$tag topology=${p_cnt}P[DP${P_DP:-1}xTP$((16/${P_DP:-1}))]+${d_cnt}D[DP${D_DP:-1}xTP$((16/${D_DP:-1}))] ==="
for ((i=0; i<n_nodes; i++)); do
  on "$i" test -s "$base/node.sh"
  on "$i" test -s "$base/cluster.env"
  local_hash=$(sha256sum cluster.env cases.tsv | cut -d' ' -f1)
  host_hash=$(on "$i" sha256sum "$base/cluster.env" "$base/cases.tsv" | cut -d' ' -f1)
  test "$local_hash" = "$host_hash" || { echo "cluster.env or cases.tsv differs on ${roles[$i]}" >&2; exit 1; }
  on_root "$i" bash "$base/node.sh" check "${roles[$i]}" "$group"
  if on_root "$i" "${dkr[@]}" inspect "$name" >/dev/null 2>&1; then
    echo "Container $name already exists on ${roles[$i]}; run bash stop.sh first" >&2
    exit 1
  fi
done

pids=()
for ((i=0; i<n_nodes; i++)); do
  on_root "$i" bash "$base/node.sh" up "${roles[$i]}" "$group" perf "$tag" &
  pids+=("$!")
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
test "$status" = 0

for addr in "${p_addrs[@]}" "${d_addrs[@]}"; do ready "http://$addr/health"; done
ready "http://$P1:8300/healthcheck"

as_root "${dkr[@]}" exec "$name" python3 -c '
import os, sys, time
sys.path.insert(0, "/deploy/tools")
from telemetry import scrape

p_roles = [r for r in ("P1", "P2", "P3", "P4") if os.environ.get(r)]
d_roles = [r for r in ("D", "D2", "D3") if os.environ.get(r)]
roles = p_roles + d_roles
deadline = time.time() + 300
last_err = None
while time.time() < deadline:
    m = scrape("master")
    ok = True
    for role in roles:
        exp = int(os.environ["D_STORE" if role in d_roles else "P_STORE"])
        got = m[role + "_segment_total_capacity_bytes"]
        if abs(got - exp) >= 1e-6:
            ok = False
            last_err = f"{role}: registered {got:.3f} GiB != expected {exp} GiB"
            break
    if ok:
        reg = m["registered"]
        r_str = ", ".join(roles)
        print(f"Mooncake Store ready: registered={reg:.1f} GiB ({r_str})")
        sys.exit(0)
    time.sleep(3)
raise SystemExit(f"Timed out waiting for Mooncake Store segments: {last_err}")
'

echo "=== Cluster READY (serving only, no benchmark started) ==="
echo "Proxy:  http://$P1:8300/v1/completions  (health: http://$P1:8300/healthcheck)"
echo "P:      ${p_addrs[*]}"
echo "D:      ${d_addrs[*]}"
echo "Master: http://$P1:50089/metrics"
echo "Logs:   $base/runs/$group/$tag/perf/<role>/logs  (tail via: bash logs.sh p1|d|d2|d3|proxy|master)"
echo "Stop:   bash stop.sh"
