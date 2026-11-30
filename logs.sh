#!/usr/bin/env bash
# Tail the latest log file for any role/service from P1 (handles sudo and remote SSH cleanly).
# Usage: bash logs.sh [p1|p2|p3|p4|d|d1|d2|d3|proxy|master|store-d|store-d1|store-d2|store-d3] [tail_lines]
set -euo pipefail
cd "$(dirname "$0")"; base=$PWD
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}

target=${1:-d}
lines=${2:-50}

local_tail() {
  local role=$1 file=$2
  sudo bash -c 'f="$(ls -dt "$1"/runs/*/*/*/"$2" 2>/dev/null | head -1)/logs/$3"; [[ -f $f ]] || { echo "Log not found: $f" >&2; exit 1; }; echo "=== $f ==="; tail -n "$4" -f "$f"' _ "$base" "$role" "$file" "$lines"
}

remote_tail() {
  local host=$1 role=$2 file=$3
  [[ -n $host ]] || { echo "Host for $role is empty in cluster.env" >&2; exit 1; }
  ssh -tt "$host" "sudo bash -c 'f=\"\$(ls -dt \"\$1\"/runs/*/*/*/\"\$2\" 2>/dev/null | head -1)/logs/\$3\"; [[ -f \$f ]] || { echo \"Log not found: \$f\" >&2; exit 1; }; echo \"=== \$f ===\"; tail -n \"\$4\" -f \"\$f\"' _ $(printf '%q' "$base") $(printf '%q' "$role") $(printf '%q' "$file") $(printf '%q' "$lines")"
}

case $target in
  p1)       local_tail p1 p.log ;;
  proxy)    local_tail p1 proxy.log ;;
  master)   local_tail p1 master.log ;;
  p2)       remote_tail "${SSH_P2:-${P2:-}}" p2 p.log ;;
  p3)       remote_tail "${SSH_P3:-${P3:-}}" p3 p.log ;;
  p4)       remote_tail "${SSH_P4:-${P4:-}}" p4 p.log ;;
  d|d1)     remote_tail "${SSH_D:-${D:-}}" d d.log ;;
  d2)       remote_tail "${SSH_D2:-${D2:-}}" d2 d.log ;;
  d3)       remote_tail "${SSH_D3:-${D3:-}}" d3 d.log ;;
  store-d|store-d1) remote_tail "${SSH_D:-${D:-}}" d store-d.log ;;
  store-d2) remote_tail "${SSH_D2:-${D2:-}}" d2 store-d.log ;;
  store-d3) remote_tail "${SSH_D3:-${D3:-}}" d3 store-d.log ;;
  *)
    echo "Usage: bash logs.sh [p1|p2|p3|p4|d|d1|d2|d3|proxy|master|store-d|store-d1|store-d2|store-d3] [lines]" >&2
    exit 2
    ;;
esac
