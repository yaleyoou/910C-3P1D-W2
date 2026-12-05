#!/usr/bin/env python3
"""Hourly + non-drain overall (window) benchmark reporter & live monitor for 910C PD-offload runs.

Computes per-hour independent slices (0-1h, 1-2h, ...) and the strict non-drain
overall window [t0, t0 + duration] (or [t0, t0 + max_hours*3600] if stopped early):
  - Throughput & requests: output_tok_s, input_tok_s, qps, completed
  - Latency percentiles: TTFT (s), TPOT (ms), E2E (s) [mean, p50, p90, p95, p99]
  - P/D queueing & batch: P waiting, D total/capacity/non-capacity waiting, P/D running batch & slot util
  - Prefix cache hit rates: local HBM, external Mooncake Store, total
  - HBM & allocated DRAM utilization: P/D HBM mean %, P/D allocated DRAM mean %
  - Tag Hit (Scheme-1 logs/d-dram-hits.jsonl): DRAM hit %, decode-page hit %, token hit %,
    avg hit/decode pages, same-tag vs diff-tag continuation routing

Usage:
  # Live real-time hourly monitor (auto-tracks latest run, freezes hourly-1h/2h/3h snapshots):
  python3 tools/report_hourly.py --watch 30 --fetch-dlog

  # One-shot report on a completed run or a run stopped early at 2 hours:
  python3 tools/report_hourly.py runs/B4P2D_3T/agentx_... --max-hours 2 --fetch-dlog
"""
from __future__ import annotations

import argparse
import csv
import glob
import io
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_indexer_kv as idx_mod


MAIN_TO_IDX_BF16_RATIO = (78 * (512 + 64) * 2) / (21 * 128 * 2)
TIME_TOKEN_RE = re.compile(r"^(\d+(?:\.\d+)?)([hms]?)$")


def parse_time_sec(tok: str) -> float:
    m = TIME_TOKEN_RE.match(tok.strip().lower())
    if not m:
        raise ValueError(f"Invalid time offset {tok!r}; expected e.g. 0, 1h, 1.5h, 90m, 5400s")
    val = float(m.group(1))
    unit = m.group(2) or "h"
    if unit == "h":
        return val * 3600.0
    if unit == "m":
        return val * 60.0
    return val


def parse_windows(spec: str) -> list[tuple[str, float, float]]:
    out = []
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        if "-" not in item:
            raise ValueError(f"Invalid window {item!r}; expected start-end like 0-1h,1-1.5h")
        a_s, b_s = item.split("-", 1)
        a_sec = parse_time_sec(a_s)
        b_sec = parse_time_sec(b_s)
        if b_sec <= a_sec:
            raise ValueError(f"Window end must exceed start: {item!r}")
        out.append((item, a_sec, b_sec))
    if not out:
        raise ValueError("Empty --windows specification")
    return out


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            if not line.endswith("\n"):
                continue
            s = line.strip()
            if s:
                rows.append(json.loads(s))
    return rows


def atomic_write(dst: Path, text: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)


def resolve_perf_dir(arg: Path | None) -> Path:
    if arg is not None:
        if (arg / "params.json").is_file():
            return arg
        for cand in (arg / "perf/p1", arg / "p1"):
            if (cand / "params.json").is_file():
                return cand
        raise FileNotFoundError(f"Cannot locate params.json under {arg}")
    repo = Path(__file__).resolve().parent.parent
    cands = sorted(glob.glob(str(repo / "runs/*/*/*/p1")), key=os.path.getmtime)
    if not cands:
        raise FileNotFoundError(f"No runs/*/*/*/p1 found under {repo}")
    return Path(cands[-1])


def percentile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    return sorted_vals[min(len(sorted_vals) - 1, int((len(sorted_vals) - 1) * q))]


def dist_stats(vals: list[float]) -> dict:
    if not vals:
        return {"mean": None, "p50": None, "p90": None, "p95": None, "p99": None}
    s = sorted(vals)
    return {
        "mean": statistics.fmean(s),
        "p50": percentile(s, 0.50),
        "p90": percentile(s, 0.90),
        "p95": percentile(s, 0.95),
        "p99": percentile(s, 0.99),
    }


def weighted_mean(samples: list[dict], lo: float, hi: float, fn) -> float | None:
    area = 0.0
    covered = 0.0
    for x, y in zip(samples, samples[1:]):
        dt = min(hi, float(y["time"])) - max(lo, float(x["time"]))
        if dt <= 0:
            continue
        v = fn(x)
        if v is None:
            continue
        area += dt * float(v)
        covered += dt
    return (area / covered) if covered > 0 else None


def sample_at_or_before(samples: list[dict], ts: float) -> dict:
    chosen = samples[0]
    for s in samples:
        if float(s["time"]) <= ts:
            chosen = s
        else:
            break
    return chosen


