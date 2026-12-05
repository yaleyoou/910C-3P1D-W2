#!/usr/bin/env bash
# Tail the latest log file for any role/service from P1 (handles sudo and remote SSH cleanly).
# Usage: bash logs.sh [p1..p7|d|d1..d7|proxy|master|store-d|store-d1..d7] [tail_lines]
set -euo pipefail
cd "$(dirname "$0")"; base=$PWD
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}

target=${1:-d}
lines=${2:-50}

local_tail() {
  local role=$1 file=$2
  local cmd=(bash -c 'f="$(ls -dt "$1"/runs/*/*/*/"$2" 2>/dev/null | head -1)/logs/$3"; [[ -f $f ]] || { echo "Log not found: $f" >&2; exit 1; }; echo "=== $f ==="; tail -n "$4" -f "$f"' _ "$base" "$role" "$file" "$lines")
  if [[ $EUID -eq 0 ]]; then "${cmd[@]}"; else sudo "${cmd[@]}"; fi
}

remote_tail() {
  local host=$1 role=$2 file=$3 inner
  [[ -n $host ]] || { echo "Host for $role is empty in cluster.env" >&2; exit 1; }
  inner="bash -c 'f=\"\$(ls -dt \"\$1\"/runs/*/*/*/\"\$2\" 2>/dev/null | head -1)/logs/\$3\"; [[ -f \$f ]] || { echo \"Log not found: \$f\" >&2; exit 1; }; echo \"=== \$f ===\"; tail -n \"\$4\" -f \"\$f\"' _ $(printf '%q' "$base") $(printf '%q' "$role") $(printf '%q' "$file") $(printf '%q' "$lines")"
  ssh -tt "$host" "if [ \"\$(id -u)\" = 0 ]; then $inner; else sudo $inner; fi"
}

case $target in
  p1)       local_tail p1 p.log ;;
  proxy)    local_tail p1 proxy.log ;;
  master)   local_tail p1 master.log ;;
  p[2-7])   n=${target#p}; pv="P$n"; sv="SSH_P$n"; remote_tail "${!sv:-${!pv:-}}" "$target" p.log ;;
  d|d1)     remote_tail "${SSH_D:-${D:-}}" d d.log ;;
  d[2-7])   n=${target#d}; dv="D$n"; sv="SSH_D$n"; remote_tail "${!sv:-${!dv:-}}" "$target" d.log ;;
  store-d|store-d1) remote_tail "${SSH_D:-${D:-}}" d store-d.log ;;
  store-d[2-7]) n=${target#store-d}; dv="D$n"; sv="SSH_D$n"; remote_tail "${!sv:-${!dv:-}}" "d$n" store-d.log ;;
  *)
    echo "Usage: bash logs.sh [p1..p7|d|d1..d7|proxy|master|store-d|store-d1..d7] [lines]" >&2
    exit 2
    ;;
esac
