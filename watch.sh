#!/usr/bin/env bash
# Real-time comprehensive progress monitor for W2 (case.sh) and AgentX (agentx.sh).
# Usage:
#   sudo bash watch.sh                  # Refresh every 5s on latest run
#   sudo bash watch.sh 2                # Refresh every 2s
#   bash watch.sh --once                # Single snapshot (no screen clear)
#   bash watch.sh --run runs/.../p1     # Watch a specific run directory
set -euo pipefail
[[ -d /home/miniconda3/bin ]] && export PATH="/home/miniconda3/bin:$PATH"
cd "$(dirname "$0")"
exec python3 - "$@" <<'PY'
import argparse
import glob
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import urllib.request

REPO = Path.cwd()
sys.path.insert(0, str(REPO / "tools"))
try:
    import analyze_indexer_kv as idx_mod
except Exception:
    idx_mod = None

MAIN_TO_IDX_RATIO = (78 * (512 + 64) * 2) / (21 * 256)  # 89856 / 5376 = 16.7143
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse_args():
    p = argparse.ArgumentParser(description="Real-time monitor for 910C-3P1D-W2 / AgentX")
    p.add_argument("interval", nargs="?", type=float, default=5.0, help="Refresh interval in seconds (default: 5)")
    p.add_argument("--once", action="store_true", help="Print one snapshot and exit without clearing screen")
    p.add_argument("--run", dest="run_dir", default=None, help="Explicit p1 run directory to watch")
    p.add_argument("--fetch-dlog", action="store_true", help="Prompt once for D sudo password if needed to cache exact HBM/DRAM startup plan")
    p.add_argument("--no-dlog", action="store_true", help="Skip SSH lookup of D d.log startup plan")
    return p.parse_args()


def load_env():
    env = {}
    p = REPO / "cluster.env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def lookup_case_quota(case_name: str):
    p = REPO / "cases.tsv"
    if not p.is_file():
        return None, None, None
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if parts[0] == case_name and len(parts) >= 3:
            ds = int(parts[1])
            sp = int(parts[2])
            ps = int(parts[3]) if len(parts) >= 4 else None
            return ds, sp, ps
    return None, None, None


def check_http(url: str) -> str:
    try:
        with opener.open(url, timeout=2) as r:
            return str(r.status)
    except Exception:
        return "DOWN"


def fetch_live_ext_prefix(ip: str):
    """Scrape live external_prefix_cache_{queries,hits}_total from a P node (used when P_PREFIX_CACHE=0)."""
    try:
        with opener.open(f"http://{ip}:8100/metrics", timeout=2) as r:
            text = r.read().decode("utf-8", errors="ignore")
    except Exception:
        return None
    eq = eh = 0.0
    found = False
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        head = line.split("{", 1)[0].split(" ", 1)[0]
        if head == "vllm:external_prefix_cache_queries_total":
            try:
                eq += float(line.rsplit(" ", 1)[-1])
                found = True
            except ValueError:
                pass
        elif head == "vllm:external_prefix_cache_hits_total":
            try:
                eh += float(line.rsplit(" ", 1)[-1])
            except ValueError:
                pass
    return (eq, eh) if found else None


def fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h:d}h{m:02d}m{s:02d}s" if h else f"{m:d}m{s:02d}s"


def fmt_num(v: float) -> str:
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 10_000:
        return f"{v / 1_000:.1f}k"
    if v >= 1_000:
        return f"{v / 1_000:.2f}k"
    return f"{v:.1f}"


def pct_val(vals, q: float):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int((len(s) - 1) * q))]


def fmt_p(vals, unit: str = "", prec: int = 2) -> str:
    if not vals:
        return "-"
    s = sorted(vals)
    n = len(s)
    mean = sum(s) / n
    p50 = s[int((n - 1) * 0.50)]
    p90 = s[int((n - 1) * 0.90)]
    p95 = s[int((n - 1) * 0.95)]
    p99 = s[int((n - 1) * 0.99)]
    f = f"{{:.{prec}f}}"
    return (
        f"均值 {f.format(mean)}{unit} | "
        f"P50 {f.format(p50)} | P90 {f.format(p90)} | P95 {f.format(p95)} | P99 {f.format(p99)}"
    )


