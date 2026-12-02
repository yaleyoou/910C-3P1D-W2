#!/usr/bin/env bash
# One-click 3600s zero-delay AgentX replay on the 3P1D cluster.
# Uses the exact same cluster.env, cases.tsv, node.sh, and shared sudo password flow as case.sh.
#
# Usage:
#   bash agentx.sh F1 r1                      # F1, 3600s, c16, data/traces.jsonl
#   bash agentx.sh F1 r1 3600 32              # F1, 3600s, c32
#   bash agentx.sh F1,F5,F2 r1 3600 16 data/traces.jsonl
set -euo pipefail
[[ -d /home/miniconda3/bin ]] && export PATH="/home/miniconda3/bin:$PATH"
cd "$(dirname "$0")"; base=$PWD
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}

# One-flag preset for the unified 4P2D Preserved-Thinking benchmark contract
if [[ ${AGENTX_BENCH_SPEC:-0} == 1 ]]; then
  export AGENTX_REUSE_DECODED=${AGENTX_REUSE_DECODED:-1}
  export AGENTX_REUSE_POLICY=${AGENTX_REUSE_POLICY:-spec}
  export AGENTX_OUT_SCALE=${AGENTX_OUT_SCALE:-3.0}
  export AGENTX_OUT_MIN=${AGENTX_OUT_MIN:-1024}
  export AGENTX_OUT_MAX=${AGENTX_OUT_MAX:-10240}
  export AGENTX_MAX_SEQ_TOKENS=${AGENTX_MAX_SEQ_TOKENS:-253952}
  export AGENTX_STRICT_TOKEN_IDS=${AGENTX_STRICT_TOKEN_IDS:-1}
  export AGENTX_SNAPSHOT_SECS=${AGENTX_SNAPSHOT_SECS:-3600,7200,10800}
fi

groups_arg=${1:?F1 | F1,F5,... | all}
trial=${2:?r1}
duration=${3:-3600}
concurrency=${4:-16}
traces_arg=${5:-data/traces.jsonl}

[[ $trial =~ ^[A-Za-z0-9_-]+$ && $base =~ ^/[A-Za-z0-9_./-]+$ ]]
[[ $duration =~ ^[0-9]+$ && $concurrency =~ ^[0-9]+$ ]]

# Resolve trace path under repo root so it is visible at /deploy/... inside container
traces_abs=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$traces_arg")
base_abs=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$base")
[[ -s "$traces_abs" ]] || { echo "Trace file not found: $traces_arg" >&2; exit 1; }
if [[ $traces_abs != "$base_abs/"* ]]; then
  echo "Trace file must reside inside $base (so Docker mounts it under /deploy), e.g.:" >&2
  echo "  mv '$traces_abs' '$base/data/traces.jsonl'" >&2
  exit 1
fi
traces_in_container="/deploy/${traces_abs#"$base_abs/"}"

if [[ $groups_arg == all ]]; then
  groups=(F1 F5 F2 F3 F4 EC1 ES1 EJ1)
  while read -r extra; do
    skip=0
    for existing in "${groups[@]}"; do [[ $existing == "$extra" ]] && skip=1 && break; done
    ((skip)) || groups+=("$extra")
  done < <(awk '$1 !~ /^#/ && $1 != "case" {print $1}' cases.tsv)
else
  IFS=',' read -r -a groups <<< "$groups_arg"
