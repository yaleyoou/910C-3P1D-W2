#!/usr/bin/env bash
# Real-time TUI monitor for 910C-3P1D-W2 / 4P2D AgentX & W2 benchmarks.
# Zero third-party dependencies (pure Python 3 stdlib + ANSI/Unicode box drawing).
# Usage:
#   bash watch.sh                       # Live TUI (refresh every 2s) on latest run; auto-saves on finish / Ctrl+C
#   bash watch.sh 1                     # Live TUI refreshing every 1s
#   bash watch.sh --once                # Render one frame and exit
#   bash watch.sh --once --save         # Render one frame and save watch-final.{txt,ansi,json} in run dir
#   bash watch.sh --run runs/.../p1     # Monitor a specific p1 run directory
#   bash watch.sh --plain               # Render without ANSI colors
set -euo pipefail
[[ -d /home/miniconda3/bin ]] && export PATH="/home/miniconda3/bin:$PATH"
cd "$(dirname "$0")"
exec python3 - "$@" <<'PY'
from __future__ import annotations
import argparse
import concurrent.futures
import glob
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.request

REPO = Path.cwd()
sys.path.insert(0, str(REPO / "tools"))
try:
    import analyze_indexer_kv as idx_mod
except Exception:
    idx_mod = None

MAIN_TO_IDX_RATIO = (78 * (512 + 64) * 2) / (21 * 256)  # 89856 / 5376 = 16.7143
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
SPARK_CHARS = "▁▂▃▄▅▆▇█"

# ANSI 256-color palette matching clean dark-mode terminal dashboards
RST = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[38;5;244m"
BORDER = "\x1b[38;5;240m"
CYAN = "\x1b[38;5;45m"
CYAN_B = "\x1b[1;38;5;45m"
GREEN = "\x1b[38;5;48m"
GREEN_B = "\x1b[1;38;5;48m"
YELLOW = "\x1b[38;5;220m"
RED = "\x1b[38;5;203m"
RED_B = "\x1b[1;38;5;203m"
PURPLE = "\x1b[38;5;141m"
PURPLE_B = "\x1b[1;38;5;141m"
WHITE = "\x1b[38;5;255m"
WHITE_B = "\x1b[1;38;5;255m"
GRAY = "\x1b[38;5;248m"
BG_GREEN = "\x1b[1;30;48;5;48m"
BG_YELLOW = "\x1b[1;30;48;5;220m"
BG_CYAN = "\x1b[1;30;48;5;45m"
BG_RED = "\x1b[1;97;48;5;203m"


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s)


def vis_len(s: str) -> int:
    clean = strip_ansi(s)
    total = 0
    for ch in clean:
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def truncate_ansi(s: str, max_w: int) -> str:
    if vis_len(s) <= max_w:
        return s
    out = []
    w = 0
    i = 0
    n = len(s)
    has_ansi = False
    while i < n:
        if s[i] == "\x1b":
            m = ANSI_RE.match(s, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                has_ansi = True
                continue
        ch = s[i]
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > max_w - 1:
            out.append("…")
            w += 1
            break
        out.append(ch)
        w += cw
        i += 1
    if has_ansi:
        out.append(RST)
    return "".join(out)


def pad_vis(s: str, width: int) -> str:
    s = truncate_ansi(s, width)
    gap = width - vis_len(s)
    return s + (" " * gap if gap > 0 else "")


def pct_color(pct: float, warn: float = 75.0, crit: float = 90.0) -> str:
    if pct >= crit:
        return RED
    if pct >= warn:
        return YELLOW
    return GREEN


def bar(frac: float, width: int, fill_color: str = CYAN, empty_color: str = BORDER) -> str:
    f = max(0.0, min(1.0, frac))
    filled = int(round(f * width))
    empty = width - filled
    return f"{fill_color}{'█' * filled}{empty_color}{'░' * empty}{RST}"


def sparkline(vals: list[float], width: int, color: str = GREEN) -> str:
    if not vals:
        return f"{DIM}{'·' * width}{RST}"
    if len(vals) > width:
        step = len(vals) / width
        sampled = [vals[int(i * step)] for i in range(width)]
    else:
        sampled = vals
    hi = max(sampled)
    lo = min(sampled)
    chars = []
    for v in sampled:
        if hi <= lo:
            idx = 4 if hi > 0 else 0
        else:
            idx = int(round((v - lo) / (hi - lo) * (len(SPARK_CHARS) - 1)))
        chars.append(SPARK_CHARS[max(0, min(len(SPARK_CHARS) - 1, idx))])
    pad_left = " " * max(0, width - len(chars))
    return f"{pad_left}{color}{''.join(chars)}{RST}"


def render_box(title: str, rows: list[str], width: int, right_title: str = "", border_color: str = BORDER, title_color: str = CYAN_B) -> list[str]:
    inner = width - 2
    left_hdr = f"{border_color}╭─ {title_color}{title}{RST}{border_color} "
    right_hdr = f" {DIM}{right_title}{RST}{border_color} ─╮{RST}" if right_title else f"─╮{RST}"
    dash_w = max(1, width - vis_len(left_hdr) - vis_len(right_hdr))
    top = f"{left_hdr}{'─' * dash_w}{right_hdr}"
    out = [top]
    for r in rows:
        body = pad_vis(r, inner - 2)
        out.append(f"{border_color}│{RST} {body} {border_color}│{RST}")
    out.append(f"{border_color}╰{'─' * inner}╯{RST}")
    return out


def hstack(left_lines: list[str], right_lines: list[str], gap: int = 2) -> list[str]:
    w_l = vis_len(left_lines[0]) if left_lines else 0
    w_r = vis_len(right_lines[0]) if right_lines else 0
    h = max(len(left_lines), len(right_lines))
    spacer = " " * gap
    out = []
    for i in range(h):
        l = left_lines[i] if i < len(left_lines) else (" " * w_l)
        r = right_lines[i] if i < len(right_lines) else (" " * w_r)
        out.append(l + spacer + r)
    return out


def parse_args():
    p = argparse.ArgumentParser(description="Real-time TUI monitor for 910C-3P1D-W2 / 4P2D AgentX")
    p.add_argument("interval", nargs="?", type=float, default=2.0, help="Refresh interval in seconds (default: 2)")
    p.add_argument("--once", action="store_true", help="Print one frame and exit without clearing screen")
    p.add_argument("--run", dest="run_dir", default=None, help="Explicit p1 run directory to watch")
    p.add_argument("--fetch-dlog", action="store_true", help="Prompt once for D sudo password if needed to cache exact HBM/DRAM startup plan")
    p.add_argument("--no-dlog", action="store_true", help="Skip SSH lookup of D d.log startup plan")
    p.add_argument("--plain", action="store_true", help="Strip ANSI colors (plain Unicode box drawing)")
    p.add_argument("--width", type=int, default=0, help="Override dashboard width in columns")
    p.add_argument("--save", nargs="?", const="AUTO", default=None, help="Save final snapshot (.txt/.ansi/.json) to prefix (default: <run_dir>/watch-final)")
    p.add_argument("--no-save", action="store_true", help="Disable automatic snapshot save on run finish / Ctrl+C")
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
            ps = int(parts[3]) if len(parts) >= 4 else None
            return int(parts[1]), int(parts[2]), ps
    return None, None, None


def latest_run(explicit: str | None) -> str | None:
    if explicit:
        p = Path(explicit)
        for sub in (p / "perf" / "p1", p / "p1"):
            if sub.is_dir():
                return str(sub)
        return explicit
    cands = glob.glob("runs/*/*/*/p1")
    if not cands:
        return None
    return max(cands, key=lambda d: max(
        [os.path.getmtime(d)] + [os.path.getmtime(f) for f in glob.glob(os.path.join(d, "*"))]
    ))


def check_http(url: str) -> str:
    try:
        with opener.open(url, timeout=0.8) as r:
            return str(r.status)
    except Exception:
        return "DOWN"


def check_all_http(targets: list[tuple[str, str]]) -> dict[str, str]:
    if not targets:
        return {}
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
        futs = {pool.submit(check_http, url): key for key, url in targets}
        for fut, key in futs.items():
            out[key] = fut.result()
    return out


def fetch_live_ext_prefix(ip: str):
    if not ip:
        return None
    try:
        with opener.open(f"http://{ip}:8100/metrics", timeout=1.5) as r:
            txt = r.read().decode("utf-8", errors="ignore")
    except Exception:
        return None
    q = h = 0.0
    found_q = False
    for line in txt.splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("vllm:external_prefix_cache_queries_total"):
            q += float(line.rsplit(" ", 1)[-1])
            found_q = True
        elif line.startswith("vllm:external_prefix_cache_hits_total"):
            h += float(line.rsplit(" ", 1)[-1])
    return (q, h) if found_q else None


def fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def fmt_num(n: float) -> str:
    if n >= 1e9:
        return f"{n / 1e9:.2f}B"
    if n >= 1e6:
        return f"{n / 1e6:.2f}M"
    if n >= 1e3:
        return f"{n / 1e3:.1f}k"
    return f"{n:.0f}"


def pct_val(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    return sorted_vals[int((len(sorted_vals) - 1) * q)]


def dist_summary(vals: list[float]) -> dict[str, float | None]:
    if not vals:
        return {"mean": None, "p50": None, "p90": None, "p95": None, "p99": None}
    s = sorted(vals)
    return {
        "mean": sum(s) / len(s),
        "p50": pct_val(s, 0.50),
        "p90": pct_val(s, 0.90),
        "p95": pct_val(s, 0.95),
        "p99": pct_val(s, 0.99),
    }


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
        "watermark": None,
        "ratio": MAIN_TO_IDX_RATIO,
    }


def try_fetch_dlog_header(run_p1_dir: str, env: dict, allow_ssh: bool = True, allow_prompt: bool = False):
    p1 = Path(run_p1_dir)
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
            pw = os.environ.get("SUDO_PASS") or getpass.getpass(f"Enter sudo password for D ({d_host}) to read exact HBM plan: ")
            cmd_pw = (
                f"f={shlex.quote(remote_dlog)}; "
                f"sudo -k -S -p '' -- bash -c 'head -n 4000 \"$1\" | grep -E \"$2\" || true' _ \"$f\" {shlex.quote(pattern)}"
            )
            proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", d_host, cmd_pw],
                input=pw + "\n", capture_output=True, text=True, timeout=10,
            )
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