def parse_dlog_plan(text: str, env: dict):
    if not text:
        return None
    if idx_mod is not None:
        cfg_path = None
        if env.get("MODEL_DIR"):
            cand = Path(env["MODEL_DIR"]) / "config.json"
            if cand.is_file():
                cfg_path = cand
        model = idx_mod.parse_model_config(cfg_path)
        res = idx_mod.analyze_text(text, model)
        if res.get("plan") or res.get("avail_hbm_gib") is not None:
            return res
        return None

    avail_vals = [float(x) for x in re.findall(r"Available KV cache memory:\s*([0-9.]+)\s*GiB", text)]
    m = re.search(
        r"Sparse KV offload memory plan:\s*npu_limit=(\d+)\s+blocks,\s*dram_limit=(\d+)\s+blocks,"
        r"\s*workload_limit=(\d+)\s+blocks,\s*final=(\d+)\s+blocks\s*\(([^)]+)\),"
        r"\s*planner=([0-9.]+)\s+GiB,\s*host=([0-9.]+)\s+GiB,\s*device=([0-9.]+)\s+GiB,"
        r"\s*alignment_reserve=([0-9.]+)\s+GiB",
        text,
    )
    if not m and not avail_vals:
        return None
    plan = None
    if m:
        plan = {
            "npu_limit": int(m.group(1)),
            "dram_limit": int(m.group(2)),
            "workload_limit": int(m.group(3)),
            "final": int(m.group(4)),
            "limiter": m.group(5).strip(),
            "planner_gib": float(m.group(6)),
            "host_gib": float(m.group(7)),
            "device_gib": float(m.group(8)),
            "align_gib": float(m.group(9)),
        }
    keep_dev = (plan["device_gib"] > plan["host_gib"]) if (plan and plan["host_gib"] > 0) else False
    idx_alloc_dp = ((plan["device_gib"] - plan["host_gib"]) if keep_dev else plan["device_gib"]) if plan else None
    return {
        "avail_hbm_gib": min(avail_vals) if avail_vals else None,
        "plan": plan,
        "keep_device_kv_cache": keep_dev,
        "indexer_alloc_gib_per_dp": idx_alloc_dp,
        "ratio": MAIN_TO_IDX_RATIO,
    }


def try_fetch_dlog_header(run_p1_dir: str, env: dict, allow_ssh: bool = True, allow_prompt: bool = False):
    p1 = Path(run_p1_dir)
    # 1. Local cached plan/summary or shared-filesystem sibling d.log
    for cand in (p1 / "d-kv-plan.log", p1 / "d-kv-summary.log", p1.parent / "d/logs/d.log"):
        if cand.is_file():
            try:
                text = cand.read_text(encoding="utf-8", errors="ignore")
                parsed = parse_dlog_plan(text, env)
                if parsed:
                    return parsed
            except Exception:
                pass

    if not allow_ssh:
        return None

    # 2. 1-time SSH grab of startup header lines from D node
    d_host = env.get("SSH_D") or env.get("D")
    if not d_host:
        return None
    remote_dlog = str((REPO / p1.parent / "d/logs/d.log").resolve())
    pattern = "Available KV cache memory|Sparse KV offload|SFAPDRD2H D-side|SFAPDRD2H D DP topology|dram_size_per_dp_GB|keep_device_kv_cache|(^|[^A-Za-z0-9_])watermark|data_parallel_size|tensor_parallel_size|indexer_kv_dtype[=:]"
    remote_cmd = (
        f"f={shlex.quote(remote_dlog)}; "
        f"if test -r \"$f\"; then head -n 4000 \"$f\" | grep -E {shlex.quote(pattern)} || true; "
        f"elif sudo -n test -r \"$f\" 2>/dev/null; then sudo -n head -n 4000 \"$f\" | grep -E {shlex.quote(pattern)} || true; "
        f"fi"
    )
    ssh_args = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "-o", "StrictHostKeyChecking=no",
        d_host, remote_cmd,
    ]
    cmds = [ssh_args]
    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user and sudo_user != "root":
        ssh_str = " ".join(shlex.quote(a) for a in ssh_args)
        cmds.append(["su", "-s", "/bin/bash", sudo_user, "-c", ssh_str])

    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = parse_dlog_plan(proc.stdout, env)
                if parsed:
                    try:
                        (p1 / "d-kv-plan.log").write_text(proc.stdout, encoding="utf-8")
                    except Exception:
                        pass
                    return parsed
        except Exception:
            continue

    if allow_prompt:
        try:
            import getpass
            pw = os.environ.get("SUDO_PASS") or getpass.getpass(f"Enter sudo password for {d_host} (one-time D HBM plan fetch): ")
            sudo_cmd = f"sudo -k -S -p '' head -n 4000 {shlex.quote(remote_dlog)} | grep -E {shlex.quote(pattern)} || true"
            ssh_p = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", d_host, sudo_cmd]
            if os.geteuid() == 0 and sudo_user and sudo_user != "root":
                ssh_p = ["su", "-s", "/bin/bash", sudo_user, "-c", " ".join(shlex.quote(a) for a in ssh_p)]
            proc = subprocess.run(ssh_p, input=pw + "\n", capture_output=True, text=True, timeout=10)
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = parse_dlog_plan(proc.stdout, env)
                if parsed:
                    try:
                        (p1 / "d-kv-plan.log").write_text(proc.stdout, encoding="utf-8")
                    except Exception:
                        pass
                    return parsed
        except Exception:
            pass
    return None