def load_d_plans(pdir: Path, ds_roles: list[str], g: dict, fetch_dlog: bool, cache_fetched: bool = True) -> dict[str, dict]:
    repo = Path(__file__).resolve().parent.parent
    env = idx_mod.load_cluster_env(repo)
    cfg_path = None
    if env.get("MODEL_DIR") and (Path(env["MODEL_DIR"]) / "config.json").is_file():
        cfg_path = Path(env["MODEL_DIR"]) / "config.json"
    model_cfg = idx_mod.parse_model_config(cfg_path)
    d_dp = int(g["d_dp"])
    sparse_cfg = float(g["sparse"])

    plans: dict[str, dict] = {}
    parsed_fallback = None
    parts = pdir.parts
    run_filter = f"{parts[-4]}/{parts[-3]}/{parts[-2]}" if len(parts) >= 4 else None

    for dr in ds_roles:
        cache_name = "d-kv-summary.log" if dr == "D" else f"{dr.lower()}-kv-summary.log"
        cands = (
            [pdir / "d-kv-summary.log", pdir / "d-kv-plan.log", pdir.parent / "d/logs/d.log"]
            if dr == "D"
            else [pdir / cache_name, pdir.parent / f"{dr.lower()}/logs/d.log"]
        )
        txt = None
        src = None
        for c in cands:
            if c.is_file() and c.stat().st_size > 0:
                txt = c.read_text(encoding="utf-8", errors="ignore")
                src = str(c)
                break
        if txt is None and fetch_dlog:
            src, txt = idx_mod.read_remote_latest_dlog(repo, env, run_filter=run_filter, d_role=dr.lower())
            if cache_fetched and txt.strip():
                atomic_write(pdir / cache_name, txt)

        if txt is not None:
            an = idx_mod.analyze_text(txt, model_cfg)
            pl = an["plan"]
            keep_dev = bool(an["keep_device_kv_cache"])
            if pl and pl.get("host_gib", 0) > 0:
                host_dp = float(pl["host_gib"])
                dev_dp = float(pl["device_gib"])
                idx_dp = float(an["indexer_alloc_gib_per_dp"])
            else:
                host_dp = sparse_cfg
                idx_dp = host_dp / float(an.get("ratio") or MAIN_TO_IDX_BF16_RATIO)
                dev_dp = (host_dp + idx_dp) if keep_dev else idx_dp
            hbm_dp = dev_dp if keep_dev else idx_dp
            avail_hbm = float(an["avail_hbm_gib"]) if an["avail_hbm_gib"] is not None else None
            entry = {
                "source": src,
                "host_gib_per_dp": host_dp,
                "host_gib_node": host_dp * d_dp,
                "hbm_alloc_gib_per_dp": hbm_dp,
                "avail_hbm_gib_per_dp": avail_hbm,
                "keep_device_kv_cache": keep_dev,
            }
            plans[dr] = entry
            if parsed_fallback is None:
                parsed_fallback = entry

    for dr in ds_roles:
        if dr not in plans:
            if parsed_fallback is not None:
                plans[dr] = dict(parsed_fallback, source=f"shared({parsed_fallback['source']})")
            else:
                idx_dp = sparse_cfg / MAIN_TO_IDX_BF16_RATIO
                plans[dr] = {
                    "source": "params_only",
                    "host_gib_per_dp": sparse_cfg,
                    "host_gib_node": sparse_cfg * d_dp,
                    "hbm_alloc_gib_per_dp": idx_dp,
                    "avail_hbm_gib_per_dp": None,
                    "keep_device_kv_cache": False,
                }
    return plans


def format_bucket_label(idx: int, b_lo: float, b_hi: float, t0: float, bucket_min: float, partial: bool = False) -> str:
    s0 = b_lo - t0
    s1 = b_hi - t0
    suffix = " 进行中" if partial else ""
    if abs(bucket_min - 60.0) < 1e-6:
        h0 = s0 / 3600.0
        h1 = s1 / 3600.0
        h0_s = f"{int(round(h0))}" if abs(h0 - round(h0)) < 1e-3 else f"{h0:.1f}"
        h1_s = f"{int(round(h1))}" if abs(h1 - round(h1)) < 1e-3 else f"{h1:.1f}"
        return f"第{idx + 1}h ({h0_s}-{h1_s}h{suffix})"
    return f"{s0 / 60.0:.0f}-{s1 / 60.0:.0f}m{suffix}"


