#!/usr/bin/env bash
# Fast (<1s) sync of cluster.env, cases.tsv, scripts, services/, tools/, and dhook/
# from P1 to all active remote nodes in cluster.env (1P1D / 2P1D / 3P1D).
# Does NOT copy image.tar.zst, data/, or runs/; requires no rsync or sudo.
set -euo pipefail
cd "$(dirname "$0")"; base=$PWD
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}

roles=()
hosts=()
for n in 2 3 4 5 6 7; do
  pv="P$n"; sv="SSH_P$n"
  if [[ -n ${!pv:-} ]]; then roles+=("p$n"); hosts+=("${!sv:-${!pv}}"); fi
done
roles+=(d)
hosts+=("${SSH_D:-$D}")
for n in 2 3 4 5 6 7; do
  dv="D$n"; sv="SSH_D$n"
  if [[ -n ${!dv:-} ]]; then roles+=("d$n"); hosts+=("${!sv:-${!dv}}"); fi
done

items=()
for f in cluster.env cases.tsv agentx.sh agentx_thinking.sh bench.sh case.sh check_assets.sh fetch_assets.sh finish.sh logs.sh node.sh serve.sh setup_nodes.sh setup_ssh.sh stop.sh sync_code.sh watch.sh services tools dhook; do
  [[ -e $f ]] && items+=("$f")
done

sentinel="$base/.fs-sync-probe.$$"
trap 'rm -f -- "$sentinel"' EXIT
: > "$sentinel"

for ((i=0; i<${#hosts[@]}; i++)); do
  role=${roles[$i]}
  host=${hosts[$i]}
  if ssh -o BatchMode=yes -o ConnectTimeout=8 "$host" test -e "$sentinel" 2>/dev/null; then
    echo "  $role ($host): shared filesystem detected, skipping sync"
  else
    echo "  $role ($host): syncing scripts & config..."
    ssh -o BatchMode=yes -o ConnectTimeout=8 "$host" "mkdir -p $(printf '%q' "$base")"
    tar --exclude='__pycache__' --exclude='*.pyc' -cf - "${items[@]}" | ssh -o BatchMode=yes "$host" "tar -xf - -C $(printf '%q' "$base")"
  fi
done
echo "Code & config sync complete across all active nodes."