fi
((${#groups[@]} > 0))
for group in "${groups[@]}"; do
  [[ $group =~ ^[A-Za-z0-9_-]+$ ]]
  awk -v g="$group" '$1 !~ /^#/ && $1 != "case" && $1==g{found=1}END{exit !found}' cases.tsv || {
    echo "Unknown case '$group' in cases.tsv" >&2; exit 1
  }
done

roles=(p1)
hosts=(localhost)
p_addrs=("$P1:8100")
if [[ -n ${P2:-} ]]; then roles+=(p2); hosts+=("${SSH_P2:-$P2}"); p_addrs+=("$P2:8100"); fi
if [[ -n ${P3:-} ]]; then roles+=(p3); hosts+=("${SSH_P3:-$P3}"); p_addrs+=("$P3:8100"); fi
if [[ -n ${P4:-} ]]; then roles+=(p4); hosts+=("${SSH_P4:-$P4}"); p_addrs+=("$P4:8100"); fi
p_cnt=${#p_addrs[@]}
d_indices=()
d_addrs=("$D:8200")
roles+=(d); hosts+=("${SSH_D:-$D}"); d_indices+=("$((${#roles[@]} - 1))")
if [[ -n ${D2:-} ]]; then roles+=(d2); hosts+=("${SSH_D2:-$D2}"); d_addrs+=("$D2:8200"); d_indices+=("$((${#roles[@]} - 1))"); fi
if [[ -n ${D3:-} ]]; then roles+=(d3); hosts+=("${SSH_D3:-$D3}"); d_addrs+=("$D3:8200"); d_indices+=("$((${#roles[@]} - 1))"); fi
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
write_root() {
  local target=$1 tmp
  if [[ $EUID -eq 0 ]]; then
    cat > "$target"
    return
  fi
  tmp=$(mktemp "$base/.write-root.XXXXXX")
  cat > "$tmp"
  chmod 644 "$tmp"
  as_root mv -f "$tmp" "$target"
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
  if ! on_root "$i" true; then
    echo "sudo authentication failed on ${roles[$i]} (${hosts[$i]}); aborting." >&2
    exit 1
  fi
done

run_tag="agentx_${trial}_d${duration}_c${concurrency}"
think_note=""
if [[ ${AGENTX_REUSE_DECODED:-0} == 1 ]]; then
  think_note=", thinking=closed-loop(${AGENTX_REUSE_POLICY:-preserve}, out_scale=${AGENTX_OUT_SCALE:-1.0}, out_min=${AGENTX_OUT_MIN:-0}, out_max=${AGENTX_OUT_MAX:-0}, extra_think=${AGENTX_EXTRA_THINK_TOKENS:-0}, max_seq=${AGENTX_MAX_SEQ_TOKENS:-256000}, strict_ids=${AGENTX_STRICT_TOKEN_IDS:-0})"
fi
for group in "${groups[@]}"; do
  echo "=== Starting AgentX group $group (tag=$run_tag, topology=${p_cnt}P[DP${P_DP:-1}xTP$((16/${P_DP:-1}))]+${d_cnt}D[DP${D_DP:-1}xTP$((16/${D_DP:-1}))], indexer=${INDEXER_KV_DTYPE:-bf16}, duration=${duration}s, c=${concurrency}${think_note}) ==="
  for ((i=0; i<n_nodes; i++)); do
    on "$i" test -s "$base/node.sh"
    on "$i" test -s "$base/cluster.env"
    local_hash=$(sha256sum cluster.env cases.tsv | cut -d' ' -f1)
    host_hash=$(on "$i" sha256sum "$base/cluster.env" "$base/cases.tsv" | cut -d' ' -f1)
    test "$local_hash" = "$host_hash" || { echo "cluster.env or cases.tsv differs on ${roles[$i]}"; exit 1; }
    on_root "$i" bash "$base/node.sh" check "${roles[$i]}" "$group"
    if on_root "$i" "${dkr[@]}" inspect "$name" >/dev/null 2>&1; then echo "Container already exists on ${roles[$i]}"; exit 1; fi
  done

  pids=()
  for ((i=0; i<n_nodes; i++)); do on_root "$i" bash "$base/node.sh" up "${roles[$i]}" "$group" perf "$run_tag" & pids+=("$!"); done
  status=0; for pid in "${pids[@]}"; do wait "$pid" || status=1; done; test "$status" = 0

  for addr in "${p_addrs[@]}" "${d_addrs[@]}"; do ready "http://$addr/health"; done
  ready "http://$P1:8300/healthcheck"

  as_root "${dkr[@]}" exec \
    -e "AGENTX_TRACES=$traces_in_container" \
    -e "AGENTX_DURATION=$duration" \
    -e "AGENTX_CONCURRENCY=$concurrency" \
    -e "AGENTX_HARD_STOP=${AGENTX_HARD_STOP:-0}" \
    -e "AGENTX_REUSE_DECODED=${AGENTX_REUSE_DECODED:-0}" \
    -e "AGENTX_REUSE_POLICY=${AGENTX_REUSE_POLICY:-preserve}" \
    -e "AGENTX_OUT_SCALE=${AGENTX_OUT_SCALE:-1.0}" \
    -e "AGENTX_OUT_MIN=${AGENTX_OUT_MIN:-0}" \
    -e "AGENTX_OUT_MAX=${AGENTX_OUT_MAX:-0}" \
    -e "AGENTX_EXTRA_THINK_TOKENS=${AGENTX_EXTRA_THINK_TOKENS:-0}" \
    -e "AGENTX_MAX_SEQ_TOKENS=${AGENTX_MAX_SEQ_TOKENS:-256000}" \
    -e "AGENTX_STRICT_TOKEN_IDS=${AGENTX_STRICT_TOKEN_IDS:-0}" \
    -e "AGENTX_SNAPSHOT_SECS=${AGENTX_SNAPSHOT_SECS:-}" \
    -e "AGENTX_TOKENIZER=${AGENTX_TOKENIZER:-/models/glm-q}" \
    "$name" python3 /deploy/tools/bench_agentx.py

  pout="$base/runs/$group/$run_tag/perf/p1"
  for di in "${d_indices[@]}"; do
    drole=${roles[$di]}
    dsum=$([[ $drole == d ]] && echo "d-kv-summary.log" || echo "${drole}-kv-summary.log")
    on_root "$di" "${dkr[@]}" exec "$name" bash -c \
      'grep -E "Available KV cache memory|Sparse KV offload|SFAPDRD2H D-side|SFAPDRD2H D DP topology|dram_size_per_dp_GB|keep_device_kv_cache|(^|[^A-Za-z0-9_])watermark|data_parallel_size|tensor_parallel_size|indexer_kv_dtype[=:]|NPU KV cache usage" /run-data/logs/d.log 2>/dev/null || true' \
      | write_root "$pout/$dsum" || true
  done

  for ((i=1; i<n_nodes; i++)); do on_root "$i" bash "$base/node.sh" down; done
  on_root 0 bash "$base/node.sh" down

  as_root chmod -R a+rX "$base/runs" 2>/dev/null || true
  python3 tools/export_detailed_metrics.py "$pout" --dlog "$pout/d-kv-summary.log" --markdown | write_root "$pout/detailed-report.md" || true
  python3 tools/export_detailed_metrics.py "$pout" --scope window --dlog "$pout/d-kv-summary.log" --markdown | write_root "$pout/detailed-report-window.md" || true
  python3 tools/export_detailed_metrics.py "$pout" --dlog "$pout/d-kv-summary.log" --json | write_root "$pout/detailed-metrics.json" || true
  python3 tools/export_detailed_metrics.py "$pout" --dlog "$pout/d-kv-summary.log" --csv | write_root "$pout/detailed-metrics.csv" || true
  test -s "$pout/logs/d-dram-hits.jsonl" || { echo "Missing Scheme-1 hit log: $pout/logs/d-dram-hits.jsonl (check dhook sync)" >&2; exit 1; }
  python3 tools/analyze_d_dram_hits.py "$pout" | write_root "$pout/d-dram-hits-report.md"
  python3 tools/analyze_d_dram_hits.py "$pout" --json | write_root "$pout/d-dram-hits-report.json"
  python3 tools/report_hourly.py "$pout" >/dev/null
  bash watch.sh --once --run "$pout" --save "$pout/watch-final" >/dev/null
  done_runs=()
  seen=" "
  for g in F1 F5 F2 F3 F4 EC1 ES1 EJ1 $(awk '$1 !~ /^#/ && $1 != "case" {print $1}' cases.tsv); do
    if [[ $seen != *" $g "* && -s "$base/runs/$g/$run_tag/perf/p1/result.csv" ]]; then
      done_runs+=("$base/runs/$g/$run_tag/perf/p1")
      seen+="$g "
    fi
  done
  if ((${#done_runs[@]} > 0)); then
    python3 tools/summarize_agentx.py "${done_runs[@]}" | write_root "$base/runs/summary_${run_tag}.csv"
    python3 tools/summarize_agentx.py --markdown "${done_runs[@]}" | write_root "$base/runs/summary_${run_tag}.md"
  fi
  echo "Result MD:    $pout/result.md"
  echo "Window MD:    $pout/result-window.md"
  echo "Detailed MD:  $pout/detailed-report.md"
  echo "Hourly MD:    $pout/hourly-report.md"
  echo "DRAM Hits MD: $pout/d-dram-hits-report.md"
  echo "Watch Final:  $pout/watch-final.txt"
  echo "Summary MD:   $base/runs/summary_${run_tag}.md"
done
