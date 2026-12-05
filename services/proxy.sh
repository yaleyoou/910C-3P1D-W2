#!/usr/bin/env bash
set -e

source /usr/local/Ascend/ascend-toolkit/set_env.sh
source /usr/local/Ascend/nnal/atb/set_env.sh
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
export no_proxy='*' NO_PROXY='*'
mkdir -p /run-data/logs
exec > /run-data/logs/proxy.log 2>&1

p_hosts=(); p_ports=()
for h in "${P1:-}" "${P2:-}" "${P3:-}" "${P4:-}" "${P5:-}" "${P6:-}" "${P7:-}"; do
  if [[ -n $h ]]; then p_hosts+=("$h"); p_ports+=(8100); fi
done
d_hosts=(); d_ports=()
for h in "${D:-${D1:-}}" "${D2:-}" "${D3:-}" "${D4:-}" "${D5:-}" "${D6:-}" "${D7:-}"; do
  if [[ -n $h ]]; then d_hosts+=("$h"); d_ports+=(8200); fi
done
exec python3 /deploy/tools/proxy_reliable.py \
    --host "$NODE_IP" \
    --port 8300 \
    --prefiller-hosts "${p_hosts[@]}" \
    --prefiller-ports "${p_ports[@]}" \
    --decoder-hosts "${d_hosts[@]}" \
    --decoder-ports "${d_ports[@]}" \
    --max-retries 1