def resolve_run_dir(explicit: str | None):
    if explicit:
        p = Path(explicit)
        if (p / "perf/p1").is_dir():
            return str(p / "perf/p1")
        if (p / "p1").is_dir():
            return str(p / "p1")
        return str(p)
    cands = sorted(glob.glob("runs/*/*/*/p1"), key=os.path.getmtime)
    return cands[-1] if cands else None


def render(args, dlog_cache: dict) -> str:
    env = load_env()
    d = resolve_run_dir(args.run_dir)
    lines = [f"=== {time.strftime('%Y-%m-%d %H:%M:%S')}  (每 {args.interval:g}s 刷新，Ctrl+C 退出) ==="]

    checks = []
    d_status = "DOWN"
    p_status = {}
    for k in ("P1", "P2", "P3", "P4"):
        ip = env.get(k, "")
        if ip:
            st = check_http(f"http://{ip}:8100/health")
            p_status[k] = st
            checks.append(f"{k}({ip}):{st}")
    d1_ip = env.get("D") or env.get("D1") or ""
    d2_ip = env.get("D2") or ""
    if d1_ip:
        d_status = check_http(f"http://{d1_ip}:8200/health")
        lbl = "D1" if d2_ip else "D"
        checks.append(f"{lbl}({d1_ip}):{d_status}")
    if d2_ip:
        d2_status = check_http(f"http://{d2_ip}:8200/health")
        checks.append(f"D2({d2_ip}):{d2_status}")
    if env.get("P1"):
        p1_ip = env["P1"]
        checks.append(f"Proxy:{check_http(f'http://{p1_ip}:8300/healthcheck')}")
    lines.append("引擎状态: " + " | ".join(checks))

    if not d or not os.path.isdir(d):
        lines.append("当前目录: 暂无 runs/*/*/*/p1")
        return "\n".join(lines)

    parts = Path(d).parts
    case_name = parts[-4] if len(parts) >= 4 else "?"
    trial_name = parts[-3] if len(parts) >= 3 else "?"
    phase = parts[-2] if len(parts) >= 2 else "?"

    params = {}
    pp = os.path.join(d, "params.json")
    if os.path.exists(pp):
        try:
            params = json.loads(open(pp, encoding="utf-8").read())
        except Exception:
            params = {}

    run_env = dict(env)
    run_env_p = Path(d) / "cluster.env"
    if run_env_p.is_file():
        for line in run_env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            run_env[k.strip()] = v.strip().strip('"').strip("'")

    if params:
        p_dp = int(params.get("p_dp", 1))
        d_dp = int(params.get("d_dp", 1))
    else:
        p_dp = int(run_env.get("P_DP") or 1)
        d_dp = int(run_env.get("D_DP") or 1)
    p_cnt = int(params.get("p_count") or sum(1 for k in ("P1", "P2", "P3", "P4") if run_env.get(k)))
    d_cnt = int(params.get("d_count") or sum(1 for k in ("D", "D2") if (run_env.get(k) or (k == "D" and run_env.get("D1")))))
    d_cnt = max(1, d_cnt)
    q_ds, q_sp, q_ps = lookup_case_quota(case_name)
    p_store_cfg = int(params.get("ps") if "ps" in params else (q_ps if q_ps is not None else int(run_env.get("P_STORE") or 64)))
    d_store_cfg = int(params.get("ds") if "ds" in params else (q_ds if q_ds is not None else 0))
    sparse_cfg = int(params.get("sparse") if "sparse" in params else (q_sp if q_sp is not None else 192))
    topo_str = f"{p_cnt}P[DP{p_dp}xTP{16 // p_dp}]+{d_cnt}D[DP{d_dp}xTP{16 // d_dp}]"
    lines.append(f"当前运行: 组别={case_name}  trial={trial_name}  阶段={phase}  拓扑={topo_str}  ({d})")

    # Events (client progress, throughput, latency percentiles, inflight BS, errors)
    ev_w2 = os.path.join(d, "finite-client", "events.jsonl")
    ev_ax = os.path.join(d, "agentx-client", "events.jsonl")
    ev = ev_w2 if os.path.exists(ev_w2) else (ev_ax if os.path.exists(ev_ax) else None)
    t0 = None
    in_tok = out_tok = sent_in_tok = inflight = 0
    recent_errors = []
    if ev:
        sent = done = err = cancelled = 0
        reused_turns = reused_tok = captured_tok = 0
        tok_src_counts = {}
        cur_inflight = peak_inflight = 0
        ttfts, tpots, e2es = [], [], []
        done_samples = []  # (end_unix, prompt_tokens, completion_tokens)
        last_end = None
        with open(ev, encoding="utf-8", errors="ignore") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    r = json.loads(raw)
                except Exception:
                    continue
                e = r.get("event")
                if e == "send":
                    sent += 1
                    sent_in_tok += int(r.get("expected_prompt_tokens") or 0)
                    cur_inflight += 1
                    if cur_inflight > peak_inflight:
                        peak_inflight = cur_inflight
                    wt = r.get("wall_time")
                    if t0 is None and wt is not None:
                        t0 = float(wt)
                elif e == "done":
                    done += 1
                    cur_inflight = max(0, cur_inflight - 1)
                    u = r.get("usage") or {}
                    pt = int(u.get("prompt_tokens") or 0)
                    ct = int(u.get("completion_tokens") or 0)
                    in_tok += pt
                    out_tok += ct
                    rt = int(r.get("reused_decoded_tokens") or 0)
                    if rt > 0:
                        reused_turns += 1
                        reused_tok += rt
                    captured_tok += int(r.get("decoded_token_ids_captured") or 0)
                    tsrc = r.get("token_id_source")
                    if tsrc:
                        tok_src_counts[tsrc] = tok_src_counts.get(tsrc, 0) + 1
                    eu = r.get("end_unix") or r.get("wall_time")
                    if eu is not None:
                        eu = float(eu)
                        last_end = max(last_end, eu) if last_end is not None else eu
                        done_samples.append((eu, pt, ct))
                    if r.get("ttft_s") is not None:
                        ttfts.append(float(r["ttft_s"]))
                    if r.get("tpot_ms") is not None:
                        tpots.append(float(r["tpot_ms"]))
                    lat = r.get("latency_s")
                    if lat is None and r.get("start_unix") is not None and r.get("end_unix") is not None:
                        lat = float(r["end_unix"]) - float(r["start_unix"])
                    if lat is not None:
                        e2es.append(float(lat))
                elif e == "error":
                    err += 1
                    cur_inflight = max(0, cur_inflight - 1)
                    recent_errors.append((r.get("wall_time"), r.get("request_id", "?"), str(r.get("error", ""))))
                elif e == "cancelled":
                    cancelled += 1
                    cur_inflight = max(0, cur_inflight - 1)

        inflight = max(0, sent - done - err - cancelled)
        now_ref = time.time() if inflight > 0 else (last_end if last_end is not None else time.time())
        elapsed = max(1e-6, now_ref - t0) if t0 is not None else 0.0
        out_tps = out_tok / elapsed if elapsed > 0 else 0.0
        in_tps = in_tok / elapsed if elapsed > 0 else 0.0
        req_s = done / elapsed if elapsed > 0 else 0.0

        # Recent 60s steady-state output throughput
        win_s = min(60.0, elapsed) if elapsed > 0 else 0.0
        win_cut = now_ref - 60.0
        win_out = sum(ct for eu, _, ct in done_samples if eu >= win_cut)
        recent_tps = (win_out / win_s) if win_s >= 1.0 else 0.0

        err_pct = (100.0 * err / max(1, done + err)) if err > 0 else 0.0
        err_s = f"{err} ({err_pct:.2f}%)" if err > 0 else "0"
        if ev == ev_w2:
            pct = 100.0 * done / 985.0
            eta = f"  预计剩余 {fmt_dur(elapsed * (985 - done) / done)}" if done > 5 else ""
            lines.append(f"W2 进度 : {done}/985 ({pct:.1f}%) | 在途 {inflight} (峰 {peak_inflight}) | 失败 {err_s} | 已跑 {fmt_dur(elapsed)}{eta}")
        else:
            dur_cfg = float(params.get("duration_s") or 0)
            dur_s = f" / {fmt_dur(dur_cfg)} ({min(100.0, 100.0 * elapsed / dur_cfg):.1f}%)" if dur_cfg > 0 else ""
            lines.append(f"AgentX  : 已完成 {done} | 在途 {inflight} (峰 {peak_inflight}) | 失败 {err_s} | 已跑 {fmt_dur(elapsed)}{dur_s}")
            if params.get("reuse_decoded_tokens") or reused_tok > 0 or tok_src_counts:
                pol = params.get("reuse_policy", "preserve")
                osc = params.get("out_scale", 1.0)
                turn_pct = (100.0 * reused_turns / done) if done > 0 else 0.0
                tok_pct = (100.0 * reused_tok / captured_tok) if captured_tok > 0 else 0.0
                src_s = ",".join(f"{k}={v}" for k, v in sorted(tok_src_counts.items())) or "-"
                lines.append(
                    f"Thinking: 闭环解码复用({pol}, scale={osc:g}) | 复用轮次 {reused_turns}/{done} ({turn_pct:.1f}%) | "
                    f"复用解码 {fmt_num(reused_tok)} tok ({tok_pct:.1f}% of out) | 来源 {src_s}"
                )

        avg_in = fmt_num(in_tok / done) if done > 0 else "-"
        avg_out = fmt_num(out_tok / done) if done > 0 else "-"
        lines.append(
            f"吞吐率  : 输出 {out_tps:.2f} tok/s (近60s {recent_tps:.2f}) | 输入 {fmt_num(in_tps)} tok/s | "
            f"{req_s:.2f} req/s | 均长 in={avg_in} out={avg_out}"
        )
        lines.append(f"TTFT(s) : {fmt_p(ttfts, 's', 2)}")
        lines.append(f"TPOT(ms): {fmt_p(tpots, 'ms', 2)}")
        lines.append(f"E2E (s) : {fmt_p(e2es, 's', 2)}")
    else:
        if phase == "cal":
            lines.append("当前状态: cal 校准阶段（等待引擎就绪或发送 P→D 探针）")
        else:
            lines.append(f"当前状态: {phase} 阶段等待启动中（模型加载 / 图编译 / 等待 Store 段注册）")

    # Fetch D d.log startup plan once per run (cached in memory; always check local files first)
    dlog_info = None
    if not args.no_dlog:
        cached = dlog_cache.get(d)
        if cached is not None:
            dlog_info = cached if isinstance(cached, dict) else None
        else:
            allow_ssh = (d_status == "200") or args.fetch_dlog or args.once
            res = try_fetch_dlog_header(d, env, allow_ssh=allow_ssh, allow_prompt=args.fetch_dlog)
            if res is not None or allow_ssh:
                dlog_cache[d] = res if res is not None else False
            dlog_info = res

    # Telemetry (metrics.jsonl + before.json)
    mp = os.path.join(d, "metrics.jsonl")
    if os.path.exists(mp):
        samples = []
        with open(mp, encoding="utf-8", errors="ignore") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    samples.append(json.loads(raw))
                except Exception:
                    continue
        if samples:
            bp = os.path.join(d, "before.json")
            first = samples[0]
            if os.path.exists(bp):
                try:
                    first = json.loads(open(bp, encoding="utf-8").read())
                except Exception:
                    pass
            m = samples[-1]
            ps = [k for k in ("P1", "P2", "P3", "P4") if k in m]
            ds_roles = [k for k in ("D", "D2") if k in m] or (["D"] if "D" in m else [])
            d_cnt_eff = max(1, len(ds_roles))

            # Active window samples (after t0 if available)
            active = [s for s in samples if t0 is None or s.get("time", 0) >= t0] or samples
            p_run_hist = [sum(float(s[p].get("running", 0)) for p in ps if p in s) for s in active]
            d_run_hist = [sum(float(s[dr].get("running", 0)) for dr in ds_roles if dr in s) for s in active]
            d_kv_hist = [
                sum(float(s[dr].get("kv_usage", 0)) for dr in ds_roles if dr in s) / d_cnt_eff
                for s in active
            ]
            p_run_mean = sum(p_run_hist) / len(p_run_hist) if p_run_hist else 0.0
            d_run_mean = sum(d_run_hist) / len(d_run_hist) if d_run_hist else 0.0
            d_run_peak = max(d_run_hist) if d_run_hist else 0.0
            d_kv_mean = sum(d_kv_hist) / len(d_kv_hist) if d_kv_hist else 0.0
            d_kv_peak = max(d_kv_hist) if d_kv_hist else 0.0

            # P running / waiting / HBM KV%
            has_p_run = any("running" in m[p] for p in ps)
            pq = " ".join(f"{p}={int(m[p].get('waiting', 0))}" for p in ps)
            pq_tot = sum(int(m[p].get("waiting", 0)) for p in ps)
            has_p_kv = any("kv_usage" in m[p] for p in ps)
            pkv_s = (
                " | P-KV(" + " ".join(f"{p}={100.0 * float(m[p].get('kv_usage', 0)):.1f}%" for p in ps) + ")"
                if has_p_kv else ""
            )
            if has_p_run:
                pr = " ".join(f"{p}={int(m[p].get('running', 0))}" for p in ps)
                pr_tot = sum(int(m[p].get("running", 0)) for p in ps)
                lines.append(
                    f"P 运行态: 瞬时({pr}, 合={pr_tot} | 均 {p_run_mean:.2f}) | 等待({pq}, 合={pq_tot}){pkv_s}"
                )
            else:
                lines.append(f"P 运行态: 瞬时(旧日志未采) | 等待({pq}, 合={pq_tot}){pkv_s}")

            # D running / waiting / capacity + per-DP load balance (supports 1D or 2D)
            has_d_run = any("running" in m[dr] for dr in ds_roles)
            d_cap = sum(int(m[dr].get("capacity", 0)) for dr in ds_roles)
            if has_d_run:
                d_run = sum(int(m[dr].get("running", 0)) for dr in ds_roles)
                d_wait = sum(int(m[dr].get("waiting", 0)) for dr in ds_roles)
                per_d_s = ""
                if len(ds_roles) > 1:
                    per_d_s = " [" + " ".join(
                        f"{('D1' if dr == 'D' else dr)}={int(m[dr].get('running', 0))}(kv={100.0 * float(m[dr].get('kv_usage', 0)):.1f}%)"
                        for dr in ds_roles
                    ) + "]"
                lines.append(
                    f"D 运行态: 瞬时运行={d_run}{per_d_s} (均 {d_run_mean:.1f} / 峰 {d_run_peak:.0f}) | "
                    f"总等待={d_wait} | 容量等待={d_cap}"
                )
            else:
                lines.append(f"D 运行态: 瞬时运行=(旧日志未采) | 容量等待={d_cap}")
            for dr in ds_roles:
                dp_r = m[dr].get("dp_running") or []
                dp_k = m[dr].get("dp_kv_usage") or []
                dp_w = m[dr].get("dp_waiting") or []
                n_dp_show = max(len(dp_r), len(dp_k))
                if n_dp_show > 1:
                    dp_items = []
                    for idx in range(n_dp_show):
                        r_v = f"{int(dp_r[idx])}" if idx < len(dp_r) else "-"
                        k_v = f"{100.0 * float(dp_k[idx]):.1f}%" if idx < len(dp_k) else "-"
                        w_v = f" w={int(dp_w[idx])}" if idx < len(dp_w) and int(dp_w[idx]) > 0 else ""
                        dp_items.append(f"DP{idx}[run={r_v} kv={k_v}{w_v}]")
                    lbl = "D 各 DP " if len(ds_roles) == 1 else (f"{'D1' if dr == 'D' else dr} 各DP ")
                    lines.append(f"{lbl}: " + " ".join(dp_items))

            # Prefix hit breakdown (Total = Local HBM + Mooncake External, plus per-P)
            q_local_tot = sum(max(0.0, m[p]["query"] - first[p]["query"]) for p in ps if p in first)
            q_ext_tot = sum(max(0.0, m[p].get("ext_query", 0.0) - first[p].get("ext_query", 0.0)) for p in ps if p in first)
            lh_tot = sum(max(0.0, m[p]["local_hit"] - first[p]["local_hit"]) for p in ps if p in first)
            eh_tot = sum(max(0.0, m[p]["ext_hit"] - first[p]["ext_hit"]) for p in ps if p in first)
            if q_local_tot > 0 or q_ext_tot > 0:
                per_p_hit = []
                q_tot = 0.0
                for p in ps:
                    if p in first:
                        ql = max(0.0, m[p]["query"] - first[p]["query"])
                        qe = max(0.0, m[p].get("ext_query", 0.0) - first[p].get("ext_query", 0.0))
                        qp = ql if ql > 0 else qe
                        q_tot += qp
                        hp = max(0.0, m[p]["local_hit"] - first[p]["local_hit"]) + max(0.0, m[p]["ext_hit"] - first[p]["ext_hit"])
                        per_p_hit.append(f"{p}={min(100.0, 100.0 * hp / qp):.1f}%" if qp > 0 else f"{p}=-")
                lines.append(
                    f"前缀命中: P合计 {min(100.0, 100.0 * (lh_tot + eh_tot) / q_tot):.1f}% = "
                    f"本地HBM {min(100.0, 100.0 * lh_tot / q_tot):.1f}% + Mooncake外部 {min(100.0, 100.0 * eh_tot / q_tot):.1f}%  "
                    f"({' '.join(per_p_hit)})"
                )
            elif eh_tot > 0:
                # P_PREFIX_CACHE=0 and telemetry lacked external_prefix_cache_queries_total:
                # prefer live /metrics scrape on active P nodes; fallback to client prompt tokens.
                live_q = live_h = 0.0
                live_per_p = []
                live_ok = (not args.run_dir or inflight > 0) and all(p_status.get(p) == "200" for p in ps)
                if live_ok:
                    for p in ps:
                        got = fetch_live_ext_prefix(env.get(p, ""))
                        if got is None or got[0] <= 0:
                            live_ok = False
                            break
                        live_q += got[0]
                        live_h += got[1]
                        live_per_p.append(f"{p}={min(100.0, 100.0 * got[1] / got[0]):.1f}%")
                if live_ok and live_q > 0:
                    pct = min(100.0, 100.0 * live_h / live_q)
                    lines.append(
                        f"前缀命中: P合计 {pct:.1f}% = 本地HBM 0.0% + Mooncake外部 {pct:.1f}%  "
                        f"({' '.join(live_per_p)})"
                    )
                else:
                    denom = max(eh_tot, float(sent_in_tok or in_tok))
                    if denom > 0:
                        pct = min(100.0, 100.0 * eh_tot / denom)
                        lines.append(
                            f"前缀命中: P合计 {pct:.1f}% = 本地HBM 0.0% + Mooncake外部 {pct:.1f}%  "
                            f"(ext_hit={fmt_num(eh_tot)} tok, 按输入token折算)"
                        )
                    else:
                        lines.append(f"前缀命中: Mooncake外部命中 {fmt_num(eh_tot)} tok (P_PREFIX_CACHE=0)")
            else:
                lines.append("前缀命中: P合计 -")

            # Mooncake Store occupancy (P + D) + Eviction summary
            p_st_each = " ".join(f"{p}={m['master'].get(p + '_segment_allocated_bytes', 0.0):.1f}G" for p in ps)
            p_st = sum(m["master"].get(p + "_segment_allocated_bytes", 0.0) for p in ps)
            p_cap = sum(m["master"].get(p + "_segment_total_capacity_bytes", 0.0) for p in ps) or (p_store_cfg * len(ps))
            d_st = sum(m["master"].get(dr + "_segment_allocated_bytes", 0.0) for dr in ds_roles)
            d_st_cap = sum(m["master"].get(dr + "_segment_total_capacity_bytes", 0.0) for dr in ds_roles) or (d_store_cfg * d_cnt_eff)
            p_st_pct = (100.0 * p_st / p_cap) if p_cap > 0 else 0.0
            if d_st_cap > 0 or d_st > 0:
                d_st_each = (
                    " (" + " ".join(
                        f"{('D1' if dr == 'D' else dr)}={m['master'].get(dr + '_segment_allocated_bytes', 0.0):.1f}G"
                        for dr in ds_roles
                    ) + ")"
                    if len(ds_roles) > 1 else ""
                )
                d_st_s = f" | D已用 {d_st:.1f}/{d_st_cap:.0f} GiB{d_st_each}"
            else:
                d_st_s = " | D已用 0.0 GiB"
            ev_map = m["master"].get("eviction") or {}
            ev_s = ""
            if ev_map:
                ev_parts = [f"{k}={v:.0f}" for k, v in sorted(ev_map.items()) if v > 0][:3]
                if ev_parts:
                    ev_s = " | Evict(" + " ".join(ev_parts) + ")"
            lines.append(f"Store   : P已用 {p_st:.1f}/{p_cap:.0f} GiB ({p_st_pct:.1f}%, {p_st_each}){d_st_s}{ev_s}")

            # D Main KV (Host DRAM) + D Indexer K (NPU HBM)
            kv_cur = sum(float(m[dr].get("kv_usage", 0.0)) for dr in ds_roles) / d_cnt_eff
            plan = dlog_info.get("plan") if dlog_info else None
            avail_hbm = dlog_info.get("avail_hbm_gib") if dlog_info else None
            ratio = float(dlog_info.get("ratio") or MAIN_TO_IDX_RATIO) if dlog_info else MAIN_TO_IDX_RATIO
            idx_dt = params.get("indexer_kv_dtype") or (dlog_info.get("indexer_kv_dtype") if dlog_info else None)
            idx_tag = f"[{idx_dt}] " if idx_dt else ""
            if plan and plan.get("host_gib", 0) > 0:
                host_dp = float(plan["host_gib"])
                host_tot = host_dp * d_dp * d_cnt_eff
                dev_dp = float(plan["device_gib"])
                keep_dev = bool(dlog_info["keep_device_kv_cache"])
                idx_dp = float(dlog_info["indexer_alloc_gib_per_dp"])
                limiter = plan.get("limiter", "?")
                lines.append(
                    f"D 主KV  : DRAM {host_tot * kv_cur:.1f}/{host_tot:.1f} GiB "
                    f"(逻辑KV {100.0 * kv_cur:.1f}%, 均 {100.0 * d_kv_mean:.1f}%, 峰 {100.0 * d_kv_peak:.1f}% | "
                    f"单DP {host_dp * kv_cur:.1f}/{host_dp:.1f}G | 瓶颈: {limiter})"
                )
                if keep_dev:
                    dev_cur = dev_dp * kv_cur
                    dev_pk = dev_dp * d_kv_peak
                    idx_note = f" | 纯IdxK {idx_dp * kv_cur:.2f}/{idx_dp:.2f}G"
                    if avail_hbm and avail_hbm > 0:
                        lines.append(
                            f"D HBM KV: {idx_tag}主KV+IdxK 单DP {dev_cur:.2f}/{dev_dp:.2f} GiB "
                            f"(占可用HBM {avail_hbm:.2f}G 的 {100.0 * dev_cur / avail_hbm:.1f}%, "
                            f"峰 {100.0 * dev_pk / avail_hbm:.1f}% | 满分配占 {100.0 * dev_dp / avail_hbm:.1f}%{idx_note})"
                        )
                    else:
                        lines.append(f"D HBM KV: {idx_tag}主KV+IdxK 单DP {dev_cur:.2f}/{dev_dp:.2f} GiB (峰 {dev_pk:.2f}G{idx_note})")
                elif avail_hbm and avail_hbm > 0:
                    idx_cur = idx_dp * kv_cur
                    idx_pk = idx_dp * d_kv_peak
                    lines.append(
                        f"D IdxK  : {idx_tag}HBM 单DP {idx_cur:.2f}/{idx_dp:.2f} GiB "
                        f"(占可用HBM {avail_hbm:.2f}G 的 {100.0 * idx_cur / avail_hbm:.1f}%, "
                        f"峰 {100.0 * idx_pk / avail_hbm:.1f}% | 满分配占 {100.0 * idx_dp / avail_hbm:.1f}%)"
                    )
                else:
                    lines.append(f"D IdxK  : {idx_tag}HBM 单DP {idx_dp * kv_cur:.2f}/{idx_dp:.2f} GiB (峰 {idx_dp * d_kv_peak:.2f}G)")
            else:
                host_dp = float(sparse_cfg)
                host_tot = host_dp * d_dp * d_cnt_eff
                dev_dp = host_dp / ratio
                lines.append(
                    f"D 主KV  : DRAM ~{host_tot * kv_cur:.1f}/{host_tot:.0f} GiB "
                    f"(逻辑KV {100.0 * kv_cur:.1f}%, 均 {100.0 * d_kv_mean:.1f}%, 峰 {100.0 * d_kv_peak:.1f}% | "
                    f"单DP ~{host_dp * kv_cur:.1f}/{host_dp:.0f}G, 按配额估算)"
                )
                if avail_hbm and avail_hbm > 0:
                    idx_cur = dev_dp * kv_cur
                    lines.append(
                        f"D IdxK  : {idx_tag}HBM 单DP ~{idx_cur:.2f}/{dev_dp:.2f} GiB "
                        f"(占可用HBM {avail_hbm:.2f}G 的 {100.0 * idx_cur / avail_hbm:.1f}%)"
                    )
                else:
                    lines.append(
                        f"D IdxK  : {idx_tag}HBM 单DP ~{dev_dp * kv_cur:.2f}/{dev_dp:.2f} GiB "
                        f"(按 {ratio:.2f}:1 估算; 峰 ~{dev_dp * d_kv_peak:.2f}G | 加 --fetch-dlog 查精确HBM上限)"
                    )

    if recent_errors:
        lines.append(f"最近失败 (共 {len(recent_errors)} 条，显示最新 3 条):")
        for wt, rid, msg in recent_errors[-3:]:
            ts = time.strftime("%H:%M:%S", time.localtime(wt)) if wt else "??:??:??"
            short = msg.replace("\n", " ")[:110]
            lines.append(f"  - [{ts}] {rid}: {short}")

    return "\n".join(lines)


def main():
    args = parse_args()
    dlog_cache = {}
    while True:
        out = render(args, dlog_cache)
        if args.once:
            print(out)
            return
        sys.stdout.write("\033[2J\033[H" + out + "\n")
        sys.stdout.flush()
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
PY
