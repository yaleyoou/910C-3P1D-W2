#!/usr/bin/env python3
"""Deep post-run analyzer for 910C PD-disaggregated AgentX / W2 benchmarks.

Generates an exhaustive Markdown report, structured JSON, and per-interval CSV
covering:
  1. Dual-scope overview (strict duration window vs total including drain)
  2. Latency breakdowns (TTFT / TPOT / ITL / E2E percentiles, by input-length
     bucket, by branch main vs subagent, by Thinking match_kind, and TTFT
     queueing vs prefill attribution)
  3. Detailed P & D queueing and Running Batch distributions (mean/P50/P90/P95/P99/max,
     congestion time share, D total vs capacity vs non-capacity waiting, D1/D2 &
     8-DP balance metrics)
  4. P-D Main-KV duplication / overlap analysis (exact block-level `overlap.json`
     when available; otherwise dual cross-checked time-integral & workload-position
     overlap model from `events.jsonl` + `metrics.jsonl` with eviction bounds)
  5. Mooncake Store occupancy, P->D overflow onset, eviction counts & sawtooth drops,
     net write rate, and pure Mooncake DRAM prefix hit rate (incl. P_PREFIX_CACHE=0)
  6. D-side Host DRAM Main KV & NPU HBM Indexer K (bf16/int8) dual-tier efficiency
     across D1 and D2 (`d-kv-summary.log` & `d2-kv-summary.log`)
  7. Preserved-Thinking closed-loop replay diagnostics (`match_kinds`, reuse ratio,
     root depth & completion stats)
  8. Time-series evolution by fixed intervals (default 15-min buckets) +
     intermediate snapshots (`snapshot_3600s/5400s/7200s.json`)
  9. Failed request audit

Zero third-party dependencies (Python 3 stdlib only).

Usage:
  python3 tools/analyze_run_deep.py runs/B4P2D/agentx_r1_d7200_c128/perf/p1
  python3 tools/analyze_run_deep.py runs/B4P2D/agentx_r1_d7200_c128 --out-dir ./analysis
  python3 tools/analyze_run_deep.py --bucket-min 10 --scope window
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import glob
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_indexer_kv as idx_mod


# GLM-5.2 exact KV constants (78 MLA layers, kv_lora_rank=512, qk_rope_head_dim=64, bf16=2B)
MAIN_BYTES_PER_TOK = 78 * (512 + 64) * 2          # 89,856 B/tok
IDX_BYTES_PER_TOK_BF16 = 21 * 128 * 2             # 5,376 B/tok
BLOCK_SIZE = 128
MAIN_BYTES_PER_BLOCK = MAIN_BYTES_PER_TOK * BLOCK_SIZE  # 11,501,568 B (~10.97 MiB)
GIB = float(1 << 30)


def read_json(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def read_jsonl(p: Path) -> list[dict]:
    out = []
    with p.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def resolve_perf_dir(arg: Path | None) -> Path:
    if arg is not None:
        if (arg / "params.json").is_file():
            return arg
        for cand in (arg / "perf/p1", arg / "p1"):
            if (cand / "params.json").is_file():
                return cand
        raise SystemExit(f"Cannot locate params.json under {arg}")
    repo = Path(__file__).resolve().parent.parent
    cands = sorted(glob.glob(str(repo / "runs/*/*/*/p1")), key=os.path.getmtime)
    if not cands:
        raise SystemExit("No runs/*/*/*/p1 found; please pass a run directory explicitly.")
    return Path(cands[-1])


def pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int((len(s) - 1) * q))]


def dist_stats(vals: list[float]) -> dict:
    if not vals:
        return {
            "count": 0, "mean": None, "p50": None, "p75": None,
            "p90": None, "p95": None, "p99": None, "min": None, "max": None,
        }
    s = sorted(vals)
    n = len(s)
    return {
        "count": n,
        "mean": statistics.fmean(s),
        "p50": s[min(n - 1, int((n - 1) * 0.50))],
        "p75": s[min(n - 1, int((n - 1) * 0.75))],
        "p90": s[min(n - 1, int((n - 1) * 0.90))],
        "p95": s[min(n - 1, int((n - 1) * 0.95))],
        "p99": s[min(n - 1, int((n - 1) * 0.99))],
        "min": s[0],
        "max": s[-1],
    }


def weighted_time_stats(samples: list[dict], lo: float, hi: float, fn, gt_thresh: float = 0.0) -> dict:
    """Compute exact time-weighted mean, percentiles, peak, and fraction of time > gt_thresh."""
    pairs: list[tuple[float, float]] = []  # (value, dt)
    area = 0.0
    covered = 0.0
    gt_dur = 0.0
    for x, y in zip(samples, samples[1:]):
        dt = min(hi, y["time"]) - max(lo, x["time"])
        if dt <= 0:
            continue
        v = fn(x)
        if v is None:
            continue
        vf = float(v)
        area += dt * vf
        covered += dt
        if vf > gt_thresh:
            gt_dur += dt
        pairs.append((vf, dt))
    if not pairs or covered <= 0:
        return {
            "mean": None, "p50": None, "p90": None, "p95": None, "p99": None,
            "min": None, "max": None, "gt_pct": None, "covered_s": 0.0,
        }
    pairs.sort(key=lambda t: t[0])

    def w_pct(q: float) -> float:
        target = q * covered
        acc = 0.0
        for val, dt in pairs:
            acc += dt
            if acc >= target:
                return val
        return pairs[-1][0]

    return {
        "mean": area / covered,
        "p50": w_pct(0.50),
        "p90": w_pct(0.90),
        "p95": w_pct(0.95),
        "p99": w_pct(0.99),
        "min": pairs[0][0],
        "max": pairs[-1][0],
        "gt_pct": 100.0 * gt_dur / covered,
        "covered_s": covered,
    }


def sample_at_or_before(samples: list[dict], ts: float) -> dict:
    chosen = samples[0]
    for s in samples:
        if s["time"] <= ts:
            chosen = s
        else:
            break
    return chosen


def sample_at_or_after(samples: list[dict], ts: float) -> dict:
    for s in samples:
        if s["time"] >= ts:
            return s
    return samples[-1]


def fmt(v, spec: str = ".2f", suffix: str = "") -> str:
    if v is None:
        return "-"
    return f"{v:{spec}}{suffix}"


def fmt_num(v: float | None) -> str:
    if v is None:
        return "-"
    if abs(v) >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if abs(v) >= 10_000:
        return f"{v / 1_000:.1f}k"
    if abs(v) >= 1_000:
        return f"{v / 1_000:.2f}k"
    return f"{v:.1f}"


def fmt_dur(sec: float) -> str:
    sec = int(max(0, round(sec)))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h:d}h{m:02d}m{s:02d}s" if h else f"{m:d}m{s:02d}s"


def compute_inflight_stats(events: list[dict], lo: float, hi: float) -> dict:
    changes: list[tuple[float, int]] = []
    for ev in events:
        t = ev.get("wall_time")
        e = ev.get("event")
        if t is None:
            continue
        if e == "send":
            changes.append((float(t), +1))
        elif e in ("done", "error", "cancelled"):
            changes.append((float(t), -1))
    if not changes:
        return {"mean": None, "p50": None, "p95": None, "max": None}
    changes.sort(key=lambda x: x[0])
    cur = 0
    segs: list[tuple[float, float]] = []
    area = covered = 0.0
    peak = 0
    prev_t = changes[0][0]
    for t, delta in changes:
        seg_lo = max(lo, prev_t)
        seg_hi = min(hi, t)
        if seg_hi > seg_lo:
            dt = seg_hi - seg_lo
            area += dt * cur
            covered += dt
            segs.append((float(cur), dt))
            if cur > peak:
                peak = cur
        cur = max(0, cur + delta)
        if lo <= t <= hi and cur > peak:
            peak = cur
        prev_t = t
    if hi > prev_t and cur > 0:
        seg_lo = max(lo, prev_t)
        dt = hi - seg_lo
        area += dt * cur
        covered += dt
        segs.append((float(cur), dt))
    if not segs or covered <= 0:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0, "max": float(peak)}
    segs.sort(key=lambda x: x[0])

    def w_pct(q: float) -> float:
        target = q * covered
        acc = 0.0
        for val, dt in segs:
            acc += dt
            if acc >= target:
                return val
        return segs[-1][0]

    return {
        "mean": area / covered,
        "p50": w_pct(0.50),
        "p95": w_pct(0.95),
        "max": float(peak),
    }


def compute_pd_overlap_from_perf(
    done_recs: list[dict],
    samples: list[dict],
    lo: float,
    hi: float,
    ds_roles: list[str],
    dram_alloc_per_d_gib: dict[str, float],
) -> dict:
    """Estimate P/Store <-> D Main-KV overlap over [lo, hi] from perf events + metrics.

    During a request's decode interval [decode_start, end_unix]:
      - Prompt full 128-token blocks ((prompt_tokens // 128) * 128) were written to /
        verified in Mooncake Store on P right before KV transfer to D, so they reside
        simultaneously in Mooncake Store AND D's active HiSparse DRAM Main KV pool.
      - Newly decoded tokens (0 -> completion_tokens, linearly interpolated) plus any
        sub-block prompt tail (prompt_tokens % 128) reside ONLY on D (kv_consumer).

    We compute:
      1. Exact time-integral over [lo, hi] of active decoding requests' Main KV:
         - total active decode Main KV (GiB)
         - duplicated prompt-block Main KV (GiB)
         - D-only newly-decoded Main KV (GiB)
      2. Cross-check against physical D Main KV occupancy from `metrics.jsonl`
         (which also includes un-evicted prefix cache blocks retained in D's LRU).
      3. Workload-position duplication ratio matching W2 `result.py` semantics:
         sum((prompt // 128) * 128) / sum(prompt + completion).
      4. Conservative eviction lower bound using Master eviction counters.
    """
    # Build per-request decode intervals (include any request whose decode overlaps [lo, hi])
    decode_reqs: list[tuple[float, float, int, int, int, int]] = []
    # (decode_start, end_unix, prompt_tokens, dup_prompt_tokens, tail_tokens, comp_tokens)
    for r in done_recs:
        s_t = r.get("start_unix")
        e_t = r.get("end_unix")
        if s_t is None or e_t is None:
            continue
        s_t = float(s_t)
        e_t = float(e_t)
        ttft = r.get("ttft_s")
        d_start = (s_t + float(ttft)) if ttft is not None else s_t
        if d_start > e_t:
            d_start = s_t
        if e_t <= lo or d_start >= hi:
            continue
        u = r.get("usage") or {}
        pt = int(u.get("prompt_tokens") or 0)
        ct = int(u.get("completion_tokens") or 0)
        dup_pt = (pt // BLOCK_SIZE) * BLOCK_SIZE
        tail_pt = pt - dup_pt
        decode_reqs.append((d_start, e_t, pt, dup_pt, tail_pt, ct))

    # Sample along metrics.jsonl timestamps (every ~2s) inside [lo, hi] for exact alignment
    # with physical D DRAM occupancy and Mooncake Store occupancy.
    grid = [s for s in samples if lo <= s["time"] <= hi]
    if len(grid) < 2:
        grid = [sample_at_or_before(samples, lo), sample_at_or_after(samples, hi)]

    # Sort decode_reqs by start time for fast sweep
    decode_reqs.sort(key=lambda x: x[0])

    # Time-weighted integrals on [lo, hi]
    tot_dt = 0.0
    area_req_active_gib = 0.0
    area_req_dup_gib = 0.0
    area_req_donly_gib = 0.0
    area_phys_d_gib = 0.0
    area_phys_dup_est_gib = 0.0
    area_phys_dup_lower_gib = 0.0
    area_store_gib = 0.0

    peak_req_active_gib = 0.0
    peak_req_dup_gib = 0.0
    peak_phys_d_gib = 0.0
    peak_phys_dup_gib = 0.0
    req_active_series: list[tuple[float, float]] = []
    req_dup_series: list[tuple[float, float]] = []

    # Pre-index active requests via two pointers
    active: list[tuple[float, float, int, int, int, int]] = []
    ptr = 0
    n_req = len(decode_reqs)

    for s_cur, s_nxt in zip(grid, grid[1:]):
        t_mid = 0.5 * (s_cur["time"] + s_nxt["time"])
        dt = min(hi, s_nxt["time"]) - max(lo, s_cur["time"])
        if dt <= 0:
            continue
        while ptr < n_req and decode_reqs[ptr][0] <= t_mid:
            active.append(decode_reqs[ptr])
            ptr += 1
        active = [x for x in active if x[1] > t_mid]

        dup_toks = 0.0
        donly_toks = 0.0
        for d_start, e_t, _pt, dup_pt, tail_pt, ct in active:
            dup_toks += dup_pt
            frac = (t_mid - d_start) / max(1e-6, e_t - d_start)
            frac = min(1.0, max(0.0, frac))
            donly_toks += tail_pt + frac * ct

        req_dup_gib = dup_toks * MAIN_BYTES_PER_TOK / GIB
        req_donly_gib = donly_toks * MAIN_BYTES_PER_TOK / GIB
        req_act_gib = req_dup_gib + req_donly_gib

        phys_d_gib = sum(
            float(s_cur[dr].get("kv_usage", 0.0)) * dram_alloc_per_d_gib.get(dr, 0.0)
            for dr in ds_roles if dr in s_cur
        )
        store_gib = float(s_cur.get("master", {}).get("allocated", 0.0))

        # Eviction survival conservative lower bound (random-eviction worst case)
        ev_map = s_cur.get("master", {}).get("eviction") or {}
        ev_bytes = float(ev_map.get("master_evicted_size_bytes", 0.0))
        if ev_bytes <= 0 and ev_map.get("master_evicted_key_count", 0.0) > 0:
            ev_bytes = float(ev_map["master_evicted_key_count"]) * MAIN_BYTES_PER_BLOCK
        ev_gib = ev_bytes / GIB
        surv_lower = (store_gib / (store_gib + ev_gib)) if (store_gib + ev_gib) > 0 else 1.0

        # Physical D DRAM Main KV includes both active decoding requests AND retained
        # prefix-cached blocks in D's LRU. Its non-duplicated portion is strictly
        # `req_donly_gib` (newly decoded tokens on D not written back to Store);
        # the rest (capped at store_gib) consists of prompt blocks also stored in Mooncake.
        phys_dup_est = min(store_gib, max(0.0, phys_d_gib - req_donly_gib)) if store_gib > 0 else 0.0
        phys_dup_low = phys_dup_est * surv_lower

        tot_dt += dt
        area_req_active_gib += dt * req_act_gib
        area_req_dup_gib += dt * req_dup_gib
        area_req_donly_gib += dt * req_donly_gib
        area_phys_d_gib += dt * phys_d_gib
        area_phys_dup_est_gib += dt * phys_dup_est
        area_phys_dup_lower_gib += dt * phys_dup_low
        area_store_gib += dt * store_gib

        peak_req_active_gib = max(peak_req_active_gib, req_act_gib)
        peak_req_dup_gib = max(peak_req_dup_gib, req_dup_gib)
        peak_phys_d_gib = max(peak_phys_d_gib, phys_d_gib)
        peak_phys_dup_gib = max(peak_phys_dup_gib, phys_dup_est)
        req_active_series.append((req_act_gib, dt))
        req_dup_series.append((req_dup_gib, dt))

    def series_p95(pairs: list[tuple[float, float]]) -> float | None:
        if not pairs or tot_dt <= 0:
            return None
        s = sorted(pairs, key=lambda x: x[0])
        acc = 0.0
        target = 0.95 * tot_dt
        for v, dt in s:
            acc += dt
            if acc >= target:
                return v
        return s[-1][0]

    # Workload-level token position duplication (matching W2 result.py semantics)
    in_scope_recs = [r for r in done_recs if r.get("end_unix") is not None and lo <= float(r["end_unix"]) <= hi]
    tot_pos = 0
    dup_pos = 0
    donly_pos = 0
    for r in in_scope_recs:
        u = r.get("usage") or {}
        pt = int(u.get("prompt_tokens") or 0)
        ct = int(u.get("completion_tokens") or 0)
        d_blk = (pt // BLOCK_SIZE) * BLOCK_SIZE
        tot_pos += pt + ct
        dup_pos += d_blk
        donly_pos += (pt - d_blk) + ct

    mean_req_act = area_req_active_gib / tot_dt if tot_dt > 0 else 0.0
    mean_req_dup = area_req_dup_gib / tot_dt if tot_dt > 0 else 0.0
    mean_req_donly = area_req_donly_gib / tot_dt if tot_dt > 0 else 0.0
    mean_phys_d = area_phys_d_gib / tot_dt if tot_dt > 0 else 0.0
    mean_phys_dup = area_phys_dup_est_gib / tot_dt if tot_dt > 0 else 0.0
    mean_phys_dup_low = area_phys_dup_lower_gib / tot_dt if tot_dt > 0 else 0.0
    mean_store = area_store_gib / tot_dt if tot_dt > 0 else 0.0

    return {
        "method": "perf_time_integral_model (no dhook block hashes in perf phase)",
        "covered_s": tot_dt,
        # Active decoding requests (logical sum across concurrent decoding requests)
        "req_active_main_kv_mean_gib": mean_req_act,
        "req_active_main_kv_p95_gib": series_p95(req_active_series),
        "req_active_main_kv_peak_gib": peak_req_active_gib,
        "req_dup_main_kv_mean_gib": mean_req_dup,
        "req_dup_main_kv_p95_gib": series_p95(req_dup_series),
        "req_dup_main_kv_peak_gib": peak_req_dup_gib,
        "req_donly_decode_kv_mean_gib": mean_req_donly,
        "req_dup_ratio_pct": (100.0 * mean_req_dup / mean_req_act) if mean_req_act > 0 else 0.0,
        # Physical D DRAM Main KV (deduplicated physical slots + retained D LRU prefix blocks)
        "phys_d_main_kv_mean_gib": mean_phys_d,
        "phys_d_main_kv_peak_gib": peak_phys_d_gib,
        "phys_pd_dup_mean_gib": mean_phys_dup,
        "phys_pd_dup_lower_bound_gib": mean_phys_dup_low,
        "phys_pd_dup_peak_gib": peak_phys_dup_gib,
        "phys_pd_dup_ratio_pct": (100.0 * mean_phys_dup / mean_phys_d) if mean_phys_d > 0 else 0.0,
        "phys_pd_dup_ratio_lower_pct": (100.0 * mean_phys_dup_low / mean_phys_d) if mean_phys_d > 0 else 0.0,
        "store_active_overlap_pct": (100.0 * mean_phys_dup / mean_store) if mean_store > 0 else 0.0,
        "d_lru_or_dedup_gap_gib": mean_phys_d - mean_req_act,
        # Workload position metrics (aligned with W2 result.py)
        "workload_total_kv_positions": tot_pos,
        "workload_dup_kv_positions": dup_pos,
        "workload_donly_kv_positions": donly_pos,
        "workload_dup_pct": (100.0 * dup_pos / tot_pos) if tot_pos > 0 else 0.0,
    }


def detect_store_events(samples: list[dict], lo: float, hi: float, ds_roles: list[str], t0: float) -> dict:
    """Detect D-store overflow start times, eviction deltas, and allocated sawtooth drops."""
    in_s = [s for s in samples if lo <= s["time"] <= hi]
    if len(in_s) < 2:
        in_s = samples
    first_s, last_s = in_s[0], in_s[-1]

    d_overflow_start = {}
    for dr in ds_roles:
        key = dr + "_segment_allocated_bytes"
        ts_first = None
        for s in in_s:
            if float(s.get("master", {}).get(key, 0.0)) > 0.01:
                ts_first = s["time"] - t0
                break
        d_overflow_start[dr] = ts_first

    # Sawtooth drops (> 10 GiB single-step drop in master.allocated)
    sawtooth = []
    prev_alloc = float(in_s[0].get("master", {}).get("allocated", 0.0))
    for s in in_s[1:]:
        cur = float(s.get("master", {}).get("allocated", 0.0))
        if prev_alloc - cur > 10.0:
            sawtooth.append({
                "rel_s": s["time"] - t0,
                "wall_time": s["time"],
                "from_gib": prev_alloc,
                "to_gib": cur,
                "drop_gib": prev_alloc - cur,
            })
        prev_alloc = cur

    ev_lo = first_s.get("master", {}).get("eviction") or {}
    ev_hi = last_s.get("master", {}).get("eviction") or {}
    ev_delta = {}
    for k in sorted(set(ev_lo) | set(ev_hi)):
        ev_delta[k] = max(0.0, float(ev_hi.get(k, 0.0)) - float(ev_lo.get(k, 0.0)))

    # First eviction timestamp
    first_ev_rel_s = None
    for s in in_s:
        em = s.get("master", {}).get("eviction") or {}
        if any(float(v) > 0 for v in em.values()):
            first_ev_rel_s = s["time"] - t0
            break

    ev_keys = ev_delta.get("master_evicted_key_count", 0.0)
    ev_bytes = ev_delta.get("master_evicted_size_bytes", 0.0)
    ev_gib_exact = (ev_bytes / GIB) if ev_bytes > 0 else None
    ev_gib_est = (ev_keys * MAIN_BYTES_PER_BLOCK / GIB) if ev_keys > 0 else 0.0

    return {
        "d_overflow_start_rel_s": d_overflow_start,
        "first_eviction_rel_s": first_ev_rel_s,
        "eviction_delta": ev_delta,
        "evicted_keys": ev_keys,
        "evicted_gib_exact": ev_gib_exact,
        "evicted_gib_est_main_kv": ev_gib_est,
        "sawtooth_drops": sawtooth,
    }


def analyze_run(run_arg: Path | None, scope: str = "window", bucket_min: float = 15.0) -> dict:
    pdir = resolve_perf_dir(run_arg)
    g = read_json(pdir / "params.json")
    before = read_json(pdir / "before.json")
    after = read_json(pdir / "after.json")
    samples = [before] + read_jsonl(pdir / "metrics.jsonl") + [after]

    if (pdir / "agentx-client/summary.json").is_file():
        kind = "agentx"
        cdir = pdir / "agentx-client"
    elif (pdir / "finite-client/summary.json").is_file():
        kind = "w2"
        cdir = pdir / "finite-client"
    else:
        raise SystemExit(f"No client summary.json under {pdir}")

    csum = read_json(cdir / "summary.json")
    events = read_jsonl(cdir / "events.jsonl") if (cdir / "events.jsonl").is_file() else []
    all_done = [e for e in events if e.get("event") == "done"]
    all_errors = [e for e in events if e.get("event") == "error"]
    all_sends = [e for e in events if e.get("event") == "send"]

    t0 = float(csum["first_send_unix"])
    deadline = float(csum.get("deadline_unix") or csum["last_done_unix"])
    last_done = float(csum["last_done_unix"])

    if kind == "agentx" and scope == "window":
        lo, hi = t0, min(deadline, last_done)
        done_recs = [r for r in all_done if float(r.get("end_unix", 0)) <= deadline]
        bucket = csum["in_window"]
        s_lo = sample_at_or_before(samples, lo)
        s_hi = sample_at_or_after(samples, hi)
    else:
        lo, hi = t0, last_done
        done_recs = all_done
        bucket = csum["total_including_drain"] if kind == "agentx" else csum
        s_lo = samples[0]
        s_hi = samples[-1]

    window_s = max(1e-6, hi - lo)
    ps = [p for p in ("P1", "P2", "P3", "P4", "P5", "P6", "P7") if p in before]
    ds_roles = [d for d in ("D", "D2", "D3", "D4", "D5", "D6", "D7") if d in before] or (["D"] if "D" in before else [])
    p_count = g.get("p_count", len(ps))
    d_count = g.get("d_count", len(ds_roles) or 1)
    p_dp = int(g.get("p_dp", 1))
    d_dp = int(g.get("d_dp", 1))
    p_max_seqs_per_dp = int(g["p_max_num_seqs"]) if "p_max_num_seqs" in g else None
    p_total_slots = (p_count * p_dp * p_max_seqs_per_dp) if p_max_seqs_per_dp is not None else None
    d_max_seqs_per_dp = int(g.get("d_max_num_seqs") or 0)
    if d_max_seqs_per_dp <= 0:
        run_env_p = pdir / "cluster.env"
        if run_env_p.is_file():
            for line in run_env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip().startswith("D_MAX_NUM_SEQS="):
                    try:
                        d_max_seqs_per_dp = int(line.split("=", 1)[1].strip().strip('"').strip("'"))
                    except ValueError:
                        pass
        if d_max_seqs_per_dp <= 0:
            d_max_seqs_per_dp = 16
    d_total_slots = d_count * d_dp * d_max_seqs_per_dp

    # Parse D1 and D2 kv-summary logs
    repo = Path(__file__).resolve().parent.parent
    env = idx_mod.load_cluster_env(repo)
    cfg_path = None
    if env.get("MODEL_DIR") and (Path(env["MODEL_DIR"]) / "config.json").is_file():
        cfg_path = Path(env["MODEL_DIR"]) / "config.json"
    model_cfg = idx_mod.parse_model_config(cfg_path)

    d_logs: dict[str, dict] = {}
    dram_alloc_per_d_gib: dict[str, float] = {}
    idx_alloc_per_dp_gib: dict[str, float] = {}
    avail_hbm_per_d: dict[str, float | None] = {}
    for dr in ds_roles:
        cands = (
            [pdir / "d-kv-summary.log", pdir / "d-kv-plan.log", pdir.parent / "d/logs/d.log"]
            if dr == "D"
            else [pdir / f"{dr.lower()}-kv-summary.log", pdir.parent / f"{dr.lower()}/logs/d.log"]
        )
        txt = src = None
        for c in cands:
            if c.is_file() and c.stat().st_size > 0:
                txt = c.read_text(encoding="utf-8", errors="ignore")
                src = str(c)
                break
        if txt:
            an = idx_mod.analyze_text(txt, model_cfg)
            pl = an["plan"]
            keep_dev = an["keep_device_kv_cache"]
            if pl:
                per_dp_dram = float(pl["host_gib"])
                per_dp_dev = float(pl["device_gib"])
                per_dp_idx = float(an["indexer_alloc_gib_per_dp"])
                limiter = pl["limiter"]
                hbm_util_alloc = 100.0 * pl["final"] / pl["npu_limit"] if pl["npu_limit"] else None
            else:
                per_dp_dram = g["sparse"] * 0.9974
                per_dp_idx = per_dp_dram / (MAIN_BYTES_PER_TOK / IDX_BYTES_PER_TOK_BF16)
                per_dp_dev = (per_dp_dram + per_dp_idx) if keep_dev else per_dp_idx
                limiter = "unknown"
                hbm_util_alloc = None
            d_logs[dr] = {
                "source": src,
                "indexer_kv_dtype": an["indexer_kv_dtype"] or g.get("indexer_kv_dtype"),
                "keep_device_kv_cache": keep_dev,
                "watermark": an["watermark"],
                "avail_hbm_gib": an["avail_hbm_gib"],
                "dram_alloc_per_dp_gib": per_dp_dram,
                "dram_alloc_node_gib": per_dp_dram * d_dp,
                "device_alloc_per_dp_gib": per_dp_dev,
                "idx_alloc_per_dp_gib": per_dp_idx,
                "limiter": limiter,
                "hbm_util_alloc_pct": hbm_util_alloc,
                "dram_needed_fill_hbm_per_dp_gib": an["full_main_cfg_gib_per_dp"],
            }
            dram_alloc_per_d_gib[dr] = per_dp_dram * d_dp
            idx_alloc_per_dp_gib[dr] = per_dp_idx
            avail_hbm_per_d[dr] = an["avail_hbm_gib"]
        else:
            per_dp_dram = g["sparse"] * 0.9974
            per_dp_idx = per_dp_dram / (MAIN_BYTES_PER_TOK / IDX_BYTES_PER_TOK_BF16)
            d_logs[dr] = {
                "source": "analytical_from_params",
                "indexer_kv_dtype": g.get("indexer_kv_dtype"),
                "keep_device_kv_cache": None,
                "watermark": None,
                "avail_hbm_gib": None,
                "dram_alloc_per_dp_gib": per_dp_dram,
                "dram_alloc_node_gib": per_dp_dram * d_dp,
                "device_alloc_per_dp_gib": per_dp_idx,
                "idx_alloc_per_dp_gib": per_dp_idx,
                "limiter": "unknown (no d.log)",
                "hbm_util_alloc_pct": None,
                "dram_needed_fill_hbm_per_dp_gib": None,
            }
            dram_alloc_per_d_gib[dr] = per_dp_dram * d_dp
            idx_alloc_per_dp_gib[dr] = per_dp_idx
            avail_hbm_per_d[dr] = None

    # 1. Core throughput & latency distributions
    in_lens = [int((r.get("usage") or {}).get("prompt_tokens") or 0) for r in done_recs]
    out_lens = [int((r.get("usage") or {}).get("completion_tokens") or 0) for r in done_recs]
    ttfts = [float(r["ttft_s"]) for r in done_recs if r.get("ttft_s") is not None]
    tpots = [float(r["tpot_ms"]) for r in done_recs if r.get("tpot_ms") is not None]
    e2es = [float(r["latency_s"]) for r in done_recs if r.get("latency_s") is not None]
    decode_durs = [
        float(r["latency_s"]) - float(r["ttft_s"])
        for r in done_recs
        if r.get("latency_s") is not None and r.get("ttft_s") is not None
    ]
    ttft_shares = [
        100.0 * float(r["ttft_s"]) / max(1e-6, float(r["latency_s"]))
        for r in done_recs
        if r.get("latency_s") is not None and r.get("ttft_s") is not None
    ]

    in_tokens = sum(in_lens) if done_recs else int(bucket.get("input_tokens", 0))
    out_tokens = sum(out_lens) if done_recs else int(bucket.get("output_tokens", 0))
    inflight_st = compute_inflight_stats(events, lo, hi)

    # 2. Latency breakdown by input-length buckets, branch, and match_kind
    len_buckets_def = [
        ("<32k", 0, 32768),
        ("32k-64k", 32768, 65536),
        ("64k-128k", 65536, 131072),
        ("128k-192k", 131072, 196608),
        (">=192k", 196608, 10**9),
    ]
    by_in_bucket = {}
    for label, b_lo, b_hi in len_buckets_def:
        sub = [r for r in done_recs if b_lo <= int((r.get("usage") or {}).get("prompt_tokens") or 0) < b_hi]
        by_in_bucket[label] = {
            "count": len(sub),
            "share_pct": (100.0 * len(sub) / len(done_recs)) if done_recs else 0.0,
            "in_mean": statistics.fmean(int(r["usage"]["prompt_tokens"]) for r in sub) if sub else None,
            "out_mean": statistics.fmean(int(r["usage"]["completion_tokens"]) for r in sub) if sub else None,
            "ttft": dist_stats([float(r["ttft_s"]) for r in sub if r.get("ttft_s") is not None]),
            "tpot": dist_stats([float(r["tpot_ms"]) for r in sub if r.get("tpot_ms") is not None]),
            "e2e": dist_stats([float(r["latency_s"]) for r in sub if r.get("latency_s") is not None]),
        }

    by_branch = {}
    for bkey, pred in (("main", lambda r: r.get("branch") == "main"), ("subagent", lambda r: r.get("branch") != "main")):
        sub = [r for r in done_recs if pred(r)]
        by_branch[bkey] = {
            "count": len(sub),
            "share_pct": (100.0 * len(sub) / len(done_recs)) if done_recs else 0.0,
            "in_mean": statistics.fmean(int(r["usage"]["prompt_tokens"]) for r in sub) if sub else None,
            "out_mean": statistics.fmean(int(r["usage"]["completion_tokens"]) for r in sub) if sub else None,
            "ttft": dist_stats([float(r["ttft_s"]) for r in sub if r.get("ttft_s") is not None]),
            "tpot": dist_stats([float(r["tpot_ms"]) for r in sub if r.get("tpot_ms") is not None]),
            "e2e": dist_stats([float(r["latency_s"]) for r in sub if r.get("latency_s") is not None]),
        }

    match_groups: dict[str, list[dict]] = {}
    for r in done_recs:
        mk = r.get("reuse_match_kind") or "synthetic"
        match_groups.setdefault(mk, []).append(r)
    by_match_kind = {}
    for mk, sub in sorted(match_groups.items(), key=lambda kv: -len(kv[1])):
        by_match_kind[mk] = {
            "count": len(sub),
            "share_pct": (100.0 * len(sub) / len(done_recs)) if done_recs else 0.0,
            "in_mean": statistics.fmean(int(r["usage"]["prompt_tokens"]) for r in sub) if sub else None,
            "out_mean": statistics.fmean(int(r["usage"]["completion_tokens"]) for r in sub) if sub else None,
            "reused_toks": sum(int(r.get("reused_decoded_tokens") or 0) for r in sub),
            "ttft_mean": statistics.fmean(float(r["ttft_s"]) for r in sub if r.get("ttft_s") is not None) if any(r.get("ttft_s") is not None for r in sub) else None,
            "ttft_p95": pct([float(r["ttft_s"]) for r in sub if r.get("ttft_s") is not None], 0.95),
            "tpot_mean": statistics.fmean(float(r["tpot_ms"]) for r in sub if r.get("tpot_ms") is not None) if any(r.get("tpot_ms") is not None for r in sub) else None,
        }

    # 3. P & D queueing, running batch, per-node & per-DP balance
    p_run_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x[p].get("running", 0.0)) for p in ps))
    p_wait_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x[p].get("waiting", 0.0)) for p in ps))
    d_run_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x[dr].get("running", 0.0)) for dr in ds_roles if dr in x))
    d_wait_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x[dr].get("waiting", 0.0)) for dr in ds_roles if dr in x))
    d_cap_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x[dr].get("capacity", 0.0)) for dr in ds_roles if dr in x))
    d_noncap_tot = weighted_time_stats(
        samples, lo, hi,
        lambda x: sum(max(0.0, float(x[dr].get("waiting", 0.0)) - float(x[dr].get("capacity", 0.0))) for dr in ds_roles if dr in x),
    )
    d_kv_tot = weighted_time_stats(
        samples, lo, hi,
        lambda x: 100.0 * sum(float(x[dr].get("kv_usage", 0.0)) for dr in ds_roles if dr in x) / max(1, len(ds_roles)),
    )

    # Prefix hit & per-P stats
    per_p = {}
    q_tot = loc_tot = ext_tot = 0.0
    used_local_q = used_ext_q = False
    for p in ps:
        ql = max(0.0, float(s_hi[p]["query"]) - float(s_lo[p]["query"]))
        qe = max(0.0, float(s_hi[p].get("ext_query", 0.0)) - float(s_lo[p].get("ext_query", 0.0)))
        q = ql if ql > 0 else qe
        if ql > 0:
            used_local_q = True
        elif qe > 0:
            used_ext_q = True
        lh = max(0.0, float(s_hi[p]["local_hit"]) - float(s_lo[p]["local_hit"]))
        eh = max(0.0, float(s_hi[p]["ext_hit"]) - float(s_lo[p]["ext_hit"]))
        q_tot += q
        loc_tot += lh
        ext_tot += eh
        per_p[p] = {
            "query_tokens": q,
            "local_hit_tokens": lh,
            "ext_hit_tokens": eh,
            "total_hit_pct": min(100.0, 100.0 * (lh + eh) / q) if q > 0 else None,
            "local_hit_pct": min(100.0, 100.0 * lh / q) if q > 0 else None,
            "ext_hit_pct": min(100.0, 100.0 * eh / q) if q > 0 else None,
            "running": weighted_time_stats(samples, lo, hi, lambda x, p=p: x[p].get("running")),
            "waiting": weighted_time_stats(samples, lo, hi, lambda x, p=p: x[p].get("waiting")),
            "kv_pct": weighted_time_stats(samples, lo, hi, lambda x, p=p: 100.0 * float(x[p]["kv_usage"]) if "kv_usage" in x[p] else None),
            "store_gib": weighted_time_stats(samples, lo, hi, lambda x, p=p: x["master"].get(p + "_segment_allocated_bytes", 0.0)),
        }

    q_source = "prefix_cache_queries_total" if used_local_q else ("external_prefix_cache_queries_total" if used_ext_q else "none")
    if q_tot <= 0 and (loc_tot + ext_tot) > 0:
        sent_in = sum(
            int(ev.get("expected_prompt_tokens") if ev.get("expected_prompt_tokens") is not None else (ev.get("prompt_tokens") or 0))
            for ev in all_sends
            if lo <= float(ev.get("wall_time") or 0.0) <= hi
        )
        q_tot = float(sent_in if (scope == "window" and sent_in > 0) else in_tokens)
        q_source = "client_prompt_tokens_fallback (P_PREFIX_CACHE=0)"

    # Per-D and per-DP stats
    per_d = {}
    per_dp = {}
    dp_run_means = []
    dp_kv_means = []
    for dr in ds_roles:
        lbl = ("D1" if len(ds_roles) > 1 else "D") if dr == "D" else dr
        per_d[lbl] = {
            "role": dr,
            "running": weighted_time_stats(samples, lo, hi, lambda x, dr=dr: x[dr].get("running") if dr in x else None),
            "waiting": weighted_time_stats(samples, lo, hi, lambda x, dr=dr: x[dr].get("waiting") if dr in x else None),
            "capacity": weighted_time_stats(samples, lo, hi, lambda x, dr=dr: x[dr].get("capacity") if dr in x else None),
            "non_capacity": weighted_time_stats(
                samples, lo, hi,
                lambda x, dr=dr: max(0.0, float(x[dr].get("waiting", 0.0)) - float(x[dr].get("capacity", 0.0))) if dr in x else None,
            ),
            "kv_pct": weighted_time_stats(samples, lo, hi, lambda x, dr=dr: 100.0 * float(x[dr]["kv_usage"]) if dr in x else None),
            "store_gib": weighted_time_stats(samples, lo, hi, lambda x, dr=dr: x["master"].get(dr + "_segment_allocated_bytes", 0.0)),
            "kv_plan": d_logs[dr],
        }
        n_dp_m = max((len(s[dr].get("dp_running") or []) for s in samples if dr in s), default=0)
        for idx in range(n_dp_m):
            dp_key = f"{lbl}.DP{idx}"
            st_r = weighted_time_stats(samples, lo, hi, lambda x, dr=dr, i=idx: x[dr]["dp_running"][i] if dr in x and i < len(x[dr].get("dp_running") or []) else None)
            st_w = weighted_time_stats(samples, lo, hi, lambda x, dr=dr, i=idx: x[dr]["dp_waiting"][i] if dr in x and i < len(x[dr].get("dp_waiting") or []) else None)
            st_c = weighted_time_stats(samples, lo, hi, lambda x, dr=dr, i=idx: x[dr]["dp_capacity"][i] if dr in x and i < len(x[dr].get("dp_capacity") or []) else None)
            st_k = weighted_time_stats(samples, lo, hi, lambda x, dr=dr, i=idx: 100.0 * float(x[dr]["dp_kv_usage"][i]) if dr in x and i < len(x[dr].get("dp_kv_usage") or []) else None)
            per_dp[dp_key] = {"running": st_r, "waiting": st_w, "capacity": st_c, "kv_pct": st_k}
            if st_r["mean"] is not None:
                dp_run_means.append(st_r["mean"])
            if st_k["mean"] is not None:
                dp_kv_means.append(st_k["mean"])

    dp_balance = {
        "dp_count": len(per_dp),
        "run_mean_min": min(dp_run_means) if dp_run_means else None,
        "run_mean_max": max(dp_run_means) if dp_run_means else None,
        "run_max_over_min": (max(dp_run_means) / min(dp_run_means)) if (dp_run_means and min(dp_run_means) > 0) else None,
        "run_cv_pct": (100.0 * statistics.pstdev(dp_run_means) / statistics.fmean(dp_run_means)) if (len(dp_run_means) > 1 and statistics.fmean(dp_run_means) > 0) else 0.0,
        "kv_mean_min_pct": min(dp_kv_means) if dp_kv_means else None,
        "kv_mean_max_pct": max(dp_kv_means) if dp_kv_means else None,
    }

    # 4. Store occupancy, eviction & overflow analysis
    p_store_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x["master"].get(p + "_segment_allocated_bytes", 0.0)) for p in ps))
    d_store_tot = weighted_time_stats(samples, lo, hi, lambda x: sum(float(x["master"].get(dr + "_segment_allocated_bytes", 0.0)) for dr in ds_roles))
    all_store_tot = weighted_time_stats(samples, lo, hi, lambda x: float(x["master"].get("allocated", 0.0)))
    store_ev = detect_store_events(samples, lo, hi, ds_roles, t0)

    # 5. PD Main-KV duplication / overlap (prefer exact blocks/p1/overlap.json if present)
    exact_overlap = None
    for cand in (pdir / "overlap.json", pdir.parent.parent / "blocks/p1/overlap.json"):
        if cand.is_file():
            try:
                exact_overlap = read_json(cand)
            except Exception:
                pass
            break
    pd_overlap = compute_pd_overlap_from_perf(all_done, samples, lo, hi, ds_roles, dram_alloc_per_d_gib)

    # 6. Little's Law queueing attribution on TTFT
    # E[W_q] = L_q / lambda; compare D capacity wait time + P wait time vs observed TTFT
    req_rate = len(done_recs) / window_s if window_s > 0 else 0.0
    est_d_wait_s = (d_wait_tot["mean"] / req_rate) if (d_wait_tot["mean"] is not None and req_rate > 0) else None
    est_d_cap_wait_s = (d_cap_tot["mean"] / req_rate) if (d_cap_tot["mean"] is not None and req_rate > 0) else None
    est_p_wait_s = (p_wait_tot["mean"] / req_rate) if (p_wait_tot["mean"] is not None and req_rate > 0) else None
    est_p_exec_s = (p_run_tot["mean"] / req_rate) if (p_run_tot["mean"] is not None and req_rate > 0) else None
    ttft_mean = statistics.fmean(ttfts) if ttfts else None

    # 7. Time-bucket evolution (default 15-min buckets over full run + drain)
    bucket_s = max(60.0, bucket_min * 60.0)
    total_dur = max(1.0, last_done - t0)
    n_buckets = int(math.ceil(min(deadline - t0, total_dur) / bucket_s))
    timeline = []
    for bi in range(n_buckets):
        b_lo = t0 + bi * bucket_s
        b_hi = min(deadline, t0 + (bi + 1) * bucket_s)
        if b_hi <= b_lo:
            continue
        timeline.append((f"{int(bi * bucket_min)}-{int(min((bi + 1) * bucket_min, round((deadline - t0) / 60.0)))}m", b_lo, b_hi))
    if last_done > deadline + 1.0:
        timeline.append(("drain", deadline, last_done))

    timeline_rows = []
    for label, b_lo, b_hi in timeline:
        dt_b = max(1e-6, b_hi - b_lo)
        sub_done = [r for r in all_done if b_lo < float(r.get("end_unix", 0)) <= b_hi]
        sub_send = [e for e in all_sends if b_lo < float(e.get("wall_time", 0)) <= b_hi]
        b_out = sum(int((r.get("usage") or {}).get("completion_tokens") or 0) for r in sub_done)
        b_in = sum(int((r.get("usage") or {}).get("prompt_tokens") or 0) for r in sub_done)
        b_ttft = [float(r["ttft_s"]) for r in sub_done if r.get("ttft_s") is not None]
        b_tpot = [float(r["tpot_ms"]) for r in sub_done if r.get("tpot_ms") is not None]
        b_reused = sum(1 for r in sub_done if int(r.get("reused_decoded_tokens") or 0) > 0)
        sb_lo = sample_at_or_before(samples, b_lo)
        sb_hi = sample_at_or_after(samples, b_hi)
        b_eh = sum(max(0.0, float(sb_hi[p]["ext_hit"]) - float(sb_lo[p]["ext_hit"])) for p in ps)
        b_lh = sum(max(0.0, float(sb_hi[p]["local_hit"]) - float(sb_lo[p]["local_hit"])) for p in ps)
        b_ql = sum(max(0.0, float(sb_hi[p]["query"]) - float(sb_lo[p]["query"])) for p in ps)
        b_qe = sum(max(0.0, float(sb_hi[p].get("ext_query", 0.0)) - float(sb_lo[p].get("ext_query", 0.0))) for p in ps)
        b_q = b_ql if b_ql > 0 else (b_qe if b_qe > 0 else float(sum(int(e.get("expected_prompt_tokens") if e.get("expected_prompt_tokens") is not None else (e.get("prompt_tokens") or 0)) for e in sub_send) or b_in))
        b_hit = min(100.0, 100.0 * (b_lh + b_eh) / b_q) if b_q > 0 else None

        b_p_run = weighted_time_stats(samples, b_lo, b_hi, lambda x: sum(float(x[p].get("running", 0.0)) for p in ps))["mean"]
        b_p_wait = weighted_time_stats(samples, b_lo, b_hi, lambda x: sum(float(x[p].get("waiting", 0.0)) for p in ps))["mean"]
        b_d_run = weighted_time_stats(samples, b_lo, b_hi, lambda x: sum(float(x[dr].get("running", 0.0)) for dr in ds_roles if dr in x))["mean"]
        b_d_wait = weighted_time_stats(samples, b_lo, b_hi, lambda x: sum(float(x[dr].get("waiting", 0.0)) for dr in ds_roles if dr in x))["mean"]
        b_d_cap = weighted_time_stats(samples, b_lo, b_hi, lambda x: sum(float(x[dr].get("capacity", 0.0)) for dr in ds_roles if dr in x))["mean"]
        b_d_kv = weighted_time_stats(samples, b_lo, b_hi, lambda x: 100.0 * sum(float(x[dr].get("kv_usage", 0.0)) for dr in ds_roles if dr in x) / max(1, len(ds_roles)))["mean"]
        b_st_end = float(sb_hi["master"].get("allocated", 0.0))
        b_dst_end = sum(float(sb_hi["master"].get(dr + "_segment_allocated_bytes", 0.0)) for dr in ds_roles)
        b_ev_cnt = max(0.0, float((sb_hi["master"].get("eviction") or {}).get("master_attempted_evictions_total", 0.0)) - float((sb_lo["master"].get("eviction") or {}).get("master_attempted_evictions_total", 0.0)))
        b_ov = compute_pd_overlap_from_perf(all_done, samples, b_lo, b_hi, ds_roles, dram_alloc_per_d_gib)

        timeline_rows.append({
            "bucket": label,
            "duration_s": round(dt_b, 1),
            "completed": len(sub_done),
            "out_tok_s": b_out / dt_b,
            "avg_in": (b_in / len(sub_done)) if sub_done else None,
            "avg_out": (b_out / len(sub_done)) if sub_done else None,
            "ttft_mean_s": statistics.fmean(b_ttft) if b_ttft else None,
            "ttft_p95_s": pct(b_ttft, 0.95),
            "tpot_mean_ms": statistics.fmean(b_tpot) if b_tpot else None,
            "reuse_turn_pct": (100.0 * b_reused / len(sub_done)) if sub_done else None,
            "p_run": b_p_run,
            "p_wait": b_p_wait,
            "d_run": b_d_run,
            "d_wait": b_d_wait,
            "d_cap": b_d_cap,
            "d_kv_pct": b_d_kv,
            "hit_pct": b_hit,
            "store_end_gib": b_st_end,
            "d_store_end_gib": b_dst_end,
            "evictions": int(round(b_ev_cnt)),
            "pd_dup_gib": b_ov["phys_pd_dup_mean_gib"],
        })

    # 8. Snapshots (3600s / 5400s / 7200s)
    snapshots = csum.get("snapshots") or {}
    if not snapshots:
        for sp in sorted(cdir.glob("snapshot_*s.json")):
            try:
                so = read_json(sp)
                snapshots[f"{int(so['snapshot_s'])}s"] = so
            except Exception:
                pass

    # 9. Root session depth stats
    root_turns = Counter(r.get("root_id") for r in all_done if r.get("root_id"))
    root_depth_st = dist_stats([float(v) for v in root_turns.values()])

    # 10. Dual-scope comparison (window vs total)
    dual_scope = {}
    if kind == "agentx":
        for sc_name, sc_key in (("window", "in_window"), ("total", "total_including_drain")):
            bk = csum.get(sc_key) or {}
            dual_scope[sc_name] = {
                "window_s": bk.get("window_s"),
                "requests_completed": bk.get("requests_completed"),
                "input_tokens": bk.get("input_tokens"),
                "output_tokens": bk.get("output_tokens"),
                "output_tokens_per_s": bk.get("output_tokens_per_s"),
                "stream_out_tok_s": bk.get("stream_out_tok_s"),
                "ttft_mean_s": bk.get("ttft_mean_s"),
                "ttft_p50_s": bk.get("ttft_p50_s"),
                "ttft_p95_s": bk.get("ttft_p95_s"),
                "ttft_p99_s": bk.get("ttft_p99_s"),
                "tpot_mean_ms": bk.get("tpot_mean_ms"),
                "tpot_p50_ms": bk.get("tpot_p50_ms"),
                "tpot_p95_ms": bk.get("tpot_p95_ms"),
                "itl_mean_ms": bk.get("itl_mean_ms"),
                "itl_p95_ms": bk.get("itl_p95_ms"),
                "itl_p99_ms": bk.get("itl_p99_ms"),
            }

    p_store_cap = g["ps"] * p_count
    d_store_cap = g["ds"] * d_count
    d_sparse_cap = g["sparse"] * d_dp * d_count

    return {
        "run_path": str(pdir),
        "kind": kind,
        "scope": scope,
        "case": g["case"],
        "topology": f"{p_count}P(DP{p_dp}xTP{16 // p_dp})+{d_count}D(DP{d_dp}xTP{16 // d_dp})",
        "params": g,
        "quota": {
            "p_store_total_gib": p_store_cap,
            "d_store_total_gib": d_store_cap,
            "store_total_gib": p_store_cap + d_store_cap,
            "d_sparse_total_gib": d_sparse_cap,
            "total_budget_gib": p_store_cap + d_store_cap + d_sparse_cap,
            "p_total_slots": p_total_slots,
            "d_total_slots": d_total_slots,
        },
        "dual_scope": dual_scope,
        "throughput": {
            "window_s": window_s,
            "configured_duration_s": csum.get("configured_duration_s"),
            "concurrency_roots": csum.get("concurrency"),
            "roots_started": csum.get("roots_started"),
            "roots_completed": csum.get("roots_completed"),
            "root_turns": root_depth_st,
            "requests_sent": csum.get("requests_sent"),
            "requests_completed": len(done_recs),
            "requests_failed": len(all_errors),
            "fail_rate_pct": (100.0 * len(all_errors) / max(1, len(all_done) + len(all_errors))),
            "input_tokens": in_tokens,
            "output_tokens": out_tokens,
            "output_tok_s": out_tokens / window_s,
            "stream_out_tok_s": bucket.get("stream_out_tok_s"),
            "input_tok_s": in_tokens / window_s,
            "req_s": req_rate,
            "in_len": dist_stats([float(x) for x in in_lens]),
            "out_len": dist_stats([float(x) for x in out_lens]),
            "client_inflight": inflight_st,
        },
        "latency": {
            "ttft_s": dist_stats(ttfts),
            "tpot_ms": dist_stats(tpots),
            "e2e_s": dist_stats(e2es),
            "decode_s": dist_stats(decode_durs),
            "ttft_share_of_e2e_pct": dist_stats(ttft_shares),
            "itl_ms": {
                "mean": bucket.get("itl_mean_ms"),
                "p50": bucket.get("itl_p50_ms"),
                "p90": bucket.get("itl_p90_ms"),
                "p95": bucket.get("itl_p95_ms"),
                "p99": bucket.get("itl_p99_ms"),
            },
            "ttft_attribution_littles_law": {
                "observed_ttft_mean_s": ttft_mean,
                "est_p_wait_s": est_p_wait_s,
                "est_p_exec_s": est_p_exec_s,
                "est_d_total_wait_s": est_d_wait_s,
                "est_d_capacity_wait_s": est_d_cap_wait_s,
                "est_d_noncap_wait_s": (est_d_wait_s - est_d_cap_wait_s) if (est_d_wait_s is not None and est_d_cap_wait_s is not None) else None,
                "d_cap_wait_share_of_ttft_pct": (100.0 * est_d_cap_wait_s / ttft_mean) if (est_d_cap_wait_s is not None and ttft_mean and ttft_mean > 0) else None,
            },
            "by_input_bucket": by_in_bucket,
            "by_branch": by_branch,
            "by_match_kind": by_match_kind,
        },
        "queue_and_batch": {
            "p_running": p_run_tot,
            "p_slot_util_mean_pct": (100.0 * p_run_tot["mean"] / p_total_slots) if (p_run_tot["mean"] is not None and p_total_slots) else None,
            "p_waiting": p_wait_tot,
            "d_running": d_run_tot,
            "d_slot_util_mean_pct": (100.0 * d_run_tot["mean"] / d_total_slots) if (d_run_tot["mean"] is not None and d_total_slots > 0) else None,
            "d_waiting": d_wait_tot,
            "d_capacity_wait": d_cap_tot,
            "d_non_capacity_wait": d_noncap_tot,
            "d_cap_share_of_wait_pct": (100.0 * d_cap_tot["mean"] / d_wait_tot["mean"]) if (d_cap_tot["mean"] is not None and d_wait_tot["mean"] and d_wait_tot["mean"] > 0) else None,
            "d_kv_usage_pct": d_kv_tot,
            "per_p": per_p,
            "per_d": per_d,
            "per_dp": per_dp,
            "dp_balance": dp_balance,
        },
        "prefix_and_store": {
            "query_tokens": q_tot,
            "query_source": q_source,
            "local_hit_tokens": loc_tot,
            "ext_hit_tokens": ext_tot,
            "total_hit_pct": min(100.0, 100.0 * (loc_tot + ext_tot) / q_tot) if q_tot > 0 else 0.0,
            "local_hit_pct": min(100.0, 100.0 * loc_tot / q_tot) if q_tot > 0 else 0.0,
            "ext_hit_pct": min(100.0, 100.0 * ext_tot / q_tot) if q_tot > 0 else 0.0,
            "p_store_gib": p_store_tot,
            "d_store_gib": d_store_tot,
            "total_store_gib": all_store_tot,
            "store_events": store_ev,
            "net_write_gib_s": (
                ((all_store_tot["max"] or 0.0) + (store_ev["evicted_gib_exact"] or store_ev["evicted_gib_est_main_kv"])) / window_s
                if window_s > 0 else 0.0
            ),
        },
        "pd_overlap": pd_overlap,
        "exact_block_overlap": exact_overlap,
        "thinking_replay": csum.get("thinking_replay"),
        "snapshots": snapshots,
        "timeline": timeline_rows,
        "errors": [
            {
                "wall_time": e.get("wall_time"),
                "rel_s": (float(e["wall_time"]) - t0) if e.get("wall_time") is not None else None,
                "request_id": e.get("request_id"),
                "root_id": e.get("root_id"),
                "error": e.get("error"),
            }
            for e in all_errors
        ],
    }


def render_markdown(d: dict) -> str:
    q = d["quota"]
    t = d["throughput"]
    l = d["latency"]
    qb = d["queue_and_batch"]
    ps = d["prefix_and_store"]
    ov = d["pd_overlap"]
    g = d["params"]
    tr = d.get("thinking_replay") or {}

    lines = [
        f"# 深度压测分析报告：{d['case']}（{d['topology']}）",
        "",
        f"- **运行目录**：`{d['run_path']}`",
        f"- **分析口径**：`{d['scope']}`（窗口 `{t['window_s']:.1f}s` / 配置 `{t['configured_duration_s']}s`）| **并发根树**：`c={t['concurrency_roots']}` | **P 本地 HBM APC**：`{'ON' if g.get('p_prefix_cache', 1) else 'OFF'}` | **P Chunked Prefill**：`{g.get('p_max_num_batched_tokens', 4096)}` | **Indexer K 精度**：`{g.get('indexer_kv_dtype', 'bf16')}`",
        f"- **对称双池配额**：Mooncake Store `P {q['p_store_total_gib']} + D {q['d_store_total_gib']} = {q['store_total_gib']} GiB` | D HiSparse 主 KV `{q['d_sparse_total_gib']} GiB` | **总预算 `{q['total_budget_gib']} GiB`** | P/D 总物理并发槽 `{fmt(q.get('p_total_slots'), '.0f')} / {q['d_total_slots']}`",
        "",
        "---",
        "",
        "## 一、全局总览与双口径对比（严格窗内 vs 含收尾全量）",
    ]

    if d["dual_scope"]:
        w = d["dual_scope"].get("window") or {}
        a = d["dual_scope"].get("total") or {}
        lines += [
            "| 指标 | 严格窗内（window，推荐对标） | 含收尾全量（total） |",
            "|---|---:|---:|",
            f"| 统计时长 | `{fmt(w.get('window_s'), '.1f', ' s')}` ({fmt_dur(w.get('window_s') or 0)}) | `{fmt(a.get('window_s'), '.1f', ' s')}` ({fmt_dur(a.get('window_s') or 0)}) |",
            f"| 完成请求 / 失败请求 | `{w.get('requests_completed', 0):,}` / `{t['requests_failed']}` | `{a.get('requests_completed', 0):,}` / `{t['requests_failed']}` ({t['fail_rate_pct']:.2f}%) |",
            f"| **完工输出吞吐（Output Thpt）** | **{fmt(w.get('output_tokens_per_s'), '.2f', ' tok/s')}** | {fmt(a.get('output_tokens_per_s'), '.2f', ' tok/s')} |",
            f"| **实时流式吞吐（Stream Thpt）** | **{fmt(w.get('stream_out_tok_s'), '.2f', ' tok/s')}** | {fmt(a.get('stream_out_tok_s'), '.2f', ' tok/s')} |",
            f"| 总输入 / 总输出 tokens | `{fmt_num(w.get('input_tokens'))}` / `{fmt_num(w.get('output_tokens'))}` | `{fmt_num(a.get('input_tokens'))}` / `{fmt_num(a.get('output_tokens'))}` |",
            f"| TTFT 均值 / P50 / P95 / P99 (s) | `{fmt(w.get('ttft_mean_s'))}` / `{fmt(w.get('ttft_p50_s'))}` / **`{fmt(w.get('ttft_p95_s'))}`** / `{fmt(w.get('ttft_p99_s'))}` | `{fmt(a.get('ttft_mean_s'))}` / `{fmt(a.get('ttft_p50_s'))}` / `{fmt(a.get('ttft_p95_s'))}` / `{fmt(a.get('ttft_p99_s'))}` |",
            f"| TPOT 均值 / P50 / P95 (ms) | `{fmt(w.get('tpot_mean_ms'))}` / `{fmt(w.get('tpot_p50_ms'))}` / **`{fmt(w.get('tpot_p95_ms'))}`** | `{fmt(a.get('tpot_mean_ms'))}` / `{fmt(a.get('tpot_p50_ms'))}` / `{fmt(a.get('tpot_p95_ms'))}` |",
            f"| ITL 均值 / P95 / P99 (ms) | `{fmt(w.get('itl_mean_ms'))}` / `{fmt(w.get('itl_p95_ms'))}` / `{fmt(w.get('itl_p99_ms'))}` | `{fmt(a.get('itl_mean_ms'))}` / `{fmt(a.get('itl_p95_ms'))}` / `{fmt(a.get('itl_p99_ms'))}` |",
            "",
        ]

    il = t["in_len"]
    ol = t["out_len"]
    rt = t["root_turns"]
    p_slot_s = f" ({fmt(qb['p_slot_util_mean_pct'], '.1f', '%')} 槽)" if qb.get("p_slot_util_mean_pct") is not None else ""
    lines += [
        f"- **请求长度分布（`{d['scope']}`）**：输入均 `{fmt_num(il['mean'])}`（P50 `{fmt_num(il['p50'])}`, P90 `{fmt_num(il['p90'])}`, P95 `{fmt_num(il['p95'])}`, P99 `{fmt_num(il['p99'])}`, Max `{fmt_num(il['max'])}`）；输出均 `{fmt_num(ol['mean'])}`（P50 `{fmt_num(ol['p50'])}`, P90 `{fmt_num(ol['p90'])}`, P95 `{fmt_num(ol['p95'])}`, Max `{fmt_num(ol['max'])}`）",
        f"- **会话树推进**：启动根树 `{t['roots_started']}` / 完成根树 `{t['roots_completed']}` | 单树平均完成轮次 `{fmt(rt['mean'], '.1f')}`（P50 `{fmt(rt['p50'], '.0f')}`, Max `{fmt(rt['max'], '.0f')}`）| 客户端在途 BS 均 `{fmt(t['client_inflight']['mean'], '.1f')}` / P95 `{fmt(t['client_inflight']['p95'], '.0f')}` / 峰 `{fmt(t['client_inflight']['max'], '.0f')}`",
        "",
        "---",
        "",
        "## 二、P 端与 D 端排队、Running Batch 及负载均衡（核心）",
        "",
        "### 2.1 集群总览（时间积分分布）",
        "| 队列 / 批次维度 | 均值 | P50 | P90 | P95 | P99 | 峰值 | >0 时长占比 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        f"| **P 端 Running Batch（合计）** | **{fmt(qb['p_running']['mean'])}**{p_slot_s} | {fmt(qb['p_running']['p50'], '.0f')} | {fmt(qb['p_running']['p90'], '.0f')} | {fmt(qb['p_running']['p95'], '.0f')} | {fmt(qb['p_running']['p99'], '.0f')} | **{fmt(qb['p_running']['max'], '.0f')}** | {fmt(qb['p_running']['gt_pct'], '.1f', '%')} |",
        f"| **P 端平均排队 Waiting（合计）** | **{fmt(qb['p_waiting']['mean'])}** | {fmt(qb['p_waiting']['p50'], '.0f')} | {fmt(qb['p_waiting']['p90'], '.0f')} | {fmt(qb['p_waiting']['p95'], '.0f')} | {fmt(qb['p_waiting']['p99'], '.0f')} | **{fmt(qb['p_waiting']['max'], '.0f')}** | {fmt(qb['p_waiting']['gt_pct'], '.1f', '%')} |",
        f"| **D 端 Running Batch（合计）** | **{fmt(qb['d_running']['mean'])}** ({fmt(qb['d_slot_util_mean_pct'], '.1f', '%')} 槽) | {fmt(qb['d_running']['p50'], '.0f')} | {fmt(qb['d_running']['p90'], '.0f')} | {fmt(qb['d_running']['p95'], '.0f')} | {fmt(qb['d_running']['p99'], '.0f')} | **{fmt(qb['d_running']['max'], '.0f')}** | {fmt(qb['d_running']['gt_pct'], '.1f', '%')} |",
        f"| **D 端总排队 Waiting（合计）** | **{fmt(qb['d_waiting']['mean'])}** | {fmt(qb['d_waiting']['p50'], '.0f')} | {fmt(qb['d_waiting']['p90'], '.0f')} | {fmt(qb['d_waiting']['p95'], '.0f')} | {fmt(qb['d_waiting']['p99'], '.0f')} | **{fmt(qb['d_waiting']['max'], '.0f')}** | {fmt(qb['d_waiting']['gt_pct'], '.1f', '%')} |",
        f"| ↳ **D 容量等待（`reason=capacity`）** | **{fmt(qb['d_capacity_wait']['mean'])}** ({fmt(qb['d_cap_share_of_wait_pct'], '.1f', '%')} of wait) | {fmt(qb['d_capacity_wait']['p50'], '.0f')} | {fmt(qb['d_capacity_wait']['p90'], '.0f')} | {fmt(qb['d_capacity_wait']['p95'], '.0f')} | {fmt(qb['d_capacity_wait']['p99'], '.0f')} | **{fmt(qb['d_capacity_wait']['max'], '.0f')}** | **{fmt(qb['d_capacity_wait']['gt_pct'], '.1f', '%')}** |",
        f"| ↳ **D 非容量等待（`waiting - capacity`）** | {fmt(qb['d_non_capacity_wait']['mean'])} | {fmt(qb['d_non_capacity_wait']['p50'], '.0f')} | {fmt(qb['d_non_capacity_wait']['p90'], '.0f')} | {fmt(qb['d_non_capacity_wait']['p95'], '.0f')} | {fmt(qb['d_non_capacity_wait']['p99'], '.0f')} | {fmt(qb['d_non_capacity_wait']['max'], '.0f')} | {fmt(qb['d_non_capacity_wait']['gt_pct'], '.1f', '%')} |",
        f"| **D 逻辑 KV 使用率（整机平均）** | **{fmt(qb['d_kv_usage_pct']['mean'], '.1f', '%')}** | {fmt(qb['d_kv_usage_pct']['p50'], '.1f', '%')} | {fmt(qb['d_kv_usage_pct']['p90'], '.1f', '%')} | {fmt(qb['d_kv_usage_pct']['p95'], '.1f', '%')} | {fmt(qb['d_kv_usage_pct']['p99'], '.1f', '%')} | **{fmt(qb['d_kv_usage_pct']['max'], '.1f', '%')}** | - |",
        "",
    ]

    att = l["ttft_attribution_littles_law"]
    lines += [
        "### 2.2 TTFT 排队耗时归因（Little's Law：`E[W] = L / λ`）",
        f"- 实测 **TTFT 均值 = `{fmt(att['observed_ttft_mean_s'], '.2f', ' s')}`**（请求吞吐 `λ = {t['req_s']:.3f} req/s`）：",
        f"  - **D 端总排队估算耗时**：`{fmt(att['est_d_total_wait_s'], '.2f', ' s')}`，其中 **D 调度队列等待（`reason=capacity`，含 KV 水位/块不足与并发槽满）≈ `{fmt(att['est_d_capacity_wait_s'], '.2f', ' s')}`**（占 TTFT 的 **`{fmt(att['d_cap_wait_share_of_ttft_pct'], '.1f', '%')}`**），非容量等待 ≈ `{fmt(att['est_d_noncap_wait_s'], '.2f', ' s')}`；",
        f"  - **P 端排队估算耗时**：`{fmt(att['est_p_wait_s'], '.2f', ' s')}`；**P 端 Prefill 执行估算耗时**：`{fmt(att['est_p_exec_s'], '.2f', ' s')}`。",
        "",
        "### 2.3 分 P 节点排队、运行态与 Store 负载",
        "| 节点 | Running BS（均/P95/峰） | Waiting（均/P95/峰/有排队%） | HBM KV%（均/峰） | Store 占用（均/峰 GiB） | 外部命中 tokens | 命中率 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for p, v in qb["per_p"].items():
        hit_s = f"{v['total_hit_pct']:.2f}%" if v["total_hit_pct"] is not None else "-"
        lines.append(
            f"| **{p}** | {fmt(v['running']['mean'])} / {fmt(v['running']['p95'], '.0f')} / {fmt(v['running']['max'], '.0f')} | "
            f"{fmt(v['waiting']['mean'])} / {fmt(v['waiting']['p95'], '.0f')} / {fmt(v['waiting']['max'], '.0f')} / {fmt(v['waiting']['gt_pct'], '.1f', '%')} | "
            f"{fmt(v['kv_pct']['mean'], '.1f', '%')} / {fmt(v['kv_pct']['max'], '.1f', '%')} | "
            f"{fmt(v['store_gib']['mean'], '.1f')} / {fmt(v['store_gib']['max'], '.1f')} | {fmt_num(v['ext_hit_tokens'])} | {hit_s} |"
        )

    lines += [
        "",
        "### 2.4 分 D 节点 & 全部 DP 引擎排队与负载均衡",
        "| D 节点 | Running BS（均/P95/峰） | 总 Waiting（均/峰） | 容量等待（均/P95/峰/触发%） | 非容量等待均 | 逻辑 KV%（均/峰） | D Store（均/峰 GiB） |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for lbl, v in qb["per_d"].items():
        lines.append(
            f"| **{lbl}** | {fmt(v['running']['mean'])} / {fmt(v['running']['p95'], '.0f')} / {fmt(v['running']['max'], '.0f')} | "
            f"{fmt(v['waiting']['mean'])} / {fmt(v['waiting']['max'], '.0f')} | "
            f"**{fmt(v['capacity']['mean'])}** / {fmt(v['capacity']['p95'], '.0f')} / {fmt(v['capacity']['max'], '.0f')} / {fmt(v['capacity']['gt_pct'], '.1f', '%')} | "
            f"{fmt(v['non_capacity']['mean'])} | {fmt(v['kv_pct']['mean'], '.1f', '%')} / {fmt(v['kv_pct']['max'], '.1f', '%')} | "
            f"{fmt(v['store_gib']['mean'], '.1f')} / {fmt(v['store_gib']['max'], '.1f')} |"
        )

    if qb["per_dp"]:
        bal = qb["dp_balance"]
        lines += [
            "",
            f"- **跨 DP 均衡度（共 {bal['dp_count']} 个 DP）**：单 DP Running BS 均值范围 `{fmt(bal['run_mean_min'])} – {fmt(bal['run_mean_max'])}`（最大/最小比 `{fmt(bal['run_max_over_min'])}x`，变异系数 CV = `{fmt(bal['run_cv_pct'], '.1f', '%')}`）；逻辑 KV% 均值范围 `{fmt(bal['kv_mean_min_pct'], '.1f', '%')} – {fmt(bal['kv_mean_max_pct'], '.1f', '%')}`。",
            "",
            "| DP 引擎 | Running BS（均/P95/峰） | 总 Waiting（均/峰） | 容量等待（均/峰/触发%） | 逻辑 KV%（均/P95/峰） |",
            "|---|---:|---:|---:|---:|",
        ]
        for dp_k, v in qb["per_dp"].items():
            lines.append(
                f"| `{dp_k}` | {fmt(v['running']['mean'])} / {fmt(v['running']['p95'], '.0f')} / {fmt(v['running']['max'], '.0f')} | "
                f"{fmt(v['waiting']['mean'])} / {fmt(v['waiting']['max'], '.0f')} | "
                f"{fmt(v['capacity']['mean'])} / {fmt(v['capacity']['max'], '.0f')} / {fmt(v['capacity']['gt_pct'], '.1f', '%')} | "
                f"{fmt(v['kv_pct']['mean'], '.1f', '%')} / {fmt(v['kv_pct']['p95'], '.1f', '%')} / {fmt(v['kv_pct']['max'], '.1f', '%')} |"
            )

    # Section 3: PD Main-KV duplication / overlap
    lines += [
        "",
        "---",
        "",
        "## 三、PD 数据重复量分析（Mooncake Store ↔ D 端主 KV 重叠冗余）",
        "",
    ]
    if d.get("exact_block_overlap"):
        ex = d["exact_block_overlap"]
        o = ex.get("all_snapshots") or {}
        lines += [
            "> **数据源**：检测到块级实测 `overlap.json`（`blocks` 阶段物理块哈希精确对齐），以下同时展示块级实测与 `perf` 理论核算。",
            f"- **块级精确实测**：平均活跃主 KV `{fmt(o.get('mean_active_GiB'))} GiB` | 平均重复量 **`{fmt(o.get('mean_overlap_GiB'))} GiB`** | 全局重复比例 **`{fmt(o.get('ratio_pct'))}%`** | 全 Workload 曾重复 KV 占比 **`{fmt(ex.get('workload_overlap_pct'))}%`**",
            "",
        ]
    else:
        lines += [
            "> **口径说明**：本次运行的是 `perf` 阶段（未挂载 `dhook` 物理块哈希采样以防干扰性能，故无 `d-blocks.jsonl`/`store-keys.jsonl`）。以下基于 `events.jsonl` 逐请求解码时间线与 `metrics.jsonl` 2s 物理主 KV/Store/淘汰曲线进行**双来源交叉验证与精确时间积分核算**。",
            "> **物理机制**：每条请求在 P 侧 Prefill 时将全部完整 128-token prompt 块写入/命中 Mooncake Store，随后传输到 D 解码；在解码期间，这批 prompt 块**同时驻留在 Mooncake Store 与 D HiSparse DRAM 主 KV 池中**（形成双份冗余），而 D 新解码出的 token（以及 `<128` 尾块）因 D 为 `kv_consumer` 仅独占驻留在 D 端。",
            "",
        ]

    lines += [
        "| PD 重复量维度 | 均值 | P95 / 下界 | 峰值 | 口径与说明 |",
        "|---|---:|---:|---:|---|",
        f"| **D 物理活跃主 KV（`metrics.jsonl` 实测）** | **`{ov['phys_d_main_kv_mean_gib']:.1f} GiB`** | - | **`{ov['phys_d_main_kv_peak_gib']:.1f} GiB`** | 含在途解码 KV + D 本地 LRU 暂留前缀块 |",
        f"| **D 在途解码请求主 KV（`events.jsonl` 积分）** | `{ov['req_active_main_kv_mean_gib']:.1f} GiB` | P95 `{fmt(ov['req_active_main_kv_p95_gib'], '.1f', ' GiB')}` | `{ov['req_active_main_kv_peak_gib']:.1f} GiB` | 仅计 `[decode_start, end]` 在途请求（与物理差值 `{ov['d_lru_or_dedup_gap_gib']:+.1f} GiB` 反映 D LRU 留存与共享去重净效应） |",
        f"| **PD 活跃重复主 KV（物理口径）** | **`{ov['phys_pd_dup_mean_gib']:.1f} GiB`** | 淘汰保守下界 `{ov['phys_pd_dup_lower_bound_gib']:.1f} GiB` | **`{ov['phys_pd_dup_peak_gib']:.1f} GiB`** | 同时存在于 Mooncake Store 与 D DRAM 的主 KV（LRU 仅淘汰最冷块，真实值紧贴左侧均值） |",
        f"| **PD 活跃重复主 KV（在途请求口径）** | `{ov['req_dup_main_kv_mean_gib']:.1f} GiB` | P95 `{fmt(ov['req_dup_main_kv_p95_gib'], '.1f', ' GiB')}` | `{ov['req_dup_main_kv_peak_gib']:.1f} GiB` | 在途解码请求的完整 128-tok prompt 块主 KV |",
        f"| **D 端独占新解码主 KV** | **`{ov['req_donly_decode_kv_mean_gib']:.2f} GiB`** | - | - | 正在解码的新生成 token + `<128` 尾块（D 不写回 Store） |",
        f"| **全局重复比例（占 D 物理活跃主 KV）** | **`{ov['phys_pd_dup_ratio_pct']:.2f}%`** | 保守下界 `{ov['phys_pd_dup_ratio_lower_pct']:.2f}%` | - | 在途请求口径为 `{ov['req_dup_ratio_pct']:.2f}%` |",
        f"| **Store 中同时活跃于 D 端的占比** | **`{ov['store_active_overlap_pct']:.1f}%`** | - | - | `PD 重复主 KV 均值 / Store 平均已用容量` |",
        f"| **全 Workload 曾重复 KV 位置占比** | **`{ov['workload_dup_pct']:.2f}%`** | - | - | 曾重复 `{fmt_num(ov['workload_dup_kv_positions'])}` / 总位置 `{fmt_num(ov['workload_total_kv_positions'])}`（D 独占 `{fmt_num(ov['workload_donly_kv_positions'])}`） |",
        "",
    ]

    # Section 4: Mooncake Store, Prefix Cache & Eviction
    sev = ps["store_events"]
    ov_str = ", ".join(
        f"{('D1' if dr == 'D' else dr)} 于 {fmt_dur(ts)} 起涨" if ts is not None else f"{('D1' if dr == 'D' else dr)} 未溢出"
        for dr, ts in sev["d_overflow_start_rel_s"].items()
    )
    ev_gib_show = sev["evicted_gib_exact"] if sev["evicted_gib_exact"] is not None else sev["evicted_gib_est_main_kv"]
    ev_gib_note = "Master 精确字节" if sev["evicted_gib_exact"] is not None else "按 11.5 MiB/key 估算主 KV"
    lines += [
        "---",
        "",
        "## 四、Mooncake Store 前缀命中、溢出与淘汰（Eviction）分析",
        "",
        "| 维度 | 数值 | 说明 |",
        "|---|---:|---|",
        f"| **P 合计前缀命中率** | **`{ps['total_hit_pct']:.2f}%`** | 本地 HBM `{ps['local_hit_pct']:.2f}%` + **Mooncake 外部 `{ps['ext_hit_pct']:.2f}%`**（分母：`{ps['query_source']}`） |",
        f"| 外部命中 / 总查询 tokens | `{fmt_num(ps['ext_hit_tokens'])}` / `{fmt_num(ps['query_tokens'])}` | 本地 HBM 命中 `{fmt_num(ps['local_hit_tokens'])}` |",
        f"| **全池 Store 占用（均 / P95 / 峰）** | **{fmt(ps['total_store_gib']['mean'], '.1f')}** / {fmt(ps['total_store_gib']['p95'], '.1f')} / **{fmt(ps['total_store_gib']['max'], '.1f', ' GiB')}** | 总配额 `{q['store_total_gib']} GiB`（峰值利用率 `{100.0 * (ps['total_store_gib']['max'] or 0.0) / max(1, q['store_total_gib']):.1f}%`） |",
        f"| P Store 占用（均 / 峰） | {fmt(ps['p_store_gib']['mean'], '.1f')} / {fmt(ps['p_store_gib']['max'], '.1f', ' GiB')} | 配额 `{q['p_store_total_gib']} GiB` |",
        f"| D Store 占用（均 / 峰） | {fmt(ps['d_store_gib']['mean'], '.1f')} / {fmt(ps['d_store_gib']['max'], '.1f', ' GiB')} | 配额 `{q['d_store_total_gib']} GiB`（溢出时刻：{ov_str}） |",
        f"| **淘汰触发次数 & 淘汰量** | 尝试 `{sev['eviction_delta'].get('master_attempted_evictions_total', 0):.0f}` 次 / 成功 `{sev['eviction_delta'].get('master_successful_evictions_total', 0):.0f}` 次 | 淘汰 `{sev['evicted_keys']:,.0f}` keys（约 **`{ev_gib_show:.1f} GiB`**，{ev_gib_note}）；首次淘汰于 `{fmt_dur(sev['first_eviction_rel_s']) if sev['first_eviction_rel_s'] is not None else '未发生'}` |",
        f"| Store 锯齿回落次数 / 净写入速率 | `{len(sev['sawtooth_drops'])}` 次 / `{ps['net_write_gib_s']:.3f} GiB/s` | 单步回落 >10 GiB 计为一次锯齿 |",
        "",
    ]
    if sev["sawtooth_drops"]:
        lines.append("锯齿回落明细：")
        for sd in sev["sawtooth_drops"]:
            lines.append(f"- `+{fmt_dur(sd['rel_s'])}`：`{sd['from_gib']:.1f} GiB → {sd['to_gib']:.1f} GiB`（释放 **`{sd['drop_gib']:.1f} GiB`**）")
        lines.append("")

    # Section 5: D-side DRAM Main KV & HBM Indexer K
    lines += [
        "---",
        "",
        "## 五、各 D 节点 Host DRAM 主 KV 与 NPU HBM Indexer K 占用",
        "",
        "| D 节点 | Indexer 精度 | 单 Die 可用 HBM | 单 DP 分配 DRAM / IdxK | 整机 DRAM 均/峰占用 | 单 DP IdxK HBM 均/峰（占可用HBM%） | 容量瓶颈 | 跑满 HBM 需 DRAM/DP |",
        "|---|---|---:|---:|---:|---:|---|---:|",
    ]
    for lbl, v in qb["per_d"].items():
        kp = v["kv_plan"]
        kv_m = (v["kv_pct"]["mean"] or 0.0) / 100.0
        kv_pk = (v["kv_pct"]["max"] or 0.0) / 100.0
        dram_m = kp["dram_alloc_node_gib"] * kv_m
        dram_pk = kp["dram_alloc_node_gib"] * kv_pk
        idx_m = kp["idx_alloc_per_dp_gib"] * kv_m
        idx_pk = kp["idx_alloc_per_dp_gib"] * kv_pk
        av = kp["avail_hbm_gib"]
        if kp["keep_device_kv_cache"]:
            dev_m = kp["device_alloc_per_dp_gib"] * kv_m
            dev_pk = kp["device_alloc_per_dp_gib"] * kv_pk
            alloc_col = f"{kp['dram_alloc_per_dp_gib']:.1f} / {kp['idx_alloc_per_dp_gib']:.2f} GiB (HBM总 {kp['device_alloc_per_dp_gib']:.2f}G)"
            idx_pct_s = f" | HBM总 {dev_m:.2f}/{dev_pk:.2f}G ({100.0 * dev_m / av:.1f}% / {100.0 * dev_pk / av:.1f}%)" if av else f" | HBM总 {dev_m:.2f}/{dev_pk:.2f}G"
        else:
            alloc_col = f"{kp['dram_alloc_per_dp_gib']:.1f} / {kp['idx_alloc_per_dp_gib']:.2f} GiB"
            idx_pct_s = f" ({100.0 * idx_m / av:.1f}% / {100.0 * idx_pk / av:.1f}%)" if av else ""
        lines.append(
            f"| **{lbl}** | `{kp['indexer_kv_dtype'] or '-'}` | {fmt(av, '.2f', ' GiB')} | "
            f"{alloc_col} | "
            f"**{dram_m:.1f}** / **{dram_pk:.1f} GiB** | {idx_m:.2f} / {idx_pk:.2f} GiB{idx_pct_s} | "
            f"`{kp['limiter']}` | {fmt(kp['dram_needed_fill_hbm_per_dp_gib'], '.0f', ' GiB')} |"
        )

    # Section 6: Latency breakdowns & Preserved Thinking
    lines += [
        "",
        "---",
        "",
        "## 六、延迟分桶拆解（按输入长度 / 分支 / 闭环 Thinking 类型）",
        "",
        "### 6.1 按输入长度分桶",
        "| 输入长度桶 | 请求数 (占比) | 均入 / 均出 | TTFT 均 / P50 / P95 (s) | TPOT 均 / P95 (ms) | E2E 均 / P95 (s) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for b_lbl, bv in l["by_input_bucket"].items():
        if bv["count"] == 0:
            continue
        lines.append(
            f"| `{b_lbl}` | {bv['count']:,} ({bv['share_pct']:.1f}%) | {fmt_num(bv['in_mean'])} / {fmt_num(bv['out_mean'])} | "
            f"{fmt(bv['ttft']['mean'])} / {fmt(bv['ttft']['p50'])} / {fmt(bv['ttft']['p95'])} | "
            f"{fmt(bv['tpot']['mean'])} / {fmt(bv['tpot']['p95'])} | "
            f"{fmt(bv['e2e']['mean'])} / {fmt(bv['e2e']['p95'])} |"
        )

    lines += [
        "",
        "### 6.2 按主干 vs 子 Agent 分支",
        "| 分支 | 请求数 (占比) | 均入 / 均出 | TTFT 均 / P95 (s) | TPOT 均 / P95 (ms) | E2E 均 / P95 (s) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for b_lbl, bv in l["by_branch"].items():
        if bv["count"] == 0:
            continue
        lines.append(
            f"| `{b_lbl}` | {bv['count']:,} ({bv['share_pct']:.1f}%) | {fmt_num(bv['in_mean'])} / {fmt_num(bv['out_mean'])} | "
            f"{fmt(bv['ttft']['mean'])} / {fmt(bv['ttft']['p95'])} | "
            f"{fmt(bv['tpot']['mean'])} / {fmt(bv['tpot']['p95'])} | "
            f"{fmt(bv['e2e']['mean'])} / {fmt(bv['e2e']['p95'])} |"
        )

    if tr.get("enabled") or l["by_match_kind"]:
        _dr = tr.get("decoded_reuse_ratio")
        if _dr is None:
            _cap = float(tr.get("total_captured_decoded_tokens") or 0.0)
            _dr = (float(tr.get("total_reused_decoded_tokens") or 0.0) / _cap) if _cap > 0 else 0.0
        lines += [
            "",
            "### 6.3 Preserved Thinking 闭环拼接类型拆解",
            f"- **契约**：`policy={tr.get('reuse_policy', '-')}`、`out_scale={tr.get('out_scale', 1.0)}`、`out_clamp=[{tr.get('out_min', 0)}, {tr.get('out_max', 0)}]`、`max_seq={tr.get('max_seq_tokens', 256000)}`、`strict_ids={tr.get('strict_token_ids', False)}`",
            f"- **复用统计**：复用轮次 `{tr.get('turns_with_decoded_reuse', 0):,}` | 复用解码 `{fmt_num(tr.get('total_reused_decoded_tokens'))}` / 捕获 `{fmt_num(tr.get('total_captured_decoded_tokens'))}` (`{100.0 * float(_dr):.1f}%`) | 来源 `{tr.get('token_id_sources', {})}`",
            "",
            "| 拼接类型（`reuse_match_kind`） | 轮次数 (占比) | 均入 / 均出 | 累计复用解码 tok | TTFT 均 / P95 (s) | TPOT 均 (ms) |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for mk, mv in l["by_match_kind"].items():
            lines.append(
                f"| `{mk}` | {mv['count']:,} ({mv['share_pct']:.1f}%) | {fmt_num(mv['in_mean'])} / {fmt_num(mv['out_mean'])} | "
                f"{fmt_num(mv['reused_toks'])} | {fmt(mv['ttft_mean'])} / {fmt(mv['ttft_p95'])} | {fmt(mv['tpot_mean'])} |"
            )

    # Section 7: Time-bucket evolution & intermediate snapshots
    lines += [
        "",
        "---",
        "",
        "## 七、分时段稳态演变趋势 & 里程碑快照",
        "",
        "| 时段 | 完成数 | 输出 tok/s | 均入 / 均出 | TTFT 均/P95(s) | TPOT 均(ms) | 复用轮次% | P Run/Wait | D Run/Wait/Cap | D KV% | 命中率% | 期末 Store(DSt) GiB | 淘汰 | PD 重复 KV(GiB) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in d["timeline"]:
        lines.append(
            f"| `{r['bucket']}` | {r['completed']} | {r['out_tok_s']:.1f} | {fmt_num(r['avg_in'])}/{fmt_num(r['avg_out'])} | "
            f"{fmt(r['ttft_mean_s'], '.1f')}/{fmt(r['ttft_p95_s'], '.1f')} | {fmt(r['tpot_mean_ms'], '.1f')} | "
            f"{fmt(r['reuse_turn_pct'], '.1f', '%')} | {fmt(r['p_run'], '.1f')}/{fmt(r['p_wait'], '.1f')} | "
            f"{fmt(r['d_run'], '.1f')}/{fmt(r['d_wait'], '.1f')}/{fmt(r['d_cap'], '.1f')} | "
            f"{fmt(r['d_kv_pct'], '.1f', '%')} | {fmt(r['hit_pct'], '.1f', '%')} | "
            f"{r['store_end_gib']:.0f}({r['d_store_end_gib']:.0f}) | {r['evictions']} | {r['pd_dup_gib']:.0f} |"
        )

    if d["snapshots"]:
        lines += [
            "",
            "### 里程碑快照（`snapshot_*s.json`）",
            "| 快照点 | 已完成 / 在途 / 失败 | 完工输出 tok/s | 流式输出 tok/s | TTFT 均 / P95 (s) | TPOT 均 / P95 (ms) | ITL 均 / P95 / P99 (ms) |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for k in sorted(d["snapshots"].keys(), key=lambda x: int(x.rstrip("s"))):
            so = d["snapshots"][k]
            m = so.get("metrics") or {}
            lines.append(
                f"| **`{k}`** | {m.get('requests_completed', 0):,} / {so.get('requests_inflight', 0)} / {so.get('requests_failed', 0)} | "
                f"{fmt(m.get('output_tokens_per_s'))} | **{fmt(m.get('stream_out_tok_s'))}** | "
                f"{fmt(m.get('ttft_mean_s'))} / {fmt(m.get('ttft_p95_s'))} | "
                f"{fmt(m.get('tpot_mean_ms'))} / {fmt(m.get('tpot_p95_ms'))} | "
                f"{fmt(m.get('itl_mean_ms'))} / {fmt(m.get('itl_p95_ms'))} / {fmt(m.get('itl_p99_ms'))} |"
            )

    # Section 8: Errors
    lines += [
        "",
        "---",
        "",
        f"## 八、失败请求明细（共 {len(d['errors'])} 条）",
    ]
    if not d["errors"]:
        lines.append("- 全程 **0 失败**。")
    else:
        lines += [
            "| 发生时刻（相对 `t0`） | Request ID | Root ID | 错误详情 |",
            "|---|---|---|---|",
        ]
        for e in d["errors"]:
            ts_s = time.strftime("%H:%M:%S", time.localtime(e["wall_time"])) if e.get("wall_time") else "-"
            rel_s = f"+{fmt_dur(e['rel_s'])}" if e.get("rel_s") is not None else "-"
            err_s = str(e.get("error", "")).replace("|", "\\|").replace("\n", " ")[:180]
            lines.append(f"| `{ts_s}` ({rel_s}) | `{e.get('request_id', '-')}` | `{e.get('root_id', '-')}` | `{err_s}` |")

    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description="Deep post-run analysis of P/D queueing, PD Main-KV duplication, Store eviction, and time-series trends")
    ap.add_argument("run", nargs="?", type=Path, default=None, help="Run directory (e.g. runs/B4P2D/agentx_r1_d7200_c128/perf/p1); defaults to latest")
    ap.add_argument("--scope", choices=("window", "total"), default="window", help="Primary analysis scope (default: window)")
    ap.add_argument("--bucket-min", type=float, default=15.0, help="Timeline bucket size in minutes (default: 15)")
    ap.add_argument("--out-dir", type=Path, default=None, help="If set, write deep-analysis.md, deep-analysis.json, and timeline-buckets.csv into this directory")
    ap.add_argument("--json", action="store_true", help="Print JSON to stdout instead of Markdown")
    args = ap.parse_args()

    res = analyze_run(args.run, scope=args.scope, bucket_min=args.bucket_min)
    md = render_markdown(res)

    if args.out_dir is not None:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        md_p = args.out_dir / f"deep-analysis-{args.scope}.md"
        js_p = args.out_dir / f"deep-analysis-{args.scope}.json"
        csv_p = args.out_dir / "timeline-buckets.csv"
        md_p.write_text(md, encoding="utf-8")
        js_p.write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if res["timeline"]:
            with csv_p.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(res["timeline"][0].keys()))
                w.writeheader()
                w.writerows(res["timeline"])
        print(f"Wrote: {md_p}")
        print(f"Wrote: {js_p}")
        print(f"Wrote: {csv_p}")
    elif args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        sys.stdout.write(md)


if __name__ == "__main__":
    main()