def compute_spark_buckets(samples_xy: list[tuple[float, float]], t_lo: float, t_hi: float, n_bins: int) -> list[float]:
    if not samples_xy or t_hi <= t_lo or n_bins <= 0:
        return []
    span = t_hi - t_lo
    bins = [0.0] * n_bins
    for ts, val in samples_xy:
        if t_lo <= ts <= t_hi:
            idx = min(n_bins - 1, int((ts - t_lo) / span * n_bins))
            bins[idx] += val
    bin_s = span / n_bins
    return [b / bin_s for b in bins]


def fmt_lat(v: float | None, spec: str) -> str:
    return "-" if v is None else format(v, spec)


def collect_and_render(args, dlog_cache: dict, saved_notice: str = "") -> tuple[str, dict, str | None, bool]:
    env = load_env()
    d = latest_run(args.run_dir)
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    term_w = args.width if args.width > 0 else shutil.get_terminal_size((122, 40)).columns
    W = max(112, min(136, term_w))
    gap = 2
    lw = (W - gap) // 2
    rw = W - gap - lw

    is_finished = False
    if d and os.path.isdir(d):
        is_finished = any(
            os.path.isfile(os.path.join(d, rel))
            for rel in ("after.json", "agentx-client/summary.json", "finite-client/summary.json")
        )

    # Probe HTTP health in parallel (skip slow probes on already-finished offline runs)
    http_targets = []
    p_keys = ("P1", "P2", "P3", "P4", "P5", "P6", "P7")
    d_keys = ("D", "D2", "D3", "D4", "D5", "D6", "D7")
    if not (is_finished and args.once):
        for k in p_keys:
            if env.get(k):
                http_targets.append((k, f"http://{env[k]}:8100/health"))
        d1_ip = env.get("D") or env.get("D1") or ""
        if d1_ip:
            http_targets.append(("D1", f"http://{d1_ip}:8200/health"))
        for k in d_keys[1:]:
            if env.get(k):
                http_targets.append((k, f"http://{env[k]}:8200/health"))
        if env.get("P1"):
            http_targets.append(("Prx", f"http://{env['P1']}:8300/healthcheck"))
    health = check_all_http(http_targets)
    d_status = health.get("D1", "DOWN")
    p_status = {k: health.get(k, "DOWN") for k in p_keys if env.get(k)}

    if not d or not os.path.isdir(d):
        hdr = render_box(
            "◆ 910C PD-OFFLOAD MONITOR",
            [f"{BG_YELLOW} IDLE {RST}  No active run directory found under runs/*/*/*/p1"],
            W, right_title=now_str, border_color=CYAN, title_color=CYAN_B,
        )
        return "\n".join(hdr), {"timestamp": now_str, "run_dir": None, "status": "IDLE"}, None, False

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

    p_dp = int(params.get("p_dp", run_env.get("P_DP") or 1))
    d_dp = int(params.get("d_dp", run_env.get("D_DP") or 1))
    p_cnt = int(params.get("p_count") or sum(1 for k in p_keys if run_env.get(k)))
    d_cnt = max(1, int(params.get("d_count") or sum(1 for k in d_keys if (run_env.get(k) or (k == "D" and run_env.get("D1"))))))
    q_ds, q_sp, q_ps = lookup_case_quota(case_name)
    p_store_cfg = int(params.get("ps") if "ps" in params else (q_ps if q_ps is not None else int(run_env.get("P_STORE") or 64)))
    d_store_cfg = int(params.get("ds") if "ds" in params else (q_ds if q_ds is not None else 0))
    sparse_cfg = int(params.get("sparse") if "sparse" in params else (q_sp if q_sp is not None else 192))
    topo_str = f"{p_cnt}P[DP{p_dp}×TP{16 // p_dp}]+{d_cnt}D[DP{d_dp}×TP{16 // d_dp}]"

    # Fetch D d.log startup plan (cached in memory; checks local files first)
    dlog_info = None
    if not args.no_dlog:
        cached = dlog_cache.get(d)
        if cached is not None:
            dlog_info = cached if isinstance(cached, dict) else None
        else:
            allow_ssh = (d_status == "200") or args.fetch_dlog or (args.once and not is_finished)
            res = try_fetch_dlog_header(d, env, allow_ssh=allow_ssh, allow_prompt=args.fetch_dlog)
            if res is not None or allow_ssh:
                dlog_cache[d] = res if res is not None else False
            dlog_info = res

    # Parse client events
    ev_w2 = os.path.join(d, "finite-client", "events.jsonl")
    ev_ax = os.path.join(d, "agentx-client", "events.jsonl")
    ev = ev_w2 if os.path.exists(ev_w2) else (ev_ax if os.path.exists(ev_ax) else None)
    is_w2 = (ev == ev_w2)

    t0 = last_end = None
    sent = done = err = cancelled = inflight = peak_inflight = 0
    in_tok = out_tok = sent_in_tok = 0
    reused_turns = reused_tok = captured_tok = 0
    main_done = sub_done = 0
    tok_src_counts: dict[str, int] = {}
    match_counts: dict[str, int] = {}
    roots_started_set: set[str] = set()
    ev_parent_by_http: dict[str, str] = {}
    ttfts, tpots, e2es = [], [], []
    done_samples = []  # (end_unix, pt, ct, ttft, tpot)
    recent_errors = []

    if ev:
        cur_inflight = 0
        with open(ev, encoding="utf-8", errors="ignore") as f:
            for raw in f:
                if not raw.endswith("\n"):
                    continue
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    r = json.loads(raw)
                except Exception:
                    continue
                e = r.get("event")
                if e == "root_begin":
                    rid_root = r.get("root_id") or r.get("session_id")
                    if rid_root:
                        roots_started_set.add(rid_root)
                elif e == "send":
                    sent += 1
                    ept = r.get("expected_prompt_tokens")
                    sent_in_tok += int(ept if ept is not None else (r.get("prompt_tokens") or 0))
                    cur_inflight += 1
                    if cur_inflight > peak_inflight:
                        peak_inflight = cur_inflight
                    wt = r.get("wall_time")
                    if t0 is None and wt is not None:
                        t0 = float(wt)
                    rid_root = r.get("root_id") or r.get("session_id")
                    if rid_root:
                        roots_started_set.add(rid_root)
                    if r.get("http_request_id") and r.get("parent_http_request_id"):
                        ev_parent_by_http[r["http_request_id"]] = r["parent_http_request_id"]
                elif e == "done":
                    done += 1
                    cur_inflight = max(0, cur_inflight - 1)
                    if r.get("branch", "main") == "main":
                        main_done += 1
                    else:
                        sub_done += 1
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
                    mk = r.get("reuse_match_kind")
                    if mk:
                        match_counts[mk] = match_counts.get(mk, 0) + 1
                    elif r.get("turn_idx") == 0:
                        match_counts["fresh"] = match_counts.get("fresh", 0) + 1
                    eu = r.get("end_unix") or r.get("wall_time")
                    tf = float(r["ttft_s"]) if r.get("ttft_s") is not None else None
                    tp = float(r["tpot_ms"]) if r.get("tpot_ms") is not None else None
                    if eu is not None:
                        eu = float(eu)
                        last_end = max(last_end, eu) if last_end is not None else eu
                        done_samples.append((eu, pt, ct, tf, tp))
                    if tf is not None:
                        ttfts.append(tf)
                    if tp is not None:
                        tpots.append(tp)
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

    # Check summary.json for completed roots & snapshot tags
    roots_done_cnt = None
    roots_started_cnt = len(roots_started_set)
    snaps_done = []
    if not is_w2:
        cdir = Path(d) / "agentx-client"
        if cdir.is_dir():
            for sp in sorted(cdir.glob("snapshot_*s.json")):
                snaps_done.append(sp.stem.replace("snapshot_", ""))
            s_path = cdir / "summary.json"
            if s_path.is_file():
                so = json.loads(s_path.read_text(encoding="utf-8"))
                roots_done_cnt = so.get("roots_completed")
                roots_started_cnt = so.get("roots_started", roots_started_cnt)

    dur_cfg = float(params.get("duration_s") or 0)
    now_ref = time.time() if (inflight > 0 and not is_finished) else (last_end if last_end is not None else time.time())
    elapsed = max(1e-6, now_ref - t0) if t0 is not None else 0.0
    out_tps = out_tok / elapsed if elapsed > 0 else 0.0
    in_tps = in_tok / elapsed if elapsed > 0 else 0.0
    req_s = done / elapsed if elapsed > 0 else 0.0

    # Last 60s window metrics
    win_s = min(60.0, elapsed) if elapsed > 0 else 0.0
    win_cut = now_ref - 60.0
    win_recs = [x for x in done_samples if x[0] >= win_cut]
    recent_out_tps = (sum(x[2] for x in win_recs) / win_s) if win_s >= 1.0 else 0.0
    recent_in_tps = (sum(x[1] for x in win_recs) / win_s) if win_s >= 1.0 else 0.0
    win_ttft = dist_summary([x[3] for x in win_recs if x[3] is not None])
    win_tpot = dist_summary([x[4] for x in win_recs if x[4] is not None])

    ttft_st = dist_summary(ttfts)
    tpot_st = dist_summary(tpots)
    e2e_st = dist_summary(e2es)

    # Sparkline for output tok/s (last 10 min or full elapsed, 14 bins)
    spark_out_vals = []
    if done_samples and t0 is not None:
        sp_lo = max(t0, now_ref - max(120.0, min(600.0, elapsed)))
        spark_out_vals = compute_spark_buckets([(x[0], x[2]) for x in done_samples], sp_lo, now_ref, 14)

    fatal_alert = None
    fatal_p = os.path.join(d, "logs", "fatal-alert.json")
    if os.path.isfile(fatal_p):
        fatal_alert = json.loads(open(fatal_p, encoding="utf-8").read())

    # Status pill
    if fatal_alert is not None:
        status_pill = f"{BG_RED} ✖ FATAL   {RST}"
        status_name = "FATAL"
    elif is_finished:
        status_pill = f"{BG_CYAN} ■ DONE    {RST}"
        status_name = "DONE"
    elif ev and dur_cfg > 0 and elapsed >= dur_cfg and inflight > 0:
        status_pill = f"{BG_YELLOW} ● DRAIN   {RST}"
        status_name = "DRAIN"
    elif ev and (done > 0 or inflight > 0):
        status_pill = f"{BG_GREEN} ● RUNNING {RST}"
        status_name = "RUNNING"
    else:
        status_pill = f"{BG_YELLOW} ● STARTUP {RST}"
        status_name = "STARTUP"

    # Parse telemetry (metrics.jsonl + before.json)
    samples = []
    first = None
    m = None
    mp = os.path.join(d, "metrics.jsonl")
    if os.path.exists(mp):
        with open(mp, encoding="utf-8", errors="ignore") as f:
            for raw in f:
                if not raw.endswith("\n"):
                    continue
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

    # Parse Scheme-1 per-tag DRAM KV page hit log on P1
    dhp = os.path.join(d, "logs", "d-dram-hits.jsonl")
    dram_hits = None
    if os.path.exists(dhp):
        hit_rows = []
        with open(dhp, encoding="utf-8") as df:
            for raw in df:
                if not raw.endswith("\n"):
                    continue
                s = raw.strip()
                if s:
                    hit_rows.append(json.loads(s))
        if hit_rows:
            n_req = len(hit_rows)
            n_dram_hit = n_dec_hit = 0
            tot_ptok = tot_htok = tot_hpg = tot_dpg = 0
            by_tag_raw: dict[str, dict] = {}
            tag_by_http: dict[str, str] = {}
            for rec in hit_rows:
                hid = rec["http"]
                if hid is not None:
                    tag_by_http[hid] = rec["tag"]
            same_tag = same_dec = diff_tag = 0
            for rec in hit_rows:
                tag = rec["tag"]
                ptok = int(rec["prompt_tokens"])
                htok = int(rec["local_hit_tokens"])
                hpg = int(rec["local_hit_pages"])
                dpg = int(rec["decode_hit_pages"])
                tot_ptok += ptok
                tot_htok += htok
                tot_hpg += hpg
                tot_dpg += dpg
                if hpg > 0:
                    n_dram_hit += 1
                if dpg > 0:
                    n_dec_hit += 1
                bt = by_tag_raw.get(tag)
                if bt is None:
                    bt = {
                        "requests": 0,
                        "dram_hit_requests": 0,
                        "decode_hit_requests": 0,
                        "prompt_tokens": 0,
                        "local_hit_tokens": 0,
                        "local_hit_pages": 0,
                        "decode_hit_pages": 0,
                    }
                    by_tag_raw[tag] = bt
                bt["requests"] += 1
                bt["prompt_tokens"] += ptok
                bt["local_hit_tokens"] += htok
                bt["local_hit_pages"] += hpg
                bt["decode_hit_pages"] += dpg
                if hpg > 0:
                    bt["dram_hit_requests"] += 1
                if dpg > 0:
                    bt["decode_hit_requests"] += 1
                hid = rec["http"]
                if hid is not None and hid in ev_parent_by_http:
                    prev_t = tag_by_http.get(ev_parent_by_http[hid])
                    if prev_t is not None:
                        if prev_t == tag:
                            same_tag += 1
                            if dpg > 0:
                                same_dec += 1
                        else:
                            diff_tag += 1
            by_tag = {}
            for tag in sorted(by_tag_raw):
                bt = by_tag_raw[tag]
                cnt = bt["requests"]
                by_tag[tag] = {
                    **bt,
                    "dram_hit_req_pct": round(100.0 * bt["dram_hit_requests"] / cnt, 2),
                    "decode_hit_req_pct": round(100.0 * bt["decode_hit_requests"] / cnt, 2),
                    "avg_hit_pages": round(bt["local_hit_pages"] / cnt, 2),
                    "avg_decode_pages": round(bt["decode_hit_pages"] / cnt, 2),
                    "token_hit_pct": round((100.0 * bt["local_hit_tokens"] / bt["prompt_tokens"]) if bt["prompt_tokens"] else 0.0, 2),
                }
            dram_hits = {
                "requests": n_req,
                "dram_hit_requests": n_dram_hit,
                "dram_hit_req_pct": 100.0 * n_dram_hit / n_req,
                "decode_hit_requests": n_dec_hit,
                "decode_hit_req_pct": 100.0 * n_dec_hit / n_req,
                "prompt_tokens": tot_ptok,
                "local_hit_tokens": tot_htok,
                "token_hit_pct": (100.0 * tot_htok / tot_ptok) if tot_ptok else 0.0,
                "avg_hit_pages": tot_hpg / n_req,
                "avg_decode_pages": tot_dpg / n_req,
                "avg_decode_pages_when_hit": (tot_dpg / n_dec_hit) if n_dec_hit else 0.0,
                "tags_count": len(by_tag),
                "followup_same_tag": same_tag,
                "followup_same_tag_decode_hit": same_dec,
                "followup_diff_tag": diff_tag,
                "by_tag": by_tag,
            }

    # --- Header Box ---
    chk_tok = int(params.get("p_max_num_batched_tokens") or run_env.get("P_MAX_NUM_BATCHED_TOKENS") or 4096)
    apc_on = "ON" if int(params.get("p_prefix_cache", run_env.get("P_PREFIX_CACHE", 1))) else "OFF"
    idx_dt = params.get("indexer_kv_dtype") or (dlog_info.get("indexer_kv_dtype") if dlog_info else None) or run_env.get("INDEXER_KV_DTYPE") or "bf16"
    wm_val = params["d_watermark"] if "d_watermark" in params else (dlog_info.get("watermark") if dlog_info else None)
    wm_s = f"wm={wm_val:g}" if wm_val is not None else "wm=-"
    trial_short = trial_name[7:] if trial_name.startswith("agentx_") else trial_name
    phase_tag = f" {DIM}({phase}){RST}" if phase != "perf" else ""
    meta_cfg = f"{CYAN}{topo_str}{RST} {DIM}B=128 chk={chk_tok} apc={apc_on} idx={idx_dt} {wm_s}{RST}"
    hdr_l1 = f"{status_pill} {WHITE_B}{case_name}/{trial_short}{RST}{phase_tag} {meta_cfg}"

    if is_w2:
        prog_frac = min(1.0, done / 985.0)
        el_s = f"W2 {done}/985 {fmt_dur(elapsed)}"
    elif dur_cfg > 0:
        prog_frac = min(1.0, elapsed / dur_cfg)
        el_s = f"Elapsed {WHITE_B}{fmt_dur(elapsed)}{RST}{DIM}/{fmt_dur(dur_cfg)}{RST}"
    else:
        prog_frac = 0.0
        el_s = f"Elapsed {WHITE_B}{fmt_dur(elapsed)}{RST}"
    snap_tag = f"snaps:{','.join(snaps_done)}" if snaps_done else (f"snaps:{params.get('snapshot_secs')}" if params.get("snapshot_secs") else "")
    health_bits = []
    for k, _ in http_targets:
        st = health[k]
        dot = f"{GREEN}●{RST}" if st == "200" else f"{RED}●{RST}"
        health_bits.append(f"{GRAY}{k}{RST}{dot}")
    health_s = " ".join(health_bits) if health_bits else f"{DIM}(offline snapshot){RST}"
    hdr_l2 = f"{el_s}  {bar(prog_frac, 22, CYAN)} {CYAN_B}{100.0 * prog_frac:5.1f}%{RST}  {GREEN}{snap_tag}{RST}   {health_s}"
    header_box = render_box("◆ 910C PD-OFFLOAD MONITOR", [hdr_l1, hdr_l2], W, right_title=now_str, border_color=CYAN, title_color=CYAN_B)

    # --- Row 1 Left: Throughput & Preserved Thinking (6 lines) ---
    avg_in_s = fmt_num(in_tok / done) if done else "-"
    avg_out_s = fmt_num(out_tok / done) if done else "-"
    err_s = f"{RED_B}{err}{RST}" if err > 0 else f"{GREEN}0{RST}"
    turn_pct = (100.0 * reused_turns / done) if done else 0.0
    reuse_pct = (100.0 * reused_tok / captured_tok) if captured_tok else 0.0
    exact_ok = bool(tok_src_counts) and set(tok_src_counts.keys()) <= {"vllm_return_token_ids", "choices.token_ids"}
    if params.get("reuse_decoded_tokens") or reused_tok > 0 or tok_src_counts:
        badge = f"{GREEN}exact_ids ✓{RST}" if exact_ok else f"{YELLOW}{','.join(sorted(tok_src_counts)) or params.get('reuse_policy', 'on')}{RST}"
        think_line = f"{GRAY}Think   {RST} reuse={WHITE_B}{fmt_num(reused_tok)}{RST} {DIM}({reuse_pct:.1f}%){RST}  turns={CYAN}{turn_pct:.0f}%{RST}  {badge}"
    else:
        think_line = f"{GRAY}Think   {RST} {DIM}closed-loop reuse OFF{RST}"
    rt_s = f"{roots_done_cnt}/{roots_started_cnt}" if roots_done_cnt is not None else f"-/{roots_started_cnt}"
    n_app = match_counts.get("spec_append", 0) + match_counts.get("fit_reuse", 0) + match_counts.get("preserve_reuse", 0) + match_counts.get("closed_loop", 0)
    n_trm = match_counts.get("spec_trim_delta", 0)
    n_fr = match_counts.get("fresh", 0)
    n_rw = match_counts.get("spec_rewind", 0)
    left1_rows = [
        f"{GRAY}Output  {RST} {GREEN_B}{out_tps:7.1f}{RST} {DIM}tok/s{RST}  {GRAY}60s{RST} {WHITE_B}{recent_out_tps:7.1f}{RST}  {sparkline(spark_out_vals, 14, GREEN)}",
        f"{GRAY}Input   {RST} {CYAN}{fmt_num(in_tps):>7}{RST} {DIM}tok/s{RST}  {GRAY}60s{RST} {WHITE}{fmt_num(recent_in_tps):>7}{RST}  {GRAY}qps{RST} {WHITE}{req_s:.2f}{RST}",
        f"{GRAY}Avg Len {RST} in={WHITE}{avg_in_s}{RST}  out={WHITE}{avg_out_s}{RST}  tot {DIM}{fmt_num(in_tok)}/{fmt_num(out_tok)}{RST}",
        f"{GRAY}Request {RST} ok={WHITE_B}{done:,}{RST} {DIM}(m{main_done}/s{sub_done}){RST}  inf={CYAN_B}{inflight}{RST}{DIM}(pk{peak_inflight}){RST}  err={err_s}",
        think_line,
        f"{GRAY}Lineage {RST} rt={WHITE}{rt_s}{RST}  app={GREEN}{n_app}{RST} trm={YELLOW}{n_trm}{RST} fr={CYAN}{n_fr}{RST} rw={PURPLE}{n_rw}{RST}",
    ]
    left1_box = render_box("Throughput & Preserved Thinking", left1_rows, lw, right_title="done-based")

    # --- Telemetry-derived values for Row 1 Right, Row 2, Row 3 ---
    ps = [k for k in p_keys if m and k in m]
    ds_roles = ([k for k in d_keys if k in m] or (["D"] if "D" in m else [])) if m else []
    d_cnt_eff = max(1, len(ds_roles)) if ds_roles else d_cnt
    telem_age_s = max(0, int(time.time() - float(m["time"]))) if (m and "time" in m and not is_finished) else 0

    # Prefix hit rate (overall + last 60s + sparkline)
    p_hit_pct = p_loc_pct = p_ext_pct = p_hit_60s = None
    per_p_hit_items = []
    spark_hit_vals = []
    p_hit_tot_tok = p_q_tot_tok = 0.0

    if m and first and ps:
        q_local = sum(max(0.0, m[p]["query"] - first[p]["query"]) for p in ps if p in first)
        q_ext = sum(max(0.0, m[p].get("ext_query", 0.0) - first[p].get("ext_query", 0.0)) for p in ps if p in first)
        lh = sum(max(0.0, m[p]["local_hit"] - first[p]["local_hit"]) for p in ps if p in first)
        eh = sum(max(0.0, m[p]["ext_hit"] - first[p]["ext_hit"]) for p in ps if p in first)
        if q_local > 0 or q_ext > 0:
            q_tot = 0.0
            for p in ps:
                if p in first:
                    ql = max(0.0, m[p]["query"] - first[p]["query"])
                    qe = max(0.0, m[p].get("ext_query", 0.0) - first[p].get("ext_query", 0.0))
                    qp = ql if ql > 0 else qe
                    q_tot += qp
                    hp = max(0.0, m[p]["local_hit"] - first[p]["local_hit"]) + max(0.0, m[p]["ext_hit"] - first[p]["ext_hit"])
                    per_p_hit_items.append(f"{p}:{min(100.0, 100.0 * hp / qp):.0f}" if qp > 0 else f"{p}:-")
            if q_tot > 0:
                p_hit_pct = min(100.0, 100.0 * (lh + eh) / q_tot)
                p_loc_pct = min(100.0, 100.0 * lh / q_tot)
                p_ext_pct = min(100.0, 100.0 * eh / q_tot)
                p_hit_tot_tok = lh + eh
                p_q_tot_tok = q_tot
        elif eh > 0:
            denom = max(eh, float(sent_in_tok or in_tok))
            if denom > 0:
                p_hit_pct = p_ext_pct = min(100.0, 100.0 * eh / denom)
                p_loc_pct = 0.0
                p_hit_tot_tok = eh
                p_q_tot_tok = denom

        # 60s window prefix hit & sparkline from metrics.jsonl intervals
        ref_t = float(m["time"])
        s60 = next((s for s in reversed(samples) if float(s["time"]) <= ref_t - 60.0), first)
        q60 = sum(max(0.0, m[p]["query"] - s60[p]["query"]) or max(0.0, m[p].get("ext_query", 0.0) - s60[p].get("ext_query", 0.0)) for p in ps if p in s60)
        h60 = sum(max(0.0, m[p]["local_hit"] - s60[p]["local_hit"]) + max(0.0, m[p]["ext_hit"] - s60[p]["ext_hit"]) for p in ps if p in s60)
        if q60 > 0:
            p_hit_60s = min(100.0, 100.0 * h60 / q60)

        # Build 14-point sparkline of interval hit rates
        tail_s = samples[-min(len(samples), 140):]
        if len(tail_s) >= 2:
            step = max(1, (len(tail_s) - 1) // 14)
            for idx_s in range(0, len(tail_s) - 1, step):
                a, b = tail_s[idx_s], tail_s[min(len(tail_s) - 1, idx_s + step)]
                dq = sum(max(0.0, b[p]["query"] - a[p]["query"]) or max(0.0, b[p].get("ext_query", 0.0) - a[p].get("ext_query", 0.0)) for p in ps if p in a and p in b)
                dh = sum(max(0.0, b[p]["local_hit"] - a[p]["local_hit"]) + max(0.0, b[p]["ext_hit"] - a[p]["ext_hit"]) for p in ps if p in a and p in b)
                if dq > 0:
                    spark_hit_vals.append(min(100.0, 100.0 * dh / dq))

    # --- Row 1 Right: Latency & Prefix Hit Rate (6 lines) ---
    hit_s = f"{GREEN_B}{p_hit_pct:6.2f}%{RST}" if p_hit_pct is not None else f"{DIM}     -%{RST}"
    hit60_s = f"{WHITE_B}{p_hit_60s:6.2f}%{RST}" if p_hit_60s is not None else f"{DIM}     -%{RST}"
    if p_hit_pct is not None:
        split_s = f"loc={CYAN}{p_loc_pct:.1f}%{RST} ext={PURPLE}{p_ext_pct:.1f}%{RST} {DIM}{' '.join(per_p_hit_items[:4])}{RST}"
    else:
        split_s = f"{DIM}waiting for prefix cache counters...{RST}"
    ttft_60_s = f"{win_ttft['mean']:.1f}/{win_ttft['p95']:.1f}" if win_ttft["mean"] is not None else "-"
    tpot_60_s = f"{win_tpot['mean']:.1f}/{win_tpot['p95']:.1f}" if win_tpot["mean"] is not None else "-"
    right1_rows = [
        f"{GRAY}Prefix  {RST} {hit_s}  {GRAY}60s{RST} {hit60_s}  {sparkline(spark_hit_vals, 14, CYAN)}",
        f"{GRAY}Split   {RST} {split_s}",
        f"{DIM}{'Metric':<8} {'Mean':>6} {'P50':>6} {'P90':>6} {'P95':>6} {'P99':>6}  {'60s':>9}{RST}",
        f"{CYAN}TTFT(s) {RST} {WHITE}{fmt_lat(ttft_st['mean'], '6.2f')}{RST} {WHITE_B}{fmt_lat(ttft_st['p50'], '6.2f')}{RST} {WHITE}{fmt_lat(ttft_st['p90'], '6.2f')}{RST} {YELLOW}{fmt_lat(ttft_st['p95'], '6.2f')}{RST} {RED}{fmt_lat(ttft_st['p99'], '6.2f')}{RST}  {DIM}{ttft_60_s:>9}{RST}",
        f"{PURPLE}TPOT(ms){RST} {WHITE}{fmt_lat(tpot_st['mean'], '6.1f')}{RST} {WHITE_B}{fmt_lat(tpot_st['p50'], '6.1f')}{RST} {WHITE}{fmt_lat(tpot_st['p90'], '6.1f')}{RST} {YELLOW}{fmt_lat(tpot_st['p95'], '6.1f')}{RST} {WHITE}{fmt_lat(tpot_st['p99'], '6.1f')}{RST}  {DIM}{tpot_60_s:>9}{RST}",
        f"{GRAY}E2E (s) {RST} {WHITE}{fmt_lat(e2e_st['mean'], '6.1f')}{RST} {WHITE_B}{fmt_lat(e2e_st['p50'], '6.1f')}{RST} {WHITE}{fmt_lat(e2e_st['p90'], '6.1f')}{RST} {WHITE}{fmt_lat(e2e_st['p95'], '6.1f')}{RST} {WHITE}{fmt_lat(e2e_st['p99'], '6.1f')}{RST}  {DIM}{'n=' + str(done):>9}{RST}",
    ]
    right1_box = render_box("Latency & Prefix Hit Rate", right1_rows, rw)

    # --- Row 2 & Row 3 calculations ---
    p_max_seqs = int(params.get("p_max_num_seqs") or run_env.get("P_MAX_NUM_SEQS") or 4)
    d_max_seqs = int(params.get("d_max_num_seqs") or run_env.get("D_MAX_NUM_SEQS") or 20)
    p_max_slots = max(1, (len(ps) or p_cnt) * p_dp * p_max_seqs)
    d_max_slots = max(1, d_cnt_eff * d_dp * d_max_seqs)

    left2_rows = []
    right2_rows = []
    bottom_rows = []
    snap_data = {
        "timestamp": now_str,
        "run_dir": d,
        "case": case_name,
        "trial": trial_name,
        "phase": phase,
        "status": status_name,
        "topology": topo_str,
        "elapsed_s": round(elapsed, 2),
        "throughput": {
            "output_tok_s": round(out_tps, 2),
            "output_tok_s_60s": round(recent_out_tps, 2),
            "input_tok_s": round(in_tps, 2),
            "req_s": round(req_s, 3),
            "done": done,
            "inflight": inflight,
            "peak_inflight": peak_inflight,
            "errors": err,
        },
        "latency": {"ttft_s": ttft_st, "tpot_ms": tpot_st, "e2e_s": e2e_st},
        "prefix_hit_pct": {"total": p_hit_pct, "local": p_loc_pct, "external": p_ext_pct, "recent_60s": p_hit_60s},
        "d_dram_hits": dram_hits,
        "fatal_alert": fatal_alert,
    }

    if m and ps and ds_roles:
        active = [s for s in samples if t0 is None or float(s["time"]) >= t0] or samples
        p_run_hist = [sum(float(s[p].get("running", 0)) for p in ps if p in s) for s in active]
        p_kv_hist = [sum(float(s[p].get("kv_usage", 0)) for p in ps if p in s) / len(ps) for s in active]
        d_run_hist = [sum(float(s[dr].get("running", 0)) for dr in ds_roles if dr in s) for s in active]
        d_kv_hist = [sum(float(s[dr].get("kv_usage", 0)) for dr in ds_roles if dr in s) / d_cnt_eff for s in active]

        p_run_cur = sum(float(m[p].get("running", 0)) for p in ps)
        p_run_mean = sum(p_run_hist) / len(p_run_hist)
        p_run_peak = max(p_run_hist)
        p_wait_cur = int(sum(float(m[p].get("waiting", 0)) for p in ps))

        p_kv_cur = sum(float(m[p].get("kv_usage", 0)) for p in ps) / len(ps)
        p_kv_mean = sum(p_kv_hist) / len(p_kv_hist)
        p_kv_peak = max(p_kv_hist)

        d_run_cur = sum(float(m[dr].get("running", 0)) for dr in ds_roles)
        d_run_mean = sum(d_run_hist) / len(d_run_hist)
        d_run_peak = max(d_run_hist)
        d_wait_cur = int(sum(float(m[dr].get("waiting", 0)) for dr in ds_roles))
        d_cap_cur = int(sum(float(m[dr].get("capacity", 0)) for dr in ds_roles))

        d_kv_cur = sum(float(m[dr].get("kv_usage", 0)) for dr in ds_roles) / d_cnt_eff
        d_kv_mean = sum(d_kv_hist) / len(d_kv_hist)
        d_kv_peak = max(d_kv_hist)

        # Store & DRAM pool bars (Left Card 2)
        p_st = sum(float(m["master"].get(p + "_segment_allocated_bytes", 0.0)) for p in ps)
        p_cap = sum(float(m["master"].get(p + "_segment_total_capacity_bytes", 0.0)) for p in ps) or float(p_store_cfg * len(ps))
        d_st = sum(float(m["master"].get(dr + "_segment_allocated_bytes", 0.0)) for dr in ds_roles)
        d_st_cap = sum(float(m["master"].get(dr + "_segment_total_capacity_bytes", 0.0)) for dr in ds_roles) or float(d_store_cfg * d_cnt_eff)
        tot_st = p_st + d_st
        tot_st_cap = max(1.0, p_cap + d_st_cap)
        tot_st_pct = 100.0 * tot_st / tot_st_cap
        ev_map = m["master"].get("eviction") or {}
        ev_cnt = int(round(float(ev_map.get("master_attempted_evictions_total", 0.0))))

        bar_w = max(8, min(14, lw - 42))
        left2_rows.append(
            f"{GRAY}Store   {RST} {bar(tot_st_pct / 100.0, bar_w, pct_color(tot_st_pct))} "
            f"{WHITE_B}{tot_st_pct:5.1f}%{RST} {tot_st:5.0f}/{tot_st_cap:.0f}G {DIM}ev={ev_cnt}{RST}"
        )
        for p in ps:
            pu = float(m["master"].get(p + "_segment_allocated_bytes", 0.0))
            pc = float(m["master"].get(p + "_segment_total_capacity_bytes", 0.0)) or float(p_store_cfg)
            ppct = (100.0 * pu / pc) if pc > 0 else 0.0
            ppk = max(float(s["master"].get(p + "_segment_allocated_bytes", 0.0)) for s in active)
            ppk_pct = (100.0 * ppk / pc) if pc > 0 else 0.0
            left2_rows.append(
                f"{CYAN}{p:<8}{RST} {bar(ppct / 100.0, bar_w, pct_color(ppct, 80.0, 90.0))} "
                f"{WHITE}{ppct:5.1f}%{RST} {pu:5.1f}/{pc:.0f}G {DIM}pk {ppk_pct:4.1f}%{RST}"
            )

        plan = dlog_info.get("plan") if dlog_info else None
        avail_hbm = dlog_info.get("avail_hbm_gib") if dlog_info else None
        ratio = float(dlog_info.get("ratio") or MAIN_TO_IDX_RATIO) if dlog_info else MAIN_TO_IDX_RATIO
        keep_dev = bool(dlog_info.get("keep_device_kv_cache")) if dlog_info else False
        if plan and plan.get("host_gib", 0) > 0:
            host_dp = float(plan["host_gib"])
            dev_dp = float(plan["device_gib"])
            idx_dp = float(dlog_info["indexer_alloc_gib_per_dp"])
            limiter = plan.get("limiter", "?")
        else:
            host_dp = float(sparse_cfg)
            dev_dp = host_dp / ratio
            idx_dp = dev_dp
            limiter = "est"
        host_node = host_dp * d_dp
        host_tot = host_node * d_cnt_eff
        d_dram_used = host_tot * d_kv_cur
        left2_rows.append(
            f"{GRAY}D DRAM  {RST} {bar(d_kv_cur, bar_w, PURPLE)} "
            f"{WHITE_B}{100.0 * d_kv_cur:5.1f}%{RST} {d_dram_used:5.0f}/{host_tot:.0f}G {DIM}a{100.0 * d_kv_mean:.0f}/p{100.0 * d_kv_peak:.0f}%{RST}"
        )
        for dr in ds_roles:
            lbl = ("D1" if len(ds_roles) > 1 else "D") if dr == "D" else dr
            dk_cur = float(m[dr].get("kv_usage", 0.0))
            dk_pk = max(float(s[dr].get("kv_usage", 0.0)) for s in active if dr in s)
            st_extra = f" s{float(m['master'].get(dr + '_segment_allocated_bytes', 0.0)):.0f}G" if d_st_cap > 0 else ""
            left2_rows.append(
                f"{PURPLE}{lbl:<8}{RST} {bar(dk_cur, bar_w, PURPLE)} "
                f"{WHITE}{100.0 * dk_cur:5.1f}%{RST} {host_node * dk_cur:5.1f}/{host_node:.0f}G {DIM}pk {100.0 * dk_pk:4.1f}%{st_extra}{RST}"
            )

        # Right Card 2: Batch Utilization, HBM Utilization & Tag DRAM Hit (Scheme-1)
        rb_w = 6
        p_util = 100.0 * p_run_mean / p_max_slots
        d_util = 100.0 * d_run_mean / d_max_slots
        right2_rows.append(
            f"{GRAY}P Batch {RST} {bar(p_util / 100.0, rb_w, CYAN)} "
            f"{WHITE}{p_run_cur:3.0f}{RST} | {CYAN_B}{p_run_mean:5.1f}/{p_max_slots}{RST} {p_util:4.1f}% pk{p_run_peak:<3.0f} w{p_wait_cur}"
        )
        right2_rows.append(
            f"{GRAY}D Batch {RST} {bar(d_util / 100.0, rb_w, PURPLE)} "
            f"{WHITE}{d_run_cur:3.0f}{RST} | {PURPLE_B}{d_run_mean:5.1f}/{d_max_slots}{RST} {d_util:4.1f}% pk{d_run_peak:<3.0f} w{d_wait_cur}/c{d_cap_cur}"
        )
        right2_rows.append(
            f"{GRAY}P HBM   {RST} {bar(p_kv_mean, rb_w, pct_color(100.0 * p_kv_mean))} "
            f"{WHITE}{100.0 * p_kv_cur:4.1f}%{RST} | avg {WHITE_B}{100.0 * p_kv_mean:4.1f}%{RST} pk {pct_color(100.0 * p_kv_peak)}{100.0 * p_kv_peak:4.1f}%{RST}"
        )

        hbm_dp = dev_dp if keep_dev else idx_dp
        hbm_cur_g = hbm_dp * d_kv_cur
        hbm_mean_g = hbm_dp * d_kv_mean
        hbm_pk_g = hbm_dp * d_kv_peak
        if avail_hbm and avail_hbm > 0:
            dh_c = 100.0 * hbm_cur_g / avail_hbm
            dh_m = 100.0 * hbm_mean_g / avail_hbm
            dh_p = 100.0 * hbm_pk_g / avail_hbm
            alloc_pct = 100.0 * hbm_dp / avail_hbm
            right2_rows.append(
                f"{GRAY}D HBM   {RST} {bar(dh_m / 100.0, rb_w, pct_color(dh_m))} "
                f"{WHITE}{dh_c:4.1f}%{RST} | avg {WHITE_B}{dh_m:4.1f}%{RST} pk {pct_color(dh_p)}{dh_p:4.1f}%{RST} {DIM}({hbm_mean_g:.1f}/{avail_hbm:.1f}G){RST}"
            )
            d_lim_extra = f"{hbm_dp:.1f}/{avail_hbm:.1f}G({alloc_pct:.0f}%)"
        else:
            dh_c = dh_m = dh_p = None
            right2_rows.append(
                f"{GRAY}D HBM   {RST} {bar(d_kv_mean, rb_w, PURPLE)} "
                f"{WHITE}{hbm_cur_g:.1f}G{RST} | avg {WHITE_B}{hbm_mean_g:.1f}G{RST} pk {hbm_pk_g:.1f}G {DIM}(no dlog){RST}"
            )
            d_lim_extra = f"~{hbm_dp:.1f}G/DP"

        # D-side Prometheus local DRAM prefix hit (always available when telemetry scrapes D)
        dq_tot = sum(max(0.0, float(m[dr].get("query", 0.0)) - float(first[dr].get("query", 0.0))) for dr in ds_roles if dr in first)
        dh_tot = sum(max(0.0, float(m[dr].get("local_hit", 0.0)) - float(first[dr].get("local_hit", 0.0))) for dr in ds_roles if dr in first)
        d_prom_s = f"D_prom={min(100.0, 100.0 * dh_tot / dq_tot):.1f}%" if dq_tot > 0 else "D_prom=-"
        keep_note = f"{RED}keepDev=ON{RST} " if keep_dev else ""
        right2_rows.append(f"{GRAY}D Plan  {RST} {keep_note}lim={CYAN}{limiter}{RST} | {d_lim_extra} | {DIM}{d_prom_s}{RST}")

        if dram_hits is not None:
            right2_rows.append(
                f"{GRAY}Tag Hit {RST} DRAM {GREEN_B}{dram_hits['dram_hit_requests']}/{dram_hits['requests']}{RST} ({dram_hits['dram_hit_req_pct']:.1f}%) | "
                f"DecPg {PURPLE_B}{dram_hits['decode_hit_requests']}/{dram_hits['requests']}{RST} ({dram_hits['decode_hit_req_pct']:.1f}%)"
            )
            right2_rows.append(
                f"{GRAY}Avg Hit {RST} {WHITE_B}{dram_hits['avg_hit_pages']:.1f}{RST}pg ({CYAN}{dram_hits['token_hit_pct']:.1f}%{RST}t) | "
                f"Dec {WHITE_B}{dram_hits['avg_decode_pages']:.1f}{RST} {DIM}(hit {dram_hits['avg_decode_pages_when_hit']:.1f}pg){RST}"
            )
            right2_rows.append(
                f"{GRAY}Session {RST} same_tag={WHITE}{dram_hits['followup_same_tag']}{RST} "
                f"(dec_hit {GREEN}{dram_hits['followup_same_tag_decode_hit']}{RST}) | "
                f"diff_tag={YELLOW}{dram_hits['followup_diff_tag']}{RST} {DIM}({dram_hits['tags_count']}t){RST}"
            )
        else:
            right2_rows.append(f"{GRAY}Tag Hit {RST} {DIM}waiting for logs/d-dram-hits.jsonl (Scheme-1){RST}")
            right2_rows.append(f"{GRAY}Avg Hit {RST} {DIM}{d_prom_s}{RST}")
            right2_rows.append(f"{GRAY}Session {RST} {DIM}-{RST}")

        # Balance left2 and right2 height cleanly
        max_r2 = max(len(left2_rows), len(right2_rows))
        while len(left2_rows) < max_r2:
            left2_rows.append("")
        while len(right2_rows) < max_r2:
            right2_rows.append("")

        # Row 3: Per-DP Load Balance (D & P)
        d_role_hosts: dict[str, str] = {}
        if dram_hits is not None:
            by_tag_map = dram_hits["by_tag"]
            tag_hosts = sorted({t.rsplit(":dp", 1)[0] for t in by_tag_map if ":dp" in t})
            for dr in ds_roles:
                h_ip = (run_env.get("D") or run_env.get("D1") or "") if dr == "D" else (run_env.get(dr) or "")
                if h_ip and any(t.startswith(f"{h_ip}:dp") for t in by_tag_map):
                    d_role_hosts[dr] = h_ip
            rem_hosts = [h for h in tag_hosts if h not in d_role_hosts.values()]
            for dr in ds_roles:
                if dr not in d_role_hosts and rem_hosts:
                    d_role_hosts[dr] = rem_hosts.pop(0)

        for dr in ds_roles:
            lbl = ("D1" if len(ds_roles) > 1 else "D") if dr == "D" else dr
            dp_r = m[dr].get("dp_running") or []
            dp_k = m[dr].get("dp_kv_usage") or []
            dp_w = m[dr].get("dp_waiting") or []
            n_dp = max(len(dp_r), len(dp_k), d_dp)
            cell_w = min(26, max(20, (W - 4 - 5 - 3 * max(0, n_dp - 1)) // max(1, n_dp)))
            cells = []
            for idx in range(n_dp):
                rv = int(dp_r[idx]) if idx < len(dp_r) else 0
                kv = 100.0 * float(dp_k[idx]) if idx < len(dp_k) else 0.0
                wv = int(dp_w[idx]) if idx < len(dp_w) else 0
                w_tag = f" w{wv}" if wv > 0 else ""
                c = (
                    f"DP{idx} {bar(rv / max(1, d_max_seqs), 4, PURPLE)} "
                    f"{pct_color(100.0 * rv / max(1, d_max_seqs))}{rv:2d}/{d_max_seqs}{RST} "
                    f"kv {pct_color(kv, 75.0, 90.0)}{kv:4.1f}%{RST}{DIM}{w_tag}{RST}"
                )
                cells.append(pad_vis(c, cell_w))
            bottom_rows.append(f"{PURPLE_B}{lbl:<2}{RST} {BORDER}│{RST} " + f" {BORDER}│{RST} ".join(cells))
            if dram_hits is not None and dr in d_role_hosts:
                h_lbl = ("h1" if len(ds_roles) > 1 else "Dh") if dr == "D" else f"h{dr[1:]}"
                h_ip = d_role_hosts[dr]
                h_cells = []
                for idx in range(n_dp):
                    bt = dram_hits["by_tag"].get(f"{h_ip}:dp{idx}")
                    if bt is not None:
                        hp = bt["dram_hit_req_pct"]
                        dp_pct = bt["decode_hit_req_pct"]
                        ap = bt["avg_hit_pages"]
                        ad = bt["avg_decode_pages"]
                        hc = (
                            f"{DIM}DP{idx}{RST} {GREEN if hp >= 50.0 else YELLOW}{hp:3.0f}%{RST} "
                            f"{PURPLE}d{dp_pct:.0f}%{RST} {WHITE}{ap:.0f}p{RST}/{DIM}{ad:.0f}d{RST}"
                        )
                    else:
                        hc = f"{DIM}DP{idx}  -  d-  0p/0d{RST}"
                    h_cells.append(pad_vis(hc, cell_w))
                bottom_rows.append(f"{DIM}{h_lbl:<2}{RST} {BORDER}│{RST} " + f" {BORDER}│{RST} ".join(h_cells))

        p_dp_cells = []
        for p in ps:
            pr_l = m[p].get("dp_running") or []
            pk_l = m[p].get("dp_kv_usage") or []
            if pr_l or pk_l:
                n_pdp = max(len(pr_l), len(pk_l))
                for idx in range(n_pdp):
                    rv = int(pr_l[idx]) if idx < len(pr_l) else 0
                    kv = 100.0 * float(pk_l[idx]) if idx < len(pk_l) else 0.0
                    p_dp_cells.append(f"{CYAN}{p}.DP{idx}{RST} {WHITE}{rv:2d}/{p_max_seqs}{RST} hbm {pct_color(kv, 75.0, 90.0)}{kv:4.1f}%{RST}")
            else:
                rv = int(m[p].get("running", 0))
                kv = 100.0 * float(m[p].get("kv_usage", 0))
                p_dp_cells.append(f"{CYAN}{p}{RST} {WHITE}{rv:2d}/{p_dp * p_max_seqs}{RST} hbm {pct_color(kv, 75.0, 90.0)}{kv:4.1f}%{RST}")
        for i in range(0, len(p_dp_cells), 4):
            bottom_rows.append(f"{CYAN_B}P {RST} {BORDER}│{RST} " + f" {BORDER}│{RST} ".join(p_dp_cells[i:i + 4]))

        snap_data.update({
            "batch": {
                "p_running_cur": p_run_cur,
                "p_running_mean": round(p_run_mean, 2),
                "p_running_peak": p_run_peak,
                "p_max_slots": p_max_slots,
                "p_slot_util_pct": round(p_util, 2),
                "d_running_cur": d_run_cur,
                "d_running_mean": round(d_run_mean, 2),
                "d_running_peak": d_run_peak,
                "d_max_slots": d_max_slots,
                "d_slot_util_pct": round(d_util, 2),
            },
            "hbm_util_pct": {
                "p_cur": round(100.0 * p_kv_cur, 2),
                "p_mean": round(100.0 * p_kv_mean, 2),
                "p_peak": round(100.0 * p_kv_peak, 2),
                "d_cur": round(dh_c, 2) if dh_c is not None else None,
                "d_mean": round(dh_m, 2) if dh_m is not None else None,
                "d_peak": round(dh_p, 2) if dh_p is not None else None,
                "d_avail_hbm_gib": avail_hbm,
                "d_limiter": limiter,
            },
            "memory_pools": {
                "store_used_gib": round(tot_st, 2),
                "store_cap_gib": round(tot_st_cap, 2),
                "store_util_pct": round(tot_st_pct, 2),
                "d_dram_used_gib": round(d_dram_used, 2),
                "d_dram_cap_gib": round(host_tot, 2),
                "d_dram_util_mean_pct": round(100.0 * d_kv_mean, 2),
                "d_dram_util_peak_pct": round(100.0 * d_kv_peak, 2),
            },
        })
    else:
        left2_rows = [f"{DIM}Waiting for metrics.jsonl telemetry samples...{RST}"]
        right2_rows = [f"{DIM}Waiting for P/D batch, HBM & DRAM hit data...{RST}"]
        bottom_rows = [f"{DIM}Waiting for per-DP metrics...{RST}"]

    telem_s = f"{telem_age_s}s" if telem_age_s < 3600 else (f"{telem_age_s // 3600}h" if telem_age_s < 86400 else f"{min(999, telem_age_s // 86400)}d")
    left2_box = render_box("Memory Pools (Store & D HiSparse DRAM)", left2_rows, lw)
    right2_box = render_box("Batch, HBM Utilization & Tag DRAM Hit", right2_rows, rw, right_title=f"telem {telem_s}")
    bottom_box = render_box("Per-DP Load Balance (D Slots/KV%/TagHit & P Run/HBM%)", bottom_rows, W, right_title=f"D_slots={d_max_slots}  P_slots={p_max_slots}")

    out_lines = []
    out_lines.extend(header_box)
    if fatal_alert is not None:
        fa_rows = [
            f"{RED_B}D_WATERMARK={fatal_alert['watermark']} 不足，触发 {fatal_alert['role']} "
            f"({fatal_alert['host']}:dp{fatal_alert['dp']}) 抢占重算崩溃！请调大 cases.tsv 中 D_watermark 后重跑{RST}",
            f"{YELLOW}SPARSE={fatal_alert['sparse_gib']}G/DP  resumed={fatal_alert['resumed_req_ids']}{RST}",
        ]
        out_lines.extend(render_box("✖ FATAL ALERT (D_WATERMARK 不足触发抢占重算)", fa_rows, W, border_color=RED, title_color=RED_B))
    out_lines.extend(hstack(left1_box, right1_box, gap=gap))
    out_lines.extend(hstack(left2_box, right2_box, gap=gap))
    out_lines.extend(bottom_box)

    if recent_errors:
        err_rows = []
        for wt, rid, msg in recent_errors[-3:]:
            ts = time.strftime("%H:%M:%S", time.localtime(wt)) if wt else "??:??:??"
            err_rows.append(f"{RED}[{ts}]{RST} {WHITE}{rid}{RST}: {DIM}{msg.replace(chr(10), ' ')}{RST}")
        out_lines.extend(render_box(f"Recent Errors ({len(recent_errors)} total)", err_rows, W, border_color=RED, title_color=RED_B))

    save_s = f" · {GREEN}{saved_notice}{RST}" if saved_notice else ""
    out_lines.append(
        f" {DIM}Ctrl+C exit & save · refresh {args.interval:g}s · window 60s · read-only · {d}{RST}{save_s}"
    )

    frame = "\n".join(out_lines)
    return frame, snap_data, d, is_finished


def save_snapshot(prefix: str, frame_ansi: str, snap_data: dict) -> tuple[Path, Path, Path]:
    base = Path(prefix)
    base.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    files = (
        (Path(f"{base}.txt"), strip_ansi(frame_ansi) + "\n"),
        (Path(f"{base}.ansi"), frame_ansi + "\n"),
        (Path(f"{base}.json"), json.dumps(snap_data, indent=2, ensure_ascii=False) + "\n"),
    )
    for dst, content in files:
        tmp = dst.with_name(f".{dst.name}.tmp.{pid}")
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
    return files[0][0], files[1][0], files[2][0]


def main():
    args = parse_args()
    dlog_cache = {}
    saved_for: set[str] = set()
    last_state = (None, None, None)

    def resolve_prefix(run_dir: str) -> str:
        if args.save == "AUTO":
            return os.path.join(run_dir, "watch-final")
        if args.save:
            return args.save
        return os.path.join(run_dir, "watch-live")

    try:
        while True:
            saved_notice = ""
            frame, snap, rdir, is_fin = collect_and_render(args, dlog_cache)
            last_state = (frame, snap, rdir)

            if rdir and ((args.save is not None and (args.once or rdir not in saved_for)) or (is_fin and not args.no_save and rdir not in saved_for)):
                pref = resolve_prefix(rdir)
                p_txt, _, _ = save_snapshot(pref, frame, snap)
                saved_for.add(rdir)
                saved_notice = f"SAVED {p_txt.name}"
                frame, snap, rdir, is_fin = collect_and_render(args, dlog_cache, saved_notice=saved_notice)
                last_state = (frame, snap, rdir)

            rendered = strip_ansi(frame) if args.plain else frame
            if args.once:
                print(rendered)
                return
            sys.stdout.write("\033[H\033[2J" + rendered + "\n")
            sys.stdout.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        frame, snap, rdir = last_state
        if rdir and not args.no_save and frame is not None and snap is not None:
            pref = resolve_prefix(rdir)
            p_txt, p_ansi, p_json = save_snapshot(pref, frame, snap)
            sys.stderr.write(f"\nSaved final dashboard: {p_txt}  ({p_ansi.name}, {p_json.name})\n")
        sys.exit(0)


if __name__ == "__main__":
    main()
PY
