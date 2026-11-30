#!/usr/bin/env bash
# Run on P1 as normal user (e.g. c60040001) after unpacking assets and editing cluster.env.
# Prompts once for the shared sudo password, syncs repo + image to P2/P3/D, loads Docker images,
# enables NPU device-share on D, and runs preflight checks across all 4 nodes.
set -euo pipefail
[[ -d /home/miniconda3/bin ]] && export PATH="/home/miniconda3/bin:$PATH"
cd "$(dirname "$0")"; base=$PWD
[[ $base =~ ^/[A-Za-z0-9_./-]+$ ]] || { echo "Path must contain only [A-Za-z0-9_./-]: $base" >&2; exit 1; }
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}
if grep -Eq '^P1=CHANGE_|^P2=CHANGE_|^P3=CHANGE_|^P4=CHANGE_|^D=CHANGE_|^D2=CHANGE_|^D3=CHANGE_' cluster.env; then
  echo "Please fill real IPv4 addresses for active P/D nodes in cluster.env first." >&2
  exit 1
fi
[[ -s image.tar.zst ]] || { echo "Missing image.tar.zst in $base" >&2; exit 1; }
[[ -s data/checkpoints/W2/frozen/manifest.json || -s data/traces.jsonl ]] || { echo "Missing unpacked W2 data or data/traces.jsonl" >&2; exit 1; }
python3 tools/verify_runtime.py

roles=(p1)
hosts=(localhost)
if [[ -n ${P2:-} ]]; then roles+=(p2); hosts+=("${SSH_P2:-$P2}"); fi
if [[ -n ${P3:-} ]]; then roles+=(p3); hosts+=("${SSH_P3:-$P3}"); fi
if [[ -n ${P4:-} ]]; then roles+=(p4); hosts+=("${SSH_P4:-$P4}"); fi
d_indices=()
roles+=(d); hosts+=("${SSH_D:-$D}"); d_indices+=("$((${#roles[@]} - 1))")
if [[ -n ${D2:-} ]]; then roles+=(d2); hosts+=("${SSH_D2:-$D2}"); d_indices+=("$((${#roles[@]} - 1))"); fi
if [[ -n ${D3:-} ]]; then roles+=(d3); hosts+=("${SSH_D3:-$D3}"); d_indices+=("$((${#roles[@]} - 1))"); fi
n_nodes=${#roles[@]}
dkr=(docker)
[[ -z ${DOCKER_HOST:-} ]] || dkr=(docker -H "$DOCKER_HOST")
on() {
  local i=$1; shift
  if [[ $i == 0 ]]; then "$@"; else ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" "$(printf '%q ' "$@")"; fi
}

for ((i=1; i<n_nodes; i++)); do
  if ! ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" true 2>/dev/null; then
    echo "Passwordless SSH from P1 to ${roles[$i]} (${hosts[$i]}) failed." >&2
    echo "Configure SSH keys for $(whoami) from P1 to remote nodes first." >&2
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

echo "[1/4] Verifying sudo access sequentially on $n_nodes nodes..."
for ((i=0; i<n_nodes; i++)); do
  if ! on_root "$i" true; then
    echo "sudo authentication failed on ${roles[$i]} (${hosts[$i]}); aborting immediately to prevent account lockout." >&2
    exit 1
  fi
done

echo "[2/4] Syncing $base to remote nodes (if independent disks)..."
sentinel="$base/.fs-probe.$$"
trap 'rm -f -- "$sentinel"' EXIT
: > "$sentinel"
for ((i=1; i<n_nodes; i++)); do
  if on "$i" test -e "$sentinel"; then
    echo "  ${roles[$i]} (${hosts[$i]}): shared filesystem detected, skipping rsync"
  else
    echo "  ${roles[$i]} (${hosts[$i]}): syncing files to $base ..."
    on "$i" mkdir -p "$base"
    if command -v rsync >/dev/null 2>&1 && on "$i" sh -c 'command -v rsync >/dev/null 2>&1'; then
      rsync -a --info=progress2 --exclude='.git/' --exclude='runs/' --exclude='image.seg-*' --exclude='.fs-probe.*' \
        "$base/" "${hosts[$i]}:$base/"
    else
      tar -cf - --exclude='.git' --exclude='./runs' --exclude='image.seg-*' --exclude='.fs-probe.*' -C "$base" . \
        | ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" "mkdir -p $(printf '%q' "$base") && tar -xf - -C $(printf '%q' "$base")"
    fi
  fi
done
rm -f -- "$sentinel"

echo "[3/4] Loading Docker image on all $n_nodes nodes (in parallel)..."
pids=()
for ((i=0; i<n_nodes; i++)); do
  (
    if on_root "$i" "${dkr[@]}" image inspect "$IMAGE" >/dev/null 2>&1; then
      echo "  ${roles[$i]}: Docker image already loaded"
    else
      echo "  ${roles[$i]}: loading image.tar.zst ..."
      on_root "$i" bash "$base/node.sh" load
    fi
  ) &
  pids+=("$!")
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
test "$status" = 0

echo "[4/4] Enabling NPU device-share on all D nodes and running preflight checks..."
for di in "${d_indices[@]}"; do
  echo "  enabling device-share on ${roles[$di]} (${hosts[$di]})..."
  on_root "$di" bash -c 'for card in {0..7}; do for chip in 0 1; do printf "y\n" | /usr/local/bin/npu-smi set -t device-share -i "$card" -c "$chip" -d 1 >/dev/null; done; done'
done
for ((i=0; i<n_nodes; i++)); do
  on_root "$i" bash "$base/node.sh" check "${roles[$i]}" F1
done
echo "All $n_nodes nodes verified and ready! Start benchmark with: bash case.sh F1 r1 (or: bash agentx.sh F1 r1)"
