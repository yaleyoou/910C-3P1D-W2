#!/usr/bin/env bash
# Run on P1 inside the experiment container; /deploy is mounted read-only.
set -eo pipefail
cd /deploy
[[ $ROLE == p1 ]]
export no_proxy='*' NO_PROXY='*'
mkdir -p /run-data/logs
p_hosts=()
for h in "${P1:-}" "${P2:-}" "${P3:-}" "${P4:-}" "${P5:-}" "${P6:-}" "${P7:-}"; do
  [[ -n $h ]] && p_hosts+=("$h")
done
d_hosts=()
for h in "${D:-}" "${D2:-}" "${D3:-}" "${D4:-}" "${D5:-}" "${D6:-}" "${D7:-}"; do
  [[ -n $h ]] && d_hosts+=("$h")
done
for h in "${p_hosts[@]}"; do
  curl --noproxy '*' -fsS "http://$h:8100/health" -o /dev/null
done
for h in "${d_hosts[@]}"; do
  curl --noproxy '*' -fsS "http://$h:8200/health" -o /dev/null
done
curl --noproxy '*' -fsS "http://$P1:8300/healthcheck" -o /dev/null
python3 - <<'PY'
import os, sys, time
sys.path.insert(0, '/deploy/tools')
from telemetry import scrape
p_roles = [r for r in ('P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7') if os.environ.get(r)]
d_roles = [r for r in ('D', 'D2', 'D3', 'D4', 'D5', 'D6', 'D7') if os.environ.get(r)]
roles = p_roles + d_roles
deadline = time.time() + 300
last_err = None
while time.time() < deadline:
    try:
        m = scrape('master')
        ok = True
        for role in roles:
            exp = int(os.environ['D_STORE' if role in d_roles else 'P_STORE'])
            got = m[role + '_segment_total_capacity_bytes']
            if abs(got - exp) >= 1e-6:
                ok = False
                last_err = f"{role}: registered {got:.3f} GiB != expected {exp} GiB"
                break
        if ok:
            sys.exit(0)
    except Exception as exc:
        last_err = str(exc)
    time.sleep(3)
sys.exit(f"Timed out waiting for Mooncake Store segments to register: {last_err}")
PY
python3 -c 'import os,json;ps=[k for k in ["P1","P2","P3","P4","P5","P6","P7"] if os.environ.get(k)];ds=[k for k in ["D","D2","D3","D4","D5","D6","D7"] if os.environ.get(k)];open("/run-data/params.json","w").write(json.dumps({"case":os.environ["CASE"],"ps":int(os.environ["P_STORE"]),"p_count":len(ps),"d_count":len(ds),"ds":int(os.environ["D_STORE"]),"sparse":int(os.environ["SPARSE"]),"p_dp":int(os.environ["P_DP"]),"d_dp":int(os.environ["D_DP"]),"p_max_num_seqs":int(os.environ["P_MAX_NUM_SEQS"]),"d_max_num_seqs":int(os.environ["D_MAX_NUM_SEQS"]),"d_watermark":float(os.environ["D_WATERMARK"]),"indexer_kv_dtype":os.environ["INDEXER_KV_DTYPE"],"p_prefix_cache":int(os.environ["P_PREFIX_CACHE"]),"p_max_num_batched_tokens":int(os.environ["P_MAX_NUM_BATCHED_TOKENS"]),"hosts":[os.environ[k] for k in ps+ds]}))'
if [[ $PHASE == cal ]]; then
  pids=()
  trap 'for x in "${pids[@]}"; do kill "$x" 2>/dev/null || true; done' EXIT
  port=8310
  for host in "${p_hosts[@]}"; do
    port=$((port+1))
    python3 tools/proxy_reliable.py --host "$P1" --port "$port" --prefiller-hosts "$host" --prefiller-ports 8100 --decoder-hosts "$D" --decoder-ports 8200 --max-retries 1 > "/run-data/logs/proxy-$port.log" 2>&1 &
    pids+=("$!")
    for j in {1..60}; do curl -fsS "http://$P1:$port/healthcheck" -o /dev/null && break; sleep 2; done
  done
  python3 tools/calibrate.py
else
  python3 tools/bench.py
fi