def fmt_hms(sec: float) -> str:
    s = int(max(0, round(sec)))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def compute_slice(
    label: str,
    t0: float,
    b_lo: float,
    b_hi: float,
    inclusive_lo: bool,
    all_done: list[dict],
    all_sends: list[dict],
    samples: list[dict],
    ps: list[str],
    ds_roles: list[str],
    p_total_slots: int,
    d_total_slots: int,
    p_dram_cap_gib: float,
    d_plans: dict[str, dict],
    d_store_cap_by_role: dict[str, float],
    hits: list[dict],
    tag_by_http: dict[str, str],
    parent_by_http: dict[str, str],
) -> dict:
    dur_s = max(1e-6, b_hi - b_lo)

    if inclusive_lo:
        sub_done = [r for r in all_done if b_lo <= float(r["end_unix"]) <= b_hi]
        sub_send = [e for e in all_sends if b_lo <= float(e["wall_time"]) <= b_hi]
        sub_hits = [h for h in hits if b_lo <= float(h["t"]) <= b_hi]
    else:
        sub_done = [r for r in all_done if b_lo < float(r["end_unix"]) <= b_hi]
        sub_send = [e for e in all_sends if b_lo < float(e["wall_time"]) <= b_hi]
        sub_hits = [h for h in hits if b_lo < float(h["t"]) <= b_hi]

    completed = len(sub_done)
    in_tokens = sum(int(r["usage"]["prompt_tokens"]) for r in sub_done)
    out_tokens = sum(int(r["usage"]["completion_tokens"]) for r in sub_done)

    ttfts = [float(r["ttft_s"]) for r in sub_done if r.get("ttft_s") is not None]
    tpots = [float(r["tpot_ms"]) for r in sub_done if r.get("tpot_ms") is not None]
    e2es = [float(r["latency_s"]) for r in sub_done if r.get("latency_s") is not None]

    # Queueing & Running Batch (time-weighted mean over [b_lo, b_hi])
    p_wait = weighted_mean(samples, b_lo, b_hi, lambda x: sum(float(x[p]["waiting"]) for p in ps))
    d_wait = weighted_mean(samples, b_lo, b_hi, lambda x: sum(float(x[dr]["waiting"]) for dr in ds_roles))
    d_cap = weighted_mean(samples, b_lo, b_hi, lambda x: sum(float(x[dr]["capacity"]) for dr in ds_roles))
    d_other = weighted_mean(
        samples, b_lo, b_hi,
        lambda x: sum(max(0.0, float(x[dr]["waiting"]) - float(x[dr]["capacity"])) for dr in ds_roles),
    )
    p_run = weighted_mean(samples, b_lo, b_hi, lambda x: sum(float(x[p]["running"]) for p in ps))
    d_run = weighted_mean(samples, b_lo, b_hi, lambda x: sum(float(x[dr]["running"]) for dr in ds_roles))

    # Prefix cache hit rates (telescoping endpoint delta at b_lo and b_hi)
    sb_lo = sample_at_or_before(samples, b_lo)
    sb_hi = sample_at_or_before(samples, b_hi)
    q_local = sum(max(0.0, float(sb_hi[p]["query"]) - float(sb_lo[p]["query"])) for p in ps)
    q_ext = sum(max(0.0, float(sb_hi[p].get("ext_query", 0.0)) - float(sb_lo[p].get("ext_query", 0.0))) for p in ps)
    loc_hit = sum(max(0.0, float(sb_hi[p]["local_hit"]) - float(sb_lo[p]["local_hit"])) for p in ps)
    ext_hit = sum(max(0.0, float(sb_hi[p]["ext_hit"]) - float(sb_lo[p]["ext_hit"])) for p in ps)
    q_tot = q_local if q_local > 0 else (
        q_ext if q_ext > 0 else float(sum(int(e.get("expected_prompt_tokens") if e.get("expected_prompt_tokens") is not None else (e.get("prompt_tokens") or 0)) for e in sub_send) or in_tokens)
    )
    hbm_hit_pct = min(100.0, 100.0 * loc_hit / q_tot) if q_tot > 0 else None
    mc_hit_pct = min(100.0, 100.0 * ext_hit / q_tot) if q_tot > 0 else None
    tot_hit_pct = min(100.0, 100.0 * (loc_hit + ext_hit) / q_tot) if q_tot > 0 else None

    # HBM mean utilization (%)
    p_hbm_pct = weighted_mean(
        samples, b_lo, b_hi,
        lambda x: 100.0 * sum(float(x[p]["kv_usage"]) for p in ps) / len(ps),
    )
    d_hbm_roles = [dr for dr in ds_roles if d_plans[dr]["avail_hbm_gib_per_dp"] is not None and d_plans[dr]["avail_hbm_gib_per_dp"] > 0]
    if d_hbm_roles:
        d_hbm_pct = weighted_mean(
            samples, b_lo, b_hi,
            lambda x: 100.0 * sum(
                (d_plans[dr]["hbm_alloc_gib_per_dp"] * float(x[dr]["kv_usage"])) / d_plans[dr]["avail_hbm_gib_per_dp"]
                for dr in d_hbm_roles
            ) / len(d_hbm_roles),
        )
    else:
        d_hbm_pct = None
    d_hbm_used_gib_dp = weighted_mean(
        samples, b_lo, b_hi,
        lambda x: sum(d_plans[dr]["hbm_alloc_gib_per_dp"] * float(x[dr]["kv_usage"]) for dr in ds_roles) / len(ds_roles),
    )

    # Allocated DRAM mean utilization (%)
    p_dram_used_gib = weighted_mean(
        samples, b_lo, b_hi,
        lambda x: sum(float(x["master"].get(p + "_segment_allocated_bytes", 0.0)) for p in ps),
    )
    p_dram_pct = (100.0 * p_dram_used_gib / p_dram_cap_gib) if (p_dram_used_gib is not None and p_dram_cap_gib > 0) else None

    d_dram_cap_gib = sum(d_plans[dr]["host_gib_node"] + d_store_cap_by_role[dr] for dr in ds_roles)
    d_dram_used_gib = weighted_mean(
        samples, b_lo, b_hi,
        lambda x: sum(
            d_plans[dr]["host_gib_node"] * float(x[dr]["kv_usage"]) + float(x["master"].get(dr + "_segment_allocated_bytes", 0.0))
            for dr in ds_roles
        ),
    )
    d_dram_pct = (100.0 * d_dram_used_gib / d_dram_cap_gib) if (d_dram_used_gib is not None and d_dram_cap_gib > 0) else None

    # Tag Hit (Scheme-1 per-tag DRAM & historical decode KV page hit)
    tag_hit = None
    if sub_hits:
        n_h = len(sub_hits)
        n_dh = sum(1 for r in sub_hits if int(r["local_hit_pages"]) > 0)
        n_dec = sum(1 for r in sub_hits if int(r["decode_hit_pages"]) > 0)
        t_ptok = sum(int(r["prompt_tokens"]) for r in sub_hits)
        t_htok = sum(int(r["local_hit_tokens"]) for r in sub_hits)
        t_hpg = sum(int(r["local_hit_pages"]) for r in sub_hits)
        t_dpg = sum(int(r["decode_hit_pages"]) for r in sub_hits)
        same_tag = same_dec = diff_tag = 0
        for r in sub_hits:
            hid = r["http"]
            if hid is not None and hid in parent_by_http:
                prev_t = tag_by_http.get(parent_by_http[hid])
                if prev_t is not None:
                    if prev_t == r["tag"]:
                        same_tag += 1
                        if int(r["decode_hit_pages"]) > 0:
                            same_dec += 1
                    else:
                        diff_tag += 1
        tag_hit = {
            "requests": n_h,
            "dram_hit_requests": n_dh,
            "dram_hit_req_pct": 100.0 * n_dh / n_h,
            "decode_hit_requests": n_dec,
            "decode_hit_req_pct": 100.0 * n_dec / n_h,
            "token_hit_pct": (100.0 * t_htok / t_ptok) if t_ptok > 0 else 0.0,
            "avg_hit_pages": t_hpg / n_h,
            "avg_decode_pages": t_dpg / n_h,
            "avg_decode_pages_when_hit": (t_dpg / n_dec) if n_dec > 0 else 0.0,
            "followup_same_tag": same_tag,
            "followup_same_tag_decode_hit": same_dec,
            "followup_diff_tag": diff_tag,
        }

    return {
        "label": label,
        "start_rel_s": round(b_lo - t0, 2),
        "end_rel_s": round(b_hi - t0, 2),
        "duration_s": round(dur_s, 2),
        "completed": completed,
        "output_tokens": out_tokens,
        "input_tokens": in_tokens,
        "output_tok_s": out_tokens / dur_s,
        "input_tok_s": in_tokens / dur_s,
        "qps": completed / dur_s,
        "ttft_s": dist_stats(ttfts),
        "tpot_ms": dist_stats(tpots),
        "e2e_s": dist_stats(e2es),
        "p_wait_mean": p_wait,
        "d_wait_mean": d_wait,
        "d_cap_wait_mean": d_cap,
        "d_other_wait_mean": d_other,
        "p_run_mean": p_run,
        "p_slot_util_pct": (100.0 * p_run / p_total_slots) if (p_run is not None and p_total_slots > 0) else None,
        "d_run_mean": d_run,
        "d_slot_util_pct": (100.0 * d_run / d_total_slots) if (d_run is not None and d_total_slots > 0) else None,
        "prefix_hbm_hit_pct": hbm_hit_pct,
        "prefix_mooncake_hit_pct": mc_hit_pct,
        "prefix_total_hit_pct": tot_hit_pct,
        "p_hbm_util_pct": p_hbm_pct,
        "d_hbm_util_pct": d_hbm_pct,
        "d_hbm_used_gib_per_dp": d_hbm_used_gib_dp,
        "p_dram_used_gib": p_dram_used_gib,
        "p_dram_cap_gib": p_dram_cap_gib,
        "p_dram_util_pct": p_dram_pct,
        "d_dram_used_gib": d_dram_used_gib,
        "d_dram_cap_gib": d_dram_cap_gib,
        "d_dram_util_pct": d_dram_pct,
        "tag_hit": tag_hit,
    }


