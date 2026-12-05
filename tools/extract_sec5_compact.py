#!/usr/bin/env python3
"""Compact §5 plotting summary extractor for 910C-3P1D-W2 Baseline runs.

Outputs <=80-char terminal-copyable lines matching the cross-repo plotting contract
(META, CFG, THPT, QUE, DRAM, DUPB, TAG, TTFT_CDF_STEADY, TTFT_BY_LEN, HIT_5M)
using the exact same data sources and quantile indexing as tools/report_hourly.py.

Usage:
  python3 tools/extract_sec5_compact.py runs/B3P3D_3T/agentx_.../perf/p1 \
    --win 7200-9600 --fetch-dlog
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import report_hourly as rh

BLOCK_SIZE = 128
MAIN_BYTES_PER_TOK = 78 * (512 + 64) * 2  # 89,856 B/tok (BF16 Main MLA KV)
IDX_BYTES_PER_TOK = 21 * 256              # 5,376 B/tok (21 full Indexer K layers)
MC_MAIN_RATIO_DEFAULT = MAIN_BYTES_PER_TOK / (MAIN_BYTES_PER_TOK + IDX_BYTES_PER_TOK)  # 89856/95232 = 0.94354839
GIB = float(1 << 30)

CDF_QS = (
    0, 2, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70,
    75, 80, 82, 85, 88, 90, 92, 94, 95, 96, 97, 98, 99, 99.5, 100,
)
LEN_BUCKETS = (
    ("<32k", 0, 32768),
    ("32k-64k", 32768, 65536),
    ("64k-128k", 65536, 131072),
    ("128k-192k", 131072, 196608),
    (">=192k", 196608, 10**9),
)


def parse_win(spec: str, cap_s: float) -> tuple[float, float]:
    s = spec.strip().lower()
    if s.startswith("last"):
        span_s = float(s[4:].rstrip("s"))
        if span_s <= 0:
            raise ValueError(f"Invalid --win {spec!r}; span must be > 0")
        return max(0.0, cap_s - span_s), cap_s
    if "-" not in s:
        raise ValueError(f"Invalid --win {spec!r}; expected 'lo-hi' or 'last1800'")
    a_s, b_s = s.split("-", 1)
    lo_s = float(a_s.rstrip("s"))
    hi_s = float(b_s.rstrip("s"))
    if lo_s < 0 or hi_s <= lo_s:
        raise ValueError(f"Invalid --win bounds: {lo_s}-{hi_s}")
    return lo_s, hi_s


def q_val(sorted_vals: list[float], pct: float) -> float:
    idx = min(len(sorted_vals) - 1, int((len(sorted_vals) - 1) * (pct / 100.0)))
    return sorted_vals[idx]


def first_eviction_rel_min(samples: list[dict], t0: float) -> float | None:
    for s in samples:
        ev = s["master"].get("eviction")
        if not ev:
            continue
        if any(float(v) > 0.0 for v in ev.values()):
            return max(0.0, (float(s["time"]) - t0) / 60.0)
    return None


def integrate_overlap_slice(
    decode_reqs: list[tuple[float, float, int, int, int]],
    samples: list[dict],
    lo: float,
    hi: float,
    ds_roles: list[str],
    d_host_gib: dict[str, float],
    mc_main_ratio: float,
    mc_hit_frac: float,
) -> dict[str, float]:
    """Time-weighted Main-KV pool & overlap decomposition on [lo, hi]."""
    grid = [s for s in samples if lo <= float(s["time"]) <= hi]
    if len(grid) < 2:
        grid = [rh.sample_at_or_before(samples, lo), rh.sample_at_or_before(samples, hi)]
    tot_dt = 0.0
    a_st = a_dp = a_req_act = a_req_dup = a_donly = a_dup_up = a_dup_tight = 0.0
    active: list[tuple[float, float, int, int, int]] = []
    ptr = 0
    n_req = len(decode_reqs)

    for s_cur, s_nxt in zip(grid, grid[1:]):
        t_cur = float(s_cur["time"])
        t_nxt = float(s_nxt["time"])
        dt = min(hi, t_nxt) - max(lo, t_cur)
        if dt <= 0:
            continue
        t_mid = 0.5 * (max(lo, t_cur) + min(hi, t_nxt))
        while ptr < n_req and decode_reqs[ptr][0] <= t_mid:
            active.append(decode_reqs[ptr])
            ptr += 1
        active = [x for x in active if x[1] > t_mid]

        dup_toks = 0.0
        donly_toks = 0.0
        for d_start, e_t, dup_pt, tail_pt, ct in active:
            dup_toks += dup_pt
            frac = min(1.0, max(0.0, (t_mid - d_start) / max(1e-6, e_t - d_start)))
            donly_toks += tail_pt + frac * ct

        req_dup = dup_toks * MAIN_BYTES_PER_TOK / GIB
        req_donly = donly_toks * MAIN_BYTES_PER_TOK / GIB
        req_act = req_dup + req_donly

        st_gib = float(s_cur["master"]["allocated"]) * mc_main_ratio
        dp_gib = sum(float(s_cur[dr]["kv_usage"]) * d_host_gib[dr] for dr in ds_roles)

        dup_upper = min(st_gib, max(0.0, dp_gib - req_donly)) if st_gib > 0 else 0.0
        wait_d_gib = max(0.0, dp_gib - req_act)
        dup_tight = min(dup_upper, req_dup + wait_d_gib * mc_hit_frac) if st_gib > 0 else 0.0

        tot_dt += dt
        a_st += dt * st_gib
        a_dp += dt * dp_gib
        a_req_act += dt * req_act
        a_req_dup += dt * req_dup
        a_donly += dt * req_donly
        a_dup_up += dt * dup_upper
        a_dup_tight += dt * dup_tight

    if tot_dt <= 0:
        return {
            "st": 0.0, "dP": 0.0, "req_act": 0.0, "req_dup": 0.0,
            "donly": 0.0, "dup_upper": 0.0, "dup_tight": 0.0,
        }
    return {
        "st": a_st / tot_dt,
        "dP": a_dp / tot_dt,
        "req_act": a_req_act / tot_dt,
        "req_dup": a_req_dup / tot_dt,
        "donly": a_donly / tot_dt,
        "dup_upper": a_dup_up / tot_dt,
        "dup_tight": a_dup_tight / tot_dt,
    }


def prefix_hit_rates(
    samples: list[dict],
    ps: list[str],
    lo: float,
    hi: float,
    p_prefix_cache: int,
    send_prompt_toks: float,
) -> tuple[float | None, float | None]:
    sb_lo = rh.sample_at_or_before(samples, lo)
    sb_hi = rh.sample_at_or_before(samples, hi)
    if p_prefix_cache:
        q = sum(max(0.0, float(sb_hi[p]["query"]) - float(sb_lo[p]["query"])) for p in ps)
    else:
        q_ext = sum(max(0.0, float(sb_hi[p]["ext_query"]) - float(sb_lo[p]["ext_query"])) for p in ps)
        q = q_ext if q_ext > 0 else send_prompt_toks
    if q <= 0:
        return None, None
    loc = sum(max(0.0, float(sb_hi[p]["local_hit"]) - float(sb_lo[p]["local_hit"])) for p in ps)
    ext = sum(max(0.0, float(sb_hi[p]["ext_hit"]) - float(sb_lo[p]["ext_hit"])) for p in ps)
    return min(100.0, 100.0 * (loc + ext) / q), min(100.0, 100.0 * ext / q)


def check_reconciliation(events: list[dict], hits: list[dict]) -> tuple[int, int, int]:
    http_by_req: dict[str, str] = {}
    done_https: list[str] = []
    for e in events:
        et = e["event"]
        if et == "send" and "http_request_id" in e:
            http_by_req[e["request_id"]] = e["http_request_id"]
        elif et == "done" and e["request_id"] in http_by_req:
            done_https.append(http_by_req[e["request_id"]])
    counts = Counter(r["http"] for r in hits if r.get("http") is not None)
    missing = sum(1 for h in done_https if counts[h] == 0)
    dup = sum(1 for h in done_https if counts[h] > 1)
    return len(done_https), missing, dup


def main() -> None:
    ap = argparse.ArgumentParser(description="Emit <=80-char compact §5 plotting summary for Baseline runs")
    ap.add_argument("run", nargs="?", type=Path, default=None, help="Run dir (trial, perf, or perf/p1); defaults to latest")
    ap.add_argument("--win", type=str, default="last1800", help="Steady-state window: 'last1800' (default) or 'lo-hi' seconds (e.g. 7200-9600)")
    ap.add_argument("--max-min", type=int, default=180, help="Max minute cap for HIT_5M & 'last<N>' steady window (default 180)")
    ap.add_argument("--mc-main-ratio", type=float, default=MC_MAIN_RATIO_DEFAULT, help="Main-KV share of Mooncake bytes (verified 89856/95232 = 0.94354839 on 910C)")
    ap.add_argument("--fetch-dlog", action="store_true", help="Fetch d.log via SSH if d-kv-summary.log is missing")
    args = ap.parse_args()

    if not (0.5 <= args.mc_main_ratio <= 1.0):
        raise SystemExit(f"--mc-main-ratio must be in [0.5, 1.0], got {args.mc_main_ratio}")

    pdir = rh.resolve_perf_dir(args.run)
    g = rh.read_json(pdir / "params.json")
    before = rh.read_json(pdir / "before.json")
    metrics = rh.read_jsonl(pdir / "metrics.jsonl")
    after_p = pdir / "after.json"
    samples = [before] + metrics + ([rh.read_json(after_p)] if after_p.is_file() else [])
    samples.sort(key=lambda s: float(s["time"]))

    cdir = pdir / "agentx-client"
    events = rh.read_jsonl(cdir / "events.jsonl")
    sends = [e for e in events if e["event"] == "send"]
    dones = [e for e in events if e["event"] == "done"]
    errs = [e for e in events if e["event"] == "error"]
    null_ttft = [e for e in dones if e.get("ttft_s") is None]
    if not sends:
        raise RuntimeError(f"No send events in {cdir / 'events.jsonl'}")

    csum_p = cdir / "summary.json"
    csum = rh.read_json(csum_p) if csum_p.is_file() else None
    status = "DONE" if csum is not None else "RUN"
    t0 = float(csum["first_send_unix"]) if csum else min(float(e["wall_time"]) for e in sends)
    last_obs = (
        min(float(csum["deadline_unix"]), float(csum["last_done_unix"]))
        if csum
        else max([float(samples[-1]["time"])] + [float(r["end_unix"]) for r in dones])
    )
    elapsed_s = max(1.0, last_obs - t0)

    cap_s = min(elapsed_s, float(args.max_min) * 60.0)
    win_lo_rel, win_hi_rel = parse_win(args.win, cap_s)
    win_hi_rel = min(win_hi_rel, elapsed_s)
    if win_hi_rel <= win_lo_rel:
        raise SystemExit(f"Steady window {args.win} exceeds elapsed {elapsed_s:.1f}s; pass --win <lo>-<hi>")
    w_lo = t0 + win_lo_rel
    w_hi = t0 + win_hi_rel
    w_dur = w_hi - w_lo

    ps = [p for p in ("P1", "P2", "P3", "P4", "P5", "P6", "P7") if p in before]
    ds_roles = [d for d in ("D", "D2", "D3", "D4", "D5", "D6", "D7") if d in before]
    d_plans = rh.load_d_plans(pdir, ds_roles, g, fetch_dlog=args.fetch_dlog, cache_fetched=False)
    d_host_gib = {dr: float(d_plans[dr]["host_gib_node"]) for dr in ds_roles}
    p_cap_gib = sum(float(before["master"][p + "_segment_total_capacity_bytes"]) for p in ps)
    d_cap_gib = sum(d_host_gib[dr] for dr in ds_roles)
    bud_m = p_cap_gib * args.mc_main_ratio + d_cap_gib

    hits_path = pdir / "logs/d-dram-hits.jsonl"
    hits = rh.read_jsonl(hits_path) if hits_path.is_file() else []
    rec_done, rec_miss, rec_dup = check_reconciliation(events, hits) if hits else (len(dones), -1, -1)

    # Pre-build decode intervals for overlap integration (sorted by decode_start)
    decode_reqs: list[tuple[float, float, int, int, int]] = []
    for r in dones:
        s_t = float(r["start_unix"])
        e_t = float(r["end_unix"])
        ttft = r.get("ttft_s")
        d_start = (s_t + float(ttft)) if ttft is not None else s_t
        if d_start > e_t:
            d_start = s_t
        pt = int(r["usage"]["prompt_tokens"])
        ct = int(r["usage"]["completion_tokens"])
        dup_pt = (pt // BLOCK_SIZE) * BLOCK_SIZE
        decode_reqs.append((d_start, e_t, dup_pt, pt - dup_pt, ct))
    decode_reqs.sort(key=lambda x: x[0])

    # Steady-state window stats
    w_done = [r for r in dones if w_lo < float(r["end_unix"]) <= w_hi]
    if not w_done:
        raise RuntimeError(f"No completed requests in steady window {win_lo_rel:.0f}-{win_hi_rel:.0f}s")
    out_toks = sum(int(r["usage"]["completion_tokens"]) for r in w_done)
    in_toks = sum(int(r["usage"]["prompt_tokens"]) for r in w_done)
    ttfts = sorted(float(r["ttft_s"]) for r in w_done if r.get("ttft_s") is not None)
    tpots = [float(r["tpot_ms"]) for r in w_done if r.get("tpot_ms") is not None]
    mean_t = statistics.fmean(ttfts) if ttfts else 0.0
    mean_tpot = statistics.fmean(tpots) if tpots else 0.0

    p_apc = int(g["p_prefix_cache"])
    w_send_toks = float(sum(
        int(e["expected_prompt_tokens"] if "expected_prompt_tokens" in e else e["prompt_tokens"]) for e in sends
        if (w_lo <= float(e["wall_time"]) <= w_hi if win_lo_rel == 0.0 else w_lo < float(e["wall_time"]) <= w_hi)
    ))
    hit_tot, hit_ext = prefix_hit_rates(samples, ps, w_lo, w_hi, p_apc, w_send_toks)
    hit_tot_s = f"{hit_tot:.2f}" if hit_tot is not None else "-"
    mc_hit_frac = (hit_ext / 100.0) if hit_ext is not None else 0.0

    p_wait = rh.weighted_mean(samples, w_lo, w_hi, lambda x: sum(float(x[p]["waiting"]) for p in ps)) or 0.0
    d_wait = rh.weighted_mean(samples, w_lo, w_hi, lambda x: sum(float(x[dr]["waiting"]) for dr in ds_roles)) or 0.0
    d_cap = rh.weighted_mean(samples, w_lo, w_hi, lambda x: sum(float(x[dr]["capacity"]) for dr in ds_roles)) or 0.0
    p_run = rh.weighted_mean(samples, w_lo, w_hi, lambda x: sum(float(x[p]["running"]) for p in ps)) or 0.0
    d_run = rh.weighted_mean(samples, w_lo, w_hi, lambda x: sum(float(x[dr]["running"]) for dr in ds_roles)) or 0.0
    d_noncap = max(0.0, d_wait - d_cap)
    handoff = max(0.0, d_noncap - p_wait - p_run)
    tot_q = p_wait + d_cap + handoff

    ov = integrate_overlap_slice(
        decode_reqs, samples, w_lo, w_hi, ds_roles, d_host_gib, args.mc_main_ratio, mc_hit_frac,
    )
    st_g = ov["st"]
    dp_g = ov["dP"]
    dup_m = ov["dup_upper"]
    uni_m = st_g + dp_g - dup_m
    d_dup_pct = (100.0 * dup_m / dp_g) if dp_g > 0 else 0.0
    occ_dup_pct = (100.0 * dup_m / (st_g + dp_g)) if (st_g + dp_g) > 0 else 0.0
    r_dup_pct = (100.0 * ov["req_dup"] / ov["req_act"]) if ov["req_act"] > 0 else 0.0

    wl_dup = sum((int(r["usage"]["prompt_tokens"]) // BLOCK_SIZE) * BLOCK_SIZE for r in w_done)
    wl_tot = sum(int(r["usage"]["prompt_tokens"]) + int(r["usage"]["completion_tokens"]) for r in w_done)
    wl_pct = (100.0 * wl_dup / wl_tot) if wl_tot > 0 else 0.0

    # Steady-state Tag Hit (d-dram-hits.jsonl)
    w_hits = [h for h in hits if w_lo < float(h["t"]) <= w_hi]
    if w_hits:
        t_req = len(w_hits)
        t_dhit = 100.0 * sum(1 for h in w_hits if int(h["local_hit_pages"]) > 0) / t_req
        t_ptok = sum(int(h["prompt_tokens"]) for h in w_hits)
        t_htok = sum(int(h["local_hit_tokens"]) for h in w_hits)
        t_tok_pct = (100.0 * t_htok / t_ptok) if t_ptok > 0 else 0.0
        t_avg_tok = t_htok / t_req
    else:
        t_req, t_dhit, t_tok_pct, t_avg_tok = 0, 0.0, 0.0, 0.0

    fev = first_eviction_rel_min(samples, t0)
    fev_s = f"{fev:.1f}m" if fev is not None else "none"
    wm = g.get("d_watermark", "-")
    w_null_t = sum(1 for r in w_done if r.get("ttft_s") is None)
    if w_null_t > 0:
        sys.stderr.write(f"WARNING: {w_null_t} done records with ttft_s=None in steady window!\n")

    lines: list[str] = []
    lines.append(
        f"META: mode=baseline run={g['case']} st={status} el={elapsed_s:.0f}s "
        f"win={win_lo_rel:.0f}-{win_hi_rel:.0f} n={len(w_done)} fev={fev_s}"
    )
    lines.append(
        f"CFG : wm={wm} apc={p_apc} c={g.get('concurrency')} "
        f"err={len(errs)} nullT={len(null_ttft)}({w_null_t}w) rec={rec_done}/{rec_miss}m/{rec_dup}d"
    )
    lines.append(
        f"THPT: out={out_toks/w_dur:.2f} in={in_toks/w_dur:.1f} "
        f"hit={hit_tot_s}% meanT={mean_t:.2f}s tpot={mean_tpot:.1f}ms"
    )
    lines.append(
        f"QUE : p_wait={p_wait:.1f} d_cap={d_cap:.1f} handoff={handoff:.1f} "
        f"totQ={tot_q:.1f} | p_run={p_run:.1f} d_run={d_run:.1f}"
    )
    lines.append(
        f"DRAM: budM={bud_m:.1f} uniM={uni_m:.1f} dupM={dup_m:.1f} "
        f"st={st_g:.1f} dP={dp_g:.1f}"
    )
    lines.append(
        f"DUP%: dDup={d_dup_pct:.1f}% occDup={occ_dup_pct:.1f}% "
        f"rDup={r_dup_pct:.1f}% wl={wl_pct:.1f}%"
    )
    lines.append(
        f"DUPB: actDup={ov['req_dup']:.1f} tightDup={ov['dup_tight']:.1f} "
        f"upperDup={dup_m:.1f} donly={ov['donly']:.1f} mcR={args.mc_main_ratio:.5f}"
    )
    lines.append(
        f"TAG : req={t_req} dramHit={t_dhit:.1f}% tokHit={t_tok_pct:.1f}% "
        f"avgTok={t_avg_tok:.0f}"
    )

    lines.append("TTFT_CDF_STEADY:")
    pairs = [f"{q:g}={q_val(ttfts, q):.2f}" for q in CDF_QS]
    cur = "  "
    for item in pairs:
        add = (" " if cur.strip() else "") + item
        if len(cur) + len(add) > 78:
            lines.append(cur)
            cur = "  " + item
        else:
            cur += add
    if cur.strip():
        lines.append(cur)

    lines.append("TTFT_BY_LEN:")
    for lbl, b_lo, b_hi in LEN_BUCKETS:
        vals = sorted(
            float(r["ttft_s"]) for r in w_done
            if r.get("ttft_s") is not None and b_lo <= int(r["usage"]["prompt_tokens"]) < b_hi
        )
        if not vals:
            lines.append(f"  {lbl:<9} n=0 p50=- p95=- p99=- mean=-")
        else:
            lines.append(
                f"  {lbl:<9} n={len(vals):<4d} p50={q_val(vals, 50):.1f} "
                f"p95={q_val(vals, 95):.1f} p99={q_val(vals, 99):.1f} "
                f"mean={statistics.fmean(vals):.1f}"
            )

    lines.append("HIT_5M: min : hit% / outTps / meanT / stG / dG / dupG / dTok%")
    max_s = cap_s
    b_idx = 0
    while b_idx * 300.0 < max_s - 1.0:
        b_lo = t0 + b_idx * 300.0
        b_hi = min(t0 + (b_idx + 1) * 300.0, t0 + max_s)
        dur = b_hi - b_lo
        if dur < 60.0:
            break
        mid_m = ((b_lo + b_hi) * 0.5 - t0) / 60.0
        b_done = [r for r in dones if b_lo < float(r["end_unix"]) <= b_hi]
        b_send_toks = float(sum(
            int(e["expected_prompt_tokens"] if "expected_prompt_tokens" in e else e["prompt_tokens"]) for e in sends
            if (b_lo <= float(e["wall_time"]) <= b_hi if b_idx == 0 else b_lo < float(e["wall_time"]) <= b_hi)
        ))
        b_ht, b_he = prefix_hit_rates(samples, ps, b_lo, b_hi, p_apc, b_send_toks)
        b_out_tps = sum(int(r["usage"]["completion_tokens"]) for r in b_done) / dur
        b_ttfts = [float(r["ttft_s"]) for r in b_done if r.get("ttft_s") is not None]
        b_mean_t = statistics.fmean(b_ttfts) if b_ttfts else None
        b_ov = integrate_overlap_slice(
            decode_reqs, samples, b_lo, b_hi, ds_roles, d_host_gib,
            args.mc_main_ratio, (b_he / 100.0) if b_he is not None else 0.0,
        )
        b_hits = [h for h in hits if b_lo < float(h["t"]) <= b_hi]
        b_pt = sum(int(h["prompt_tokens"]) for h in b_hits)
        b_dtok = (100.0 * sum(int(h["local_hit_tokens"]) for h in b_hits) / b_pt) if b_pt > 0 else None
        h_s = f"{b_ht:5.1f}" if b_ht is not None else "    -"
        t_s = f"{b_mean_t:5.1f}" if b_mean_t is not None else "    -"
        d_s = f"{b_dtok:5.1f}" if b_dtok is not None else "    -"
        lines.append(
            f"  {mid_m:5.1f} : {h_s}% / {b_out_tps:6.1f} / {t_s} / "
            f"{b_ov['st']:6.1f} / {b_ov['dP']:6.1f} / {b_ov['dup_upper']:6.1f} / {d_s}%"
        )
        b_idx += 1

    out_text = "\n".join(lines) + "\n"
    sys.stdout.write(out_text)


if __name__ == "__main__":
    main()