def analyze_run_hourly(
    run_arg: Path | None,
    bucket_min: float = 60.0,
    fetch_dlog: bool = False,
    max_hours: float | None = None,
    full_hours_only: bool = False,
    windows: list[tuple[str, float, float]] | None = None,
    include_drain: bool = False,
    cache_fetched: bool = True,
) -> dict:
    pdir = resolve_perf_dir(run_arg)
    g = read_json(pdir / "params.json")
    before = read_json(pdir / "before.json")
    metrics = read_jsonl(pdir / "metrics.jsonl")
    after_p = pdir / "after.json"
    samples = [before] + metrics + ([read_json(after_p)] if after_p.is_file() else [])
    samples.sort(key=lambda s: float(s["time"]))

    ax_dir = pdir / "agentx-client"
    w2_dir = pdir / "finite-client"
    cdir = ax_dir if (ax_dir / "events.jsonl").is_file() else w2_dir
    ev_path = cdir / "events.jsonl"
    if not ev_path.is_file():
        raise FileNotFoundError(f"Missing events.jsonl under {pdir}")

    events = read_jsonl(ev_path)
    all_sends = [e for e in events if e["event"] == "send"]
    all_done = [e for e in events if e["event"] == "done"]
    if not all_sends:
        raise RuntimeError(f"No send events recorded yet in {ev_path}")

    parent_by_http: dict[str, str] = {}
    for e in all_sends:
        if "http_request_id" in e and "parent_http_request_id" in e:
            parent_by_http[e["http_request_id"]] = e["parent_http_request_id"]

    csum_p = cdir / "summary.json"
    csum = read_json(csum_p) if csum_p.is_file() else None
    is_finished = csum is not None

    if csum is not None:
        t0 = float(csum["first_send_unix"])
        deadline = float(csum.get("deadline_unix") or csum["last_done_unix"])
        hi_window = float(csum["last_done_unix"]) if include_drain else min(deadline, float(csum["last_done_unix"]))
        stream_out_window = (
            (csum.get("total_including_drain") if include_drain else csum.get("in_window")) or {}
        ).get("stream_out_tok_s")
    else:
        t0 = min(float(e["wall_time"]) for e in all_sends)
        dur_cfg = float(g.get("duration_s") or 0.0)
        last_obs = max(
            [float(samples[-1]["time"])]
            + [float(r["end_unix"]) for r in all_done if r.get("end_unix") is not None]
        )
        deadline = (t0 + dur_cfg) if dur_cfg > 0 else last_obs
        hi_window = min(deadline, last_obs)
        stream_out_window = None

    if max_hours is not None:
        cap_hi = t0 + float(max_hours) * 3600.0
        if cap_hi < hi_window:
            hi_window = cap_hi
            stream_out_window = None

    bucket_s = max(60.0, float(bucket_min) * 60.0)
    raw_span_s = max(1e-6, hi_window - t0)
    n_full = int((raw_span_s + 1e-3) // bucket_s)
    if full_hours_only and n_full >= 1:
        hi_window = t0 + n_full * bucket_s
        stream_out_window = None

    ps = [p for p in ("P1", "P2", "P3", "P4", "P5", "P6", "P7") if p in before]
    ds_roles = [d for d in ("D", "D2", "D3", "D4", "D5", "D6", "D7") if d in before]
    p_dp = int(g.get("p_dp", 1))
    d_dp = int(g.get("d_dp", 1))
    p_max_seqs = int(g.get("p_max_num_seqs", 20))
    d_max_seqs = int(g.get("d_max_num_seqs", 20))
    p_total_slots = len(ps) * p_dp * p_max_seqs
    d_total_slots = len(ds_roles) * d_dp * d_max_seqs

    d_plans = load_d_plans(pdir, ds_roles, g, fetch_dlog=fetch_dlog, cache_fetched=cache_fetched)
    p_dram_cap_gib = sum(float(before["master"].get(p + "_segment_total_capacity_bytes", 0.0)) for p in ps) or float(len(ps) * g["ps"])
    d_store_cap_by_role = {
        dr: float(before["master"].get(dr + "_segment_total_capacity_bytes", 0.0)) or float(g["ds"])
        for dr in ds_roles
    }

    hit_path = pdir / "logs/d-dram-hits.jsonl"
    hits = read_jsonl(hit_path) if hit_path.is_file() else []
    tag_by_http = {r["http"]: r["tag"] for r in hits if r.get("http") is not None}

    span_s = max(1e-6, hi_window - t0)
    n_full = int((span_s + 1e-3) // bucket_s)
    has_partial_tail = (span_s - n_full * bucket_s) >= 1.0

    hourly_rows = []
    full_hours_window = None
    if windows is not None:
        for w_lbl, a_sec, b_sec in windows:
            b_lo = t0 + a_sec
            if b_lo >= hi_window - 1e-3:
                continue
            b_hi = min(hi_window, t0 + b_sec)
            is_partial = (not is_finished) and (t0 + b_sec > hi_window + 1.0)
            lbl = f"{w_lbl} (进行中)" if is_partial else w_lbl
            row = compute_slice(
                label=lbl,
                t0=t0,
                b_lo=b_lo,
                b_hi=b_hi,
                inclusive_lo=(a_sec <= 1e-6),
                all_done=all_done,
                all_sends=all_sends,
                samples=samples,
                ps=ps,
                ds_roles=ds_roles,
                p_total_slots=p_total_slots,
                d_total_slots=d_total_slots,
                p_dram_cap_gib=p_dram_cap_gib,
                d_plans=d_plans,
                d_store_cap_by_role=d_store_cap_by_role,
                hits=hits,
                tag_by_http=tag_by_http,
                parent_by_http=parent_by_http,
            )
            hourly_rows.append(row)
    else:
        n_buckets = max(1, int(math.ceil((span_s - 1e-3) / bucket_s)))
        for bi in range(n_buckets):
            b_lo = t0 + bi * bucket_s
            b_hi = min(hi_window, t0 + (bi + 1) * bucket_s)
            if b_hi <= b_lo + 1e-3:
                continue
            is_partial = (not is_finished) and ((b_hi - b_lo) < bucket_s - 1.0)
            lbl = format_bucket_label(bi, b_lo, b_hi, t0, bucket_min, partial=is_partial)
            row = compute_slice(
                label=lbl,
                t0=t0,
                b_lo=b_lo,
                b_hi=b_hi,
                inclusive_lo=(bi == 0),
                all_done=all_done,
                all_sends=all_sends,
                samples=samples,
                ps=ps,
                ds_roles=ds_roles,
                p_total_slots=p_total_slots,
                d_total_slots=d_total_slots,
                p_dram_cap_gib=p_dram_cap_gib,
                d_plans=d_plans,
                d_store_cap_by_role=d_store_cap_by_role,
                hits=hits,
                tag_by_http=tag_by_http,
                parent_by_http=parent_by_http,
            )
            hourly_rows.append(row)

        if n_full >= 1 and has_partial_tail:
            full_hi = t0 + n_full * bucket_s
            fh_s = f"{n_full}h" if abs(bucket_min - 60.0) < 1e-6 else f"{int(round(n_full * bucket_min))}m"
            full_hours_window = compute_slice(
                label=f"整点累计 (0-{fh_s})",
                t0=t0,
                b_lo=t0,
                b_hi=full_hi,
                inclusive_lo=True,
                all_done=all_done,
                all_sends=all_sends,
                samples=samples,
                ps=ps,
                ds_roles=ds_roles,
                p_total_slots=p_total_slots,
                d_total_slots=d_total_slots,
                p_dram_cap_gib=p_dram_cap_gib,
                d_plans=d_plans,
                d_store_cap_by_role=d_store_cap_by_role,
                hits=hits,
                tag_by_http=tag_by_http,
                parent_by_http=parent_by_http,
            )

    win_h = span_s / 3600.0
    win_h_s = f"{int(round(win_h))}h" if abs(win_h - round(win_h)) < 1e-2 else f"{win_h:.2f}h"
    if include_drain and is_finished:
        ov_prefix = "全部数据(含排空)"
    elif windows is not None:
        ov_prefix = "全部数据"
    elif is_finished or max_hours is not None or full_hours_only:
        ov_prefix = "去排空整体"
    else:
        ov_prefix = "累计至今"
    overall = compute_slice(
        label=f"{ov_prefix} (0-{win_h_s})",
        t0=t0,
        b_lo=t0,
        b_hi=hi_window,
        inclusive_lo=True,
        all_done=all_done,
        all_sends=all_sends,
        samples=samples,
        ps=ps,
        ds_roles=ds_roles,
        p_total_slots=p_total_slots,
        d_total_slots=d_total_slots,
        p_dram_cap_gib=p_dram_cap_gib,
        d_plans=d_plans,
        d_store_cap_by_role=d_store_cap_by_role,
        hits=hits,
        tag_by_http=tag_by_http,
        parent_by_http=parent_by_http,
    )
    overall["stream_out_tok_s"] = stream_out_window

    return {
        "run_path": str(pdir),
        "case": g["case"],
        "status": "DONE" if is_finished else "IN_PROGRESS",
        "topology": f"{len(ps)}P(DP{p_dp}xTP{16 // p_dp})+{len(ds_roles)}D(DP{d_dp}xTP{16 // d_dp})",
        "p_total_slots": p_total_slots,
        "d_total_slots": d_total_slots,
        "p_dram_cap_gib": p_dram_cap_gib,
        "d_dram_cap_gib": sum(d_plans[dr]["host_gib_node"] + d_store_cap_by_role[dr] for dr in ds_roles),
        "d_avail_hbm_gib_per_dp": d_plans[ds_roles[0]]["avail_hbm_gib_per_dp"],
        "concurrency": g.get("concurrency"),
        "configured_duration_s": g.get("duration_s"),
        "window_s": round(span_s, 2),
        "completed_full_buckets": n_full,
        "bucket_min": bucket_min,
        "d_plans": d_plans,
        "hourly": hourly_rows,
        "full_hours_window": full_hours_window,
        "overall_window": overall,
    }


def summary_rows(rep: dict) -> list[dict]:
    rows = list(rep["hourly"])
    if rep.get("full_hours_window") is not None:
        rows.append(rep["full_hours_window"])
    rows.append(rep["overall_window"])
    return rows


def fnum(v, spec: str = ".2f", suffix: str = "") -> str:
    if v is None:
        return "-"
    return f"{v:{spec}}{suffix}"


def render_markdown(rep: dict, extra_notice: str = "") -> str:
    rows = summary_rows(rep)
    ov = rep["overall_window"]
    stream_note = (
        f"；整体流式输出吞吐 `{ov['stream_out_tok_s']:.2f} tok/s`"
        if ov.get("stream_out_tok_s") is not None
        else ""
    )
    d_hbm_ref = (
        f"D 可用 KV HBM `{rep['d_avail_hbm_gib_per_dp']:.2f} GiB/DP`"
        if rep["d_avail_hbm_gib_per_dp"] is not None
        else "D 未找到 `d-kv-summary.log`（D HBM% 显示为 `-`，可加 `--fetch-dlog`）"
    )
    dur_cfg = float(rep.get("configured_duration_s") or 0.0)
    el_str = f"{fmt_hms(rep['window_s'])}/{fmt_hms(dur_cfg)}" if dur_cfg > 0 else fmt_hms(rep["window_s"])
    lines = [
        f"# 分小时 & 去排空整体指标汇总：{rep['case']}（{rep['topology']}）",
        "",
        f"- **运行目录**：`{rep['run_path']}`（状态 `{rep['status']}`，已统计 `{el_str}` / `{rep['window_s']:.1f}s`，并发 `c={rep['concurrency']}`）",
        f"- **槽位与内存基线**：P 总槽位 `{rep['p_total_slots']}` / D 总槽位 `{rep['d_total_slots']}`；P 分配 DRAM `{rep['p_dram_cap_gib']:.0f} GiB` / D 分配 DRAM `{rep['d_dram_cap_gib']:.1f} GiB`；{d_hbm_ref}{stream_note}",
    ]
    if extra_notice:
        lines.append(f"- **实时状态**：{extra_notice}")
    lines += [
        "",
        "## 1. 吞吐与完成请求",
        "| 时段 | 完工请求 | 输出吞吐 (tok/s) | 输入吞吐 (tok/s) | QPS (req/s) |",
        "|---|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| {r['label']} | {r['completed']:,} | {fnum(r['output_tok_s'])} | {fnum(r['input_tok_s'])} | {fnum(r['qps'], '.3f')} |"
        )

    lines += [
        "",
        "## 2. TTFT 延迟分布 (s)",
        "| 时段 | Mean | P50 | P90 | P95 | P99 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        t = r["ttft_s"]
        lines.append(f"| {r['label']} | {fnum(t['mean'])} | {fnum(t['p50'])} | {fnum(t['p90'])} | {fnum(t['p95'])} | {fnum(t['p99'])} |")

    lines += [
        "",
        "## 3. TPOT 延迟分布 (ms)",
        "| 时段 | Mean | P50 | P90 | P95 | P99 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        t = r["tpot_ms"]
        lines.append(f"| {r['label']} | {fnum(t['mean'], '.1f')} | {fnum(t['p50'], '.1f')} | {fnum(t['p90'], '.1f')} | {fnum(t['p95'], '.1f')} | {fnum(t['p99'], '.1f')} |")

    lines += [
        "",
        "## 4. E2E 延迟分布 (s)",
        "| 时段 | Mean | P50 | P90 | P95 | P99 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        t = r["e2e_s"]
        lines.append(f"| {r['label']} | {fnum(t['mean'], '.1f')} | {fnum(t['p50'], '.1f')} | {fnum(t['p90'], '.1f')} | {fnum(t['p95'], '.1f')} | {fnum(t['p99'], '.1f')} |")

    lines += [
        "",
        "## 5. P / D 排队分解与 Running Batch",
        "| 时段 | P 均排队 | D 总排队 | D 容量等待 | D 非容量等待 | P 均 Batch (满载%) | D 均 Batch (满载%) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        pb = f"{fnum(r['p_run_mean'])} ({fnum(r['p_slot_util_pct'], '.1f', '%')})"
        db = f"{fnum(r['d_run_mean'])} ({fnum(r['d_slot_util_pct'], '.1f', '%')})"
        lines.append(
            f"| {r['label']} | {fnum(r['p_wait_mean'])} | {fnum(r['d_wait_mean'])} | {fnum(r['d_cap_wait_mean'])} | {fnum(r['d_other_wait_mean'])} | {pb} | {db} |"
        )

    lines += [
        "",
        "## 6. 前缀命中率与 HBM / 分配 DRAM 平均使用率",
        "| 时段 | HBM 命中 | Mooncake 命中 | 总前缀命中 | P HBM 均% | D HBM 均% | P DRAM 均% | D DRAM 均% |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| {r['label']} | {fnum(r['prefix_hbm_hit_pct'], '.2f', '%')} | {fnum(r['prefix_mooncake_hit_pct'], '.2f', '%')} | "
            f"{fnum(r['prefix_total_hit_pct'], '.2f', '%')} | {fnum(r['p_hbm_util_pct'], '.1f', '%')} | {fnum(r['d_hbm_util_pct'], '.1f', '%')} | "
            f"{fnum(r['p_dram_util_pct'], '.1f', '%')} | {fnum(r['d_dram_util_pct'], '.1f', '%')} |"
        )

    lines += [
        "",
        "## 7. Tag Hit（按 `host:dp` D 端 DRAM 与历史 Decode 页命中）",
        "| 时段 | 路由请求 | DRAM 命中率 | Decode 页命中率 | Token 命中率 | 均命中/Decode 页 | 同Tag续写(Dec命中)/跨Tag |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        th = r["tag_hit"]
        if th is None:
            lines.append(f"| {r['label']} | - | - | - | - | - | - |")
        else:
            lines.append(
                f"| {r['label']} | {th['requests']:,} | {th['dram_hit_req_pct']:.1f}% ({th['dram_hit_requests']}) | "
                f"{th['decode_hit_req_pct']:.1f}% ({th['decode_hit_requests']}) | {th['token_hit_pct']:.1f}% | "
                f"{th['avg_hit_pages']:.1f} / {th['avg_decode_pages']:.1f} | "
                f"{th['followup_same_tag']} ({th['followup_same_tag_decode_hit']}) / {th['followup_diff_tag']} |"
            )
    return "\n".join(lines) + "\n"


CSV_FIELDS = [
    "case", "topology", "label", "duration_s", "completed",
    "output_tok_s", "input_tok_s", "qps",
    "ttft_mean_s", "ttft_p50_s", "ttft_p90_s", "ttft_p95_s", "ttft_p99_s",
    "tpot_mean_ms", "tpot_p50_ms", "tpot_p90_ms", "tpot_p95_ms", "tpot_p99_ms",
    "e2e_mean_s", "e2e_p50_s", "e2e_p90_s", "e2e_p95_s", "e2e_p99_s",
    "p_wait_mean", "d_wait_mean", "d_cap_wait_mean", "d_other_wait_mean",
    "p_run_mean", "p_slot_util_pct", "d_run_mean", "d_slot_util_pct",
    "prefix_hbm_hit_pct", "prefix_mooncake_hit_pct", "prefix_total_hit_pct",
    "p_hbm_util_pct", "d_hbm_util_pct", "p_dram_util_pct", "d_dram_util_pct",
    "tag_requests", "tag_dram_hit_req_pct", "tag_decode_hit_req_pct",
    "tag_token_hit_pct", "tag_avg_hit_pages", "tag_avg_decode_pages",
    "tag_followup_same", "tag_followup_same_decode_hit", "tag_followup_diff",
]


def render_csv(rep: dict) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
    w.writeheader()
    for r in summary_rows(rep):
        th = r["tag_hit"] or {}
        w.writerow({
            "case": rep["case"],
            "topology": rep["topology"],
            "label": r["label"],
            "duration_s": r["duration_s"],
            "completed": r["completed"],
            "output_tok_s": round(r["output_tok_s"], 3),
            "input_tok_s": round(r["input_tok_s"], 3),
            "qps": round(r["qps"], 5),
            "ttft_mean_s": r["ttft_s"]["mean"],
            "ttft_p50_s": r["ttft_s"]["p50"],
            "ttft_p90_s": r["ttft_s"]["p90"],
            "ttft_p95_s": r["ttft_s"]["p95"],
            "ttft_p99_s": r["ttft_s"]["p99"],
            "tpot_mean_ms": r["tpot_ms"]["mean"],
            "tpot_p50_ms": r["tpot_ms"]["p50"],
            "tpot_p90_ms": r["tpot_ms"]["p90"],
            "tpot_p95_ms": r["tpot_ms"]["p95"],
            "tpot_p99_ms": r["tpot_ms"]["p99"],
            "e2e_mean_s": r["e2e_s"]["mean"],
            "e2e_p50_s": r["e2e_s"]["p50"],
            "e2e_p90_s": r["e2e_s"]["p90"],
            "e2e_p95_s": r["e2e_s"]["p95"],
            "e2e_p99_s": r["e2e_s"]["p99"],
            "p_wait_mean": r["p_wait_mean"],
            "d_wait_mean": r["d_wait_mean"],
            "d_cap_wait_mean": r["d_cap_wait_mean"],
            "d_other_wait_mean": r["d_other_wait_mean"],
            "p_run_mean": r["p_run_mean"],
            "p_slot_util_pct": r["p_slot_util_pct"],
            "d_run_mean": r["d_run_mean"],
            "d_slot_util_pct": r["d_slot_util_pct"],
            "prefix_hbm_hit_pct": r["prefix_hbm_hit_pct"],
            "prefix_mooncake_hit_pct": r["prefix_mooncake_hit_pct"],
            "prefix_total_hit_pct": r["prefix_total_hit_pct"],
            "p_hbm_util_pct": r["p_hbm_util_pct"],
            "d_hbm_util_pct": r["d_hbm_util_pct"],
            "p_dram_util_pct": r["p_dram_util_pct"],
            "d_dram_util_pct": r["d_dram_util_pct"],
            "tag_requests": th.get("requests"),
            "tag_dram_hit_req_pct": th.get("dram_hit_req_pct"),
            "tag_decode_hit_req_pct": th.get("decode_hit_req_pct"),
            "tag_token_hit_pct": th.get("token_hit_pct"),
            "tag_avg_hit_pages": th.get("avg_hit_pages"),
            "tag_avg_decode_pages": th.get("avg_decode_pages"),
            "tag_followup_same": th.get("followup_same_tag"),
            "tag_followup_same_decode_hit": th.get("followup_same_tag_decode_hit"),
            "tag_followup_diff": th.get("followup_diff_tag"),
        })
    return buf.getvalue()


def save_bundle(out_dir: Path, prefix: str, rep: dict) -> Path:
    md = render_markdown(rep)
    csv_txt = render_csv(rep)
    js_txt = json.dumps(rep, indent=2, ensure_ascii=False) + "\n"
    atomic_write(out_dir / f"{prefix}.md", md)
    atomic_write(out_dir / f"{prefix}.csv", csv_txt)
    atomic_write(out_dir / f"{prefix}.json", js_txt)
    return out_dir / f"{prefix}.md"


def watch_loop(target: Path | None, args: argparse.Namespace, parsed_windows: list[tuple[str, float, float]] | None) -> None:
    interval = max(5.0, float(args.watch))
    frozen_hours: dict[str, set[int]] = {}
    saw_in_progress: set[str] = set()
    last_rep: dict | None = None
    save_prefix = "window-report" if parsed_windows is not None else "hourly-report"
    try:
        while True:
            now_s = time.strftime("%Y-%m-%d %H:%M:%S")
            try:
                rep = analyze_run_hourly(
                    target,
                    bucket_min=args.bucket_min,
                    fetch_dlog=args.fetch_dlog,
                    max_hours=args.max_hours,
                    full_hours_only=args.full_hours_only,
                    windows=parsed_windows,
                    include_drain=args.include_drain,
                    cache_fetched=(not args.no_save),
                )
            except (FileNotFoundError, RuntimeError) as wait_msg:
                sys.stdout.write(f"\033[H\033[2J[{now_s}] 等待压测目录/首条请求就绪: {wait_msg}\n")
                sys.stdout.flush()
                time.sleep(interval)
                continue

            last_rep = rep
            rpath = rep["run_path"]
            if rep["status"] == "IN_PROGRESS":
                saw_in_progress.add(rpath)
            out_dir = args.out_dir if args.out_dir is not None else Path(rpath)
            saved_snaps = frozen_hours.setdefault(rpath, set())

            if not args.no_save:
                if parsed_windows is None and abs(args.bucket_min - 60.0) < 1e-6:
                    for h_idx in range(1, rep["completed_full_buckets"] + 1):
                        if h_idx not in saved_snaps:
                            snap_rep = analyze_run_hourly(
                                Path(rpath),
                                bucket_min=60.0,
                                fetch_dlog=False,
                                max_hours=float(h_idx),
                                cache_fetched=False,
                            )
                            save_bundle(out_dir, f"hourly-{h_idx}h", snap_rep)
                            saved_snaps.add(h_idx)
                save_bundle(out_dir, save_prefix, rep)

            snaps_str = (
                "已冻结整点快照: " + ", ".join(f"hourly-{k}h.md" for k in sorted(saved_snaps))
                if saved_snaps
                else (f"自定义窗口已实时写入 {save_prefix}.md" if parsed_windows is not None else "尚未满第 1 小时（满整点将自动冻结 hourly-1h/2h/...）")
            )
            idle_tag = " | 当前展示最近已结束跑次，等待新压测启动..." if (target is None and rep["status"] == "DONE" and rpath not in saw_in_progress) else ""
            notice = f"刷新于 {now_s}（每 {interval:g}s，Ctrl+C 退出并保存）| {snaps_str}{idle_tag}"
            sys.stdout.write("\033[H\033[2J" + render_markdown(rep, extra_notice=notice))
            sys.stdout.flush()
            if rep["status"] == "DONE" and (target is not None or rpath in saw_in_progress):
                sys.stderr.write(f"\n压测已完成，最终报表已保存至: {out_dir / f'{save_prefix}.md'}\n")
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        if last_rep is not None and not args.no_save:
            out_dir = args.out_dir if args.out_dir is not None else Path(last_rep["run_path"])
            p = save_bundle(out_dir, save_prefix, last_rep)
            sys.stderr.write(f"\n已退出实时监控，最新报表已保存: {p} (.csv, .json)\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="Hourly / custom-window + overall metrics reporter & live monitor")
    ap.add_argument("runs", nargs="*", type=Path, help="Run dir(s) (trial, perf, or perf/p1); defaults to latest")
    ap.add_argument("--bucket-min", type=float, default=60.0, help="Bucket width in minutes (default 60)")
    ap.add_argument("--windows", type=str, default=None, help="Custom slices, e.g. '0-1h,1h-1.5h' or '0-60m,60m-90m'")
    ap.add_argument("--max-hours", type=float, default=None, help="Cap analysis window at first H hours (e.g. --max-hours 1.5)")
    ap.add_argument("--full-hours-only", action="store_true", help="Drop trailing partial hour and compute overall over completed full hours only")
    ap.add_argument("--include-drain", action="store_true", help="Include post-deadline drain requests in overall window for completed runs")
    ap.add_argument("--watch", nargs="?", const=30.0, type=float, default=None, help="Live refresh every N seconds (default 30) and auto-save snapshots")
    ap.add_argument("--out-dir", type=Path, default=None, help="Output directory (default: each run's perf/p1)")
    ap.add_argument("--fetch-dlog", action="store_true", help="Fetch d.log via SSH once if local d-kv-summary.log is missing")
    ap.add_argument("--no-save", action="store_true", help="Print only, do not write report files")
    ap.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    args = ap.parse_args()

    parsed_windows = parse_windows(args.windows) if args.windows else None

    if args.watch is not None:
        target = args.runs[0] if args.runs else None
        watch_loop(target, args, parsed_windows)
        return

    targets = args.runs if args.runs else [None]
    base_prefix = "window-report" if parsed_windows is not None else "hourly-report"
    reports = []
    for t in targets:
        rep = analyze_run_hourly(
            t,
            bucket_min=args.bucket_min,
            fetch_dlog=args.fetch_dlog,
            max_hours=args.max_hours,
            full_hours_only=args.full_hours_only,
            windows=parsed_windows,
            include_drain=args.include_drain,
            cache_fetched=(not args.no_save),
        )
        reports.append(rep)
        if not args.no_save:
            out_dir = args.out_dir if args.out_dir is not None else Path(rep["run_path"])
            prefix = f"{base_prefix}_{rep['case']}_{Path(rep['run_path']).parts[-3]}" if (args.out_dir is not None and len(targets) > 1) else base_prefix
            saved_p = save_bundle(out_dir, prefix, rep)
            sys.stderr.write(f"Saved: {saved_p} (.csv, .json)\n")
        if not args.json:
            sys.stdout.write(render_markdown(rep))
            if len(targets) > 1:
                sys.stdout.write("\n---\n\n")
    if args.json:
        sys.stdout.write(json.dumps(reports[0] if len(reports) == 1 else reports, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
