#!/usr/bin/env python3
"""Zero-delay time-boxed replay of AgentX (semianalysisai/cc-traces-weka-062126-256k).

Preserves each root session tree's sequential turn dependencies and parallel
subagent batches while ignoring original tool-call / think delays.
Reconstructs exact-length deterministic token-ID prompts from 64-token hash_ids.

Optional closed-loop Preserved-Thinking mode (--reuse-decoded-tokens):
Captures the exact token IDs decoded by D in Turn t (via vLLM's
`return_token_ids: true`, with automatic fallback to a local tokenizer if
unsupported) and splices them verbatim into Turn t+1's prompt prefix so multi-turn
prompts stay bit-exact with D's decoded KV cache.
"""
from __future__ import annotations

import argparse
from array import array
import asyncio
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import statistics
import time
import uuid

import aiohttp


@lru_cache(maxsize=32768)
def token_block(epoch: int, root_idx: int, hash_id: int) -> tuple[int, ...]:
    """Deterministic 64-token block IDs in [1000, 60999], avoiding GLM-5 special IDs."""
    key = ((epoch * 10000 + root_idx) << 32) | hash_id
    prefix = []
    for _ in range(3):
        prefix.append(1000 + key % 60000)
        key //= 60000
    raw = hashlib.shake_256(f'agentx-v1:{epoch}:{root_idx}:{hash_id}'.encode()).digest(122)
    rest = [1000 + int.from_bytes(raw[i:i + 2], 'little') % 60000 for i in range(0, 122, 2)]
    return tuple(prefix + rest)


def compute_target_out(
    leaf: dict,
    out_scale: float = 1.0,
    extra_think_tokens: int = 0,
    out_min: int = 0,
    out_max: int = 0,
) -> int:
    raw_out = int(leaf.get('out', 0))
    if raw_out <= 0:
        return 1
    scaled = int(round(raw_out * out_scale)) + int(extra_think_tokens)
    if out_min > 0:
        scaled = max(out_min, scaled)
    if out_max > 0:
        scaled = min(out_max, scaled)
    return max(1, scaled)


def build_prompt_ids(
    epoch: int,
    root_idx: int,
    leaf: dict,
    max_model_len: int,
    out_scale: float = 1.0,
    extra_think_tokens: int = 0,
    out_min: int = 0,
    out_max: int = 0,
    max_seq_tokens: int = 0,
) -> tuple[list[int], int]:
    seq_limit = min(max_model_len, max_seq_tokens) if max_seq_tokens > 0 else max_model_len
    n_in = int(leaf['in'])
    n_out = compute_target_out(leaf, out_scale, extra_think_tokens, out_min, out_max)
    if n_in >= seq_limit:
        n_in = seq_limit - 1
    if n_in + n_out > seq_limit:
        n_out = max(1, seq_limit - n_in)
    hashes = leaf['hash_ids']
    ids = [tok for h in hashes for tok in token_block(epoch, root_idx, int(h))]
    if len(ids) < n_in:
        raise ValueError(f'hash_ids ({len(hashes)} blocks) shorter than in={n_in}')
    return ids[:n_in], n_out


@dataclass(slots=True)
class Lineage:
    """Compact per-branch state for closed-loop decoded-token splicing."""
    hash_ids: tuple[int, ...]
    orig_in: int
    block_pos: array  # array('I'), len == len(hash_ids) + 1
    prompt_ids: array  # array('I'), exact sent prompt IDs
    gen_ids: array     # array('I'), exact decoded token IDs from D
    http_request_id: str = ''


def _lcp_len(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _token_lcp_len(
    epoch: int,
    root_idx: int,
    hashes_a: tuple[int, ...],
    len_a: int,
    hashes_b: tuple[int, ...],
    len_b: int,
) -> tuple[int, int]:
    """Return (block_lcp, exact_token_lcp) between two raw hash-synthesized prompts."""
    b_lcp = _lcp_len(hashes_a, hashes_b)
    lim = min(len_a, len_b)
    tok_lcp = min(b_lcp * 64, lim)
    if tok_lcp == b_lcp * 64 and tok_lcp < lim and b_lcp < len(hashes_a) and b_lcp < len(hashes_b):
        blk_a = token_block(epoch, root_idx, hashes_a[b_lcp])
        blk_b = token_block(epoch, root_idx, hashes_b[b_lcp])
        rem = min(64, lim - tok_lcp)
        j = 0
        while j < rem and blk_a[j] == blk_b[j]:
            j += 1
        tok_lcp += j
    return b_lcp, tok_lcp


def build_closed_loop_prompt(
    epoch: int,
    root_idx: int,
    leaf: dict,
    max_model_len: int,
    lineages: list[Lineage],
    reuse_policy: str = 'preserve',
    out_scale: float = 1.0,
    extra_think_tokens: int = 0,
    out_min: int = 0,
    out_max: int = 0,
    max_seq_tokens: int = 0,
) -> tuple[list[int], int, tuple[int, ...], array, int, int, int, str]:
    """Build prompt_ids splicing exact ancestor prompt + decoded tokens when prefix matches.

    Policies:
      - spec: Exact unified Preserved-Thinking benchmark contract:
          When H_shared == len(P_raw_t), Prompt_{t+1} = (Prompt_t + Y_t) + DeltaU_{t+1}
          where DeltaU_{t+1} = P_raw_{t+1}[H_shared:] (or last 64 tokens if empty).
          Enforces MAX_SEQ_TOKENS guardrail by trimming tail DeltaU_{t+1} first, then
          falling back to P_raw_{t+1}. Context rewind (H_shared < len(P_raw_t)) uses P_raw_{t+1}.
      - preserve / fit: Legacy splicing policies.

    Returns:
        (prompt_ids, target_out, hashes, block_pos, best_idx, best_lcp, reused_decoded, match_kind)
    """
    seq_limit = min(max_model_len, max_seq_tokens) if max_seq_tokens > 0 else max_model_len
    raw_in = int(leaf['in'])
    target_out = compute_target_out(leaf, out_scale, extra_think_tokens, out_min, out_max)
    max_in = max(1, seq_limit - 1)
    hashes = tuple(int(h) for h in leaf['hash_ids'])
    synth_ids = [tok for h in hashes for tok in token_block(epoch, root_idx, h)]
    if len(synth_ids) < min(raw_in, max_in):
        raise ValueError(f'hash_ids ({len(hashes)} blocks) shorter than in={raw_in}')
    raw_in = min(raw_in, len(synth_ids))

    if reuse_policy == 'spec':
        raw_seq = synth_ids[:raw_in]
        best_idx = -1
        best_b_lcp = 0
        best_h_shared = 0
        best_full = False
        for idx, lin in enumerate(lineages):
            b_lcp, h_shared = _token_lcp_len(epoch, root_idx, hashes, raw_in, lin.hash_ids, lin.orig_in)
            if h_shared <= 0:
                continue
            is_full = (h_shared == lin.orig_in)
            # Prefer full continuation (H_shared == len(P_raw_t)), then longest H_shared, then newest
            if (is_full, h_shared, idx) > (best_full, best_h_shared, best_idx):
                best_full = is_full
                best_h_shared = h_shared
                best_b_lcp = b_lcp
                best_idx = idx

        max_prompt_len = max(1, seq_limit - target_out)
        if best_idx >= 0 and best_full:
            anc = lineages[best_idx]
            s_t = list(anc.prompt_ids) + list(anc.gen_ids)
            delta_u = raw_seq[best_h_shared:]
            if not delta_u:
                delta_u = raw_seq[max(0, len(raw_seq) - 64):]
            if len(s_t) + len(delta_u) <= max_prompt_len:
                prompt_ids = s_t + delta_u
                reused_decoded = len(anc.gen_ids)
                match_kind = 'spec_append'
            elif len(s_t) <= max_prompt_len:
                room = max_prompt_len - len(s_t)
                prompt_ids = s_t + delta_u[:room]
                reused_decoded = len(anc.gen_ids)
                match_kind = 'spec_trim_delta'
            else:
                prompt_ids = raw_seq[:min(raw_in, max_prompt_len)]
                reused_decoded = 0
                match_kind = 'spec_guard_fallback'
        else:
            prompt_ids = raw_seq[:min(raw_in, max_prompt_len)]
            reused_decoded = 0
            match_kind = 'fresh' if best_idx < 0 else 'spec_rewind'

        if len(prompt_ids) + target_out > seq_limit:
            target_out = max(1, seq_limit - len(prompt_ids))
        bp = array('I', (min(b * 64, len(prompt_ids)) for b in range(len(hashes) + 1)))
        return prompt_ids, target_out, hashes, bp, best_idx, best_b_lcp, reused_decoded, match_kind

    best_idx = -1
    best_lcp = 0
    for idx, lin in enumerate(lineages):
        lcp = _lcp_len(hashes, lin.hash_ids)
        # Prefer longest match; tie-break toward more recent lineage
        if lcp > best_lcp or (lcp > 0 and lcp == best_lcp):
            best_lcp = lcp
            best_idx = idx

    if best_idx < 0:
        n_in = min(raw_in, max_in)
        prompt_ids = synth_ids[:n_in]
        bp = array('I', (min(b * 64, n_in) for b in range(len(hashes) + 1)))
        reused_decoded = 0
        match_kind = 'fresh'
    else:
        anc = lineages[best_idx]
        anc_full_blocks = anc.orig_in // 64
        orig_delta = raw_in - anc.orig_in
        is_full_cont = (
            best_lcp >= anc_full_blocks
            and raw_in >= anc.orig_in
            and (anc.orig_in % 64 == 0 or best_lcp == len(anc.hash_ids) or orig_delta > 0)
        )

        if is_full_cont:
            p_act_in = len(anc.prompt_ids)
            prefix_ids = list(anc.prompt_ids[:max_in])
            p_act_in = len(prefix_ids)
            room = max(0, max_in - p_act_in)
            anc_gen = list(anc.gen_ids)

            if orig_delta <= 0:
                prompt_ids = prefix_ids
                reused_decoded = 0
                match_kind = 'same_in_retry'
            elif not anc_gen:
                synth_use = min(orig_delta, room)
                prompt_ids = prefix_ids + synth_ids[anc.orig_in:anc.orig_in + synth_use]
                reused_decoded = 0
                match_kind = 'no_gen_ids'
            elif orig_delta >= len(anc_gen):
                use_gen = min(len(anc_gen), room)
                tail_need = orig_delta - len(anc_gen)
                tail_use = min(tail_need, max(0, room - use_gen))
                tail_start = anc.orig_in + len(anc_gen)
                prompt_ids = (
                    prefix_ids
                    + anc_gen[:use_gen]
                    + synth_ids[tail_start:tail_start + tail_use]
                )
                reused_decoded = use_gen
                match_kind = 'fit_reuse'
            elif reuse_policy == 'preserve':
                # Original trace had stripped thinking (delta_in < p_out) or out_scale > 1.0:
                # preserve all decoded tokens + realistic tool-result tail from trace delta.
                tail_need = max(1, orig_delta - min(orig_delta - 1, len(anc_gen) // 2))
                use_gen = min(len(anc_gen), room)
                tail_use = min(tail_need, max(0, room - use_gen))
                tail_slice = synth_ids[raw_in - tail_use:raw_in] if tail_use > 0 else []
                prompt_ids = prefix_ids + anc_gen[:use_gen] + tail_slice
                reused_decoded = use_gen
                match_kind = 'preserve_reuse'
            else:
                # Strict 'fit' policy: keep exact trace input length, preserve anc.prompt_ids
                synth_use = min(orig_delta, room)
                prompt_ids = prefix_ids + synth_ids[anc.orig_in:anc.orig_in + synth_use]
                reused_decoded = 0
                match_kind = 'fit_skip_short'

            # Map original trace block boundaries to exact token positions in prompt_ids
            base_blocks = min(anc_full_blocks, len(hashes))
            new_bp = [min(int(anc.block_pos[b]), len(prompt_ids)) for b in range(base_blocks + 1)]
            added = len(prompt_ids) - p_act_in
            shift = max(0, added - max(0, orig_delta))
            for b in range(base_blocks + 1, len(hashes) + 1):
                if b == len(hashes):
                    pos = len(prompt_ids)
                else:
                    pos = min(len(prompt_ids), p_act_in + shift + max(0, b * 64 - anc.orig_in))
                if pos < new_bp[-1]:
                    pos = new_bp[-1]
                new_bp.append(pos)
            bp = array('I', new_bp)
        else:
            # Partial prefix match (e.g. session rewound/edited last 1-8 blocks):
            # preserve exact earlier spliced tokens up to block best_lcp.
            keep_len = min(int(anc.block_pos[best_lcp]), len(anc.prompt_ids), max_in)
            prefix_ids = list(anc.prompt_ids[:keep_len])
            synth_start = best_lcp * 64
            synth_need = max(0, raw_in - synth_start)
            room = max(0, max_in - keep_len)
            synth_use = min(synth_need, room)
            prompt_ids = prefix_ids + synth_ids[synth_start:synth_start + synth_use]

            new_bp = [min(int(anc.block_pos[b]), len(prompt_ids)) for b in range(best_lcp + 1)]
            for b in range(best_lcp + 1, len(hashes) + 1):
                if b == len(hashes):
                    pos = len(prompt_ids)
                else:
                    pos = min(len(prompt_ids), keep_len + (b - best_lcp) * 64)
                if pos < new_bp[-1]:
                    pos = new_bp[-1]
                new_bp.append(pos)
            bp = array('I', new_bp)
            reused_decoded = 0
            match_kind = 'partial_prefix'

    if len(prompt_ids) + target_out > seq_limit:
        target_out = max(1, seq_limit - len(prompt_ids))
    return prompt_ids, target_out, hashes, bp, best_idx, best_lcp, reused_decoded, match_kind


def update_lineages(
    lineages: list[Lineage],
    best_idx: int,
    best_lcp: int,
    new_lin: Lineage,
    max_lineages: int = 4,
) -> None:
    """Update per-branch lineage table without letting short side-requests evict long sessions."""
    if best_idx >= 0 and best_idx < len(lineages):
        anc = lineages[best_idx]
        anc_blocks = len(anc.hash_ids)
        if anc_blocks == 0 or best_lcp >= max(1, anc_blocks - 32) or best_lcp * 2 >= anc_blocks:
            lineages[best_idx] = new_lin
            return
    lineages.append(new_lin)
    if len(lineages) > max_lineages:
        # Evict shortest/oldest lineage so long main-session contexts survive tiny side-requests
        evict_idx = min(range(len(lineages) - 1), key=lambda i: (len(lineages[i].prompt_ids), i))
        lineages.pop(evict_idx)


def _parse_sse_line(raw_line: bytes) -> list[dict]:
    """Parse one SSE line into JSON payload dict(s), recovering glued `data:` frames if present."""
    line = raw_line.strip()
    if not line.startswith(b'data:'):
        return []
    val = line[5:].strip()
    if not val or val == b'[DONE]':
        return []
    try:
        obj = json.loads(val)
        return [obj] if isinstance(obj, dict) else []
    except json.JSONDecodeError:
        # Defensive recovery if an upstream proxy dropped '\n\n' between SSE events
        text = val.decode('utf-8', errors='ignore')
        dec = json.JSONDecoder()
        out: list[dict] = []
        pos = 0
        n = len(text)
        while pos < n:
            while pos < n and text[pos] in ' \t\r\n':
                pos += 1
            if pos >= n:
                break
            if text.startswith('data:', pos):
                pos += 5
                continue
            if text.startswith('[DONE]', pos):
                pos += 6
                continue
            if text[pos] != '{':
                nxt = text.find('{', pos)
                if nxt < 0:
                    break
                pos = nxt
            try:
                obj, end = dec.raw_decode(text, pos)
            except json.JSONDecodeError:
                break
            if isinstance(obj, dict):
                out.append(obj)
            pos = end
        return out


async def iter_sse_chunks(content: aiohttp.StreamReader):
    """Stream SSE JSON dicts without aiohttp StreamReader.readline()'s 512 KiB LineTooLong cap."""
    buf = bytearray()
    async for raw in content.iter_any():
        if not raw:
            continue
        buf.extend(raw)
        start = 0
        while True:
            nl = buf.find(b'\n', start)
            if nl < 0:
                if start > 0:
                    del buf[:start]
                break
            raw_line = bytes(buf[start:nl])
            start = nl + 1
            for obj in _parse_sse_line(raw_line):
                yield obj
    if buf:
        for obj in _parse_sse_line(bytes(buf)):
            yield obj


class FallbackTokenizer:
    """Lazy local tokenizer fallback when server does not return `token_ids`."""

    def __init__(self, path: str | None) -> None:
        self.path = path
        self._loaded = False
        self._mode = 'none'
        self._tok = None
        self.error: str | None = None

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path:
            self.error = 'No --tokenizer path configured'
            return
        p = Path(self.path)
        tok_json = p if p.is_file() else (p / 'tokenizer.json')
        if tok_json.is_file():
            try:
                from tokenizers import Tokenizer  # type: ignore
                self._tok = Tokenizer.from_file(str(tok_json))
                self._mode = 'tokenizers'
                return
            except Exception as exc:
                self.error = f'tokenizers load failed: {exc}'
        if p.exists():
            try:
                from transformers import AutoTokenizer  # type: ignore
                self._tok = AutoTokenizer.from_pretrained(str(p), trust_remote_code=True)
                self._mode = 'transformers'
                self.error = None
                return
            except Exception as exc:
                self.error = f'transformers load failed: {exc}'
        else:
            self.error = f'Tokenizer path not found: {p}'

    def encode(self, text: str) -> list[int]:
        if not text:
            return []
        self._ensure_loaded()
        if self._mode == 'tokenizers' and self._tok is not None:
            enc = self._tok.encode(text, add_special_tokens=False)
            return [int(t) for t in enc.ids if int(t) >= 0]
        if self._mode == 'transformers' and self._tok is not None:
            ids = self._tok.encode(text, add_special_tokens=False)
            return [int(t) for t in ids if int(t) >= 0]
        return []


def percentile(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int((len(s) - 1) * p))]


def summarize_hist(hist: Counter[float] | None) -> dict:
    if not hist:
        return {'count': 0, 'mean': None, 'p50': None, 'p90': None, 'p95': None, 'p99': None, 'max': None}
    items = sorted(hist.items())
    total = sum(c for _, c in items)
    if total <= 0:
        return {'count': 0, 'mean': None, 'p50': None, 'p90': None, 'p95': None, 'p99': None, 'max': None}
    mean = sum(v * c for v, c in items) / total

    def q(frac: float) -> float:
        target = int((total - 1) * frac)
        acc = 0
        for v, c in items:
            acc += c
            if acc > target:
                return float(v)
        return float(items[-1][0])

    return {
        'count': total,
        'mean': mean,
        'p50': q(0.50),
        'p90': q(0.90),
        'p95': q(0.95),
        'p99': q(0.99),
        'max': float(items[-1][0]),
    }


def _branch_bucket(records: list[dict]) -> dict:
    ttfts = [r['ttft_s'] for r in records if r['ttft_s'] is not None]
    tpots = [r['tpot_ms'] for r in records if r['tpot_ms'] is not None]
    in_toks = sum(r['usage']['prompt_tokens'] for r in records)
    out_toks = sum(r['usage']['completion_tokens'] for r in records)
    cached_toks = sum(
        int(((r['usage'].get('prompt_tokens_details') or {}).get('cached_tokens')) or 0)
        for r in records
    )
    reused_toks = sum(int(r.get('reused_decoded_tokens') or 0) for r in records)
    return {
        'requests_completed': len(records),
        'input_tokens': in_toks,
        'output_tokens': out_toks,
        'cached_tokens': cached_toks,
        'cached_pct': (100.0 * cached_toks / in_toks) if (in_toks > 0 and cached_toks > 0) else None,
        'reused_decoded_tokens': reused_toks,
        'ttft_mean_s': statistics.fmean(ttfts) if ttfts else None,
        'ttft_p50_s': percentile(ttfts, 0.50),
        'ttft_p90_s': percentile(ttfts, 0.90),
        'tpot_mean_ms': statistics.fmean(tpots) if tpots else None,
    }


def summarize_records(
    records: list[dict],
    window_s: float,
    stream_out_tokens: int | None = None,
    itl_hist: Counter[float] | None = None,
) -> dict:
    ttfts = [r['ttft_s'] for r in records if r['ttft_s'] is not None]
    tpots = [r['tpot_ms'] for r in records if r['tpot_ms'] is not None]
    e2es = [r['latency_s'] for r in records if r.get('latency_s') is not None]
    in_toks = sum(r['usage']['prompt_tokens'] for r in records)
    out_toks = sum(r['usage']['completion_tokens'] for r in records)
    itl = summarize_hist(itl_hist)
    main_recs = [r for r in records if r.get('branch') == 'main']
    sub_recs = [r for r in records if r.get('branch') != 'main']
    s_toks = int(stream_out_tokens) if stream_out_tokens is not None else out_toks
    return {
        'requests_completed': len(records),
        'input_tokens': in_toks,
        'output_tokens': out_toks,
        'stream_output_tokens': s_toks,
        'window_s': window_s,
        'output_tokens_per_s': (out_toks / window_s) if window_s > 0 else 0.0,
        'input_tokens_per_s': (in_toks / window_s) if window_s > 0 else 0.0,
        'stream_out_tok_s': (s_toks / window_s) if window_s > 0 else 0.0,
        'ttft_mean_s': statistics.fmean(ttfts) if ttfts else None,
        'ttft_p50_s': percentile(ttfts, 0.50),
        'ttft_p90_s': percentile(ttfts, 0.90),
        'ttft_p95_s': percentile(ttfts, 0.95),
        'ttft_p99_s': percentile(ttfts, 0.99),
        'ttft_max_s': max(ttfts) if ttfts else None,
        'tpot_mean_ms': statistics.fmean(tpots) if tpots else None,
        'tpot_p50_ms': percentile(tpots, 0.50),
        'tpot_p90_ms': percentile(tpots, 0.90),
        'tpot_p95_ms': percentile(tpots, 0.95),
        'tpot_p99_ms': percentile(tpots, 0.99),
        'tpot_max_ms': max(tpots) if tpots else None,
        'itl_mean_ms': itl['mean'],
        'itl_p50_ms': itl['p50'],
        'itl_p90_ms': itl['p90'],
        'itl_p95_ms': itl['p95'],
        'itl_p99_ms': itl['p99'],
        'itl_max_ms': itl['max'],
        'itl_samples': itl['count'],
        'e2e_mean_s': statistics.fmean(e2es) if e2es else None,
        'e2e_p50_s': percentile(e2es, 0.50),
        'e2e_p90_s': percentile(e2es, 0.90),
        'e2e_p95_s': percentile(e2es, 0.95),
        'e2e_p99_s': percentile(e2es, 0.99),
        'e2e_max_s': max(e2es) if e2es else None,
        'by_branch': {
            'main': _branch_bucket(main_recs),
            'subagent': _branch_bucket(sub_recs),
        },
    }


def iter_roots(trace_path: Path):
    """Lazily yield (epoch, root_idx, trace_dict), cycling cleanly if duration exceeds one pass."""
    epoch = 0
    while True:
        with trace_path.open('r', encoding='utf-8') as f:
            count = 0
            for root_idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                count += 1
                yield epoch, root_idx, json.loads(line)
        if count == 0:
            raise ValueError(f'Empty trace file: {trace_path}')
        epoch += 1


async def run_replay(args: argparse.Namespace) -> None:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=False)
    events_fp = (out_dir / 'events.jsonl').open('x', encoding='utf-8')

    def log_event(event: str, **kw) -> None:
        events_fp.write(json.dumps({'event': event, 'wall_time': time.time(), **kw}) + '\n')
        events_fp.flush()

    results: list[dict] = []
    errors: list[dict] = []
    running = 0
    peak_inflight = 0
    sent_count = 0
    roots_started = 0
    roots_completed = 0
    t0: float | None = None
    deadline: float | None = None
    seq_counter = 0

    reuse_decoded = bool(args.reuse_decoded_tokens)
    strict_token_ids = bool(args.strict_token_ids)
    return_token_ids_supported = True
    tokenizer_warned = False
    fallback_tok = FallbackTokenizer(args.tokenizer)
    token_id_sources: Counter[str] = Counter()
    reuse_match_counts: Counter[str] = Counter()
    total_reused_decoded = 0
    total_captured_decoded = 0
    turns_with_decoded_reuse = 0

    snapshot_secs: list[float] = []
    if args.snapshot_secs:
        for tok in str(args.snapshot_secs).split(','):
            tok = tok.strip()
            if tok:
                val = float(tok)
                if 0 < val <= args.duration:
                    snapshot_secs.append(val)
    snapshot_secs = sorted(set(snapshot_secs))
    snap_stream_tokens: dict[float, int] = {s: 0 for s in snapshot_secs}
    snap_itl_hist: dict[float, Counter[float]] = {s: Counter() for s in snapshot_secs}
    snapshots_written: dict[str, dict] = {}
    stream_tokens_total = 0
    stream_tokens_window = 0
    itl_hist_all: Counter[float] = Counter()
    itl_hist_window: Counter[float] = Counter()
    t0_event = asyncio.Event()

    def time_up() -> bool:
        return deadline is not None and time.time() >= deadline

    timeout = aiohttp.ClientTimeout(total=args.request_timeout, sock_read=args.request_timeout)
    connector = aiohttp.TCPConnector(limit=0)
    root_gen = iter_roots(Path(args.traces))
    root_lock = asyncio.Lock()

    async with aiohttp.ClientSession(
        timeout=timeout,
        connector=connector,
        trust_env=False,
        read_bufsize=64 * 1024 * 1024,
    ) as session:
        async def send_leaf(
            epoch: int,
            root_idx: int,
            root_id: str,
            leaf: dict,
            branch: str,
            lineages: list[Lineage] | None,
        ) -> bool:
            nonlocal running, peak_inflight, sent_count, t0, deadline, seq_counter
            nonlocal return_token_ids_supported, tokenizer_warned
            nonlocal total_reused_decoded, total_captured_decoded, turns_with_decoded_reuse
            nonlocal stream_tokens_total, stream_tokens_window
            if time_up():
                return False

            if reuse_decoded:
                assert lineages is not None
                (
                    prompt_ids,
                    target_out,
                    hashes,
                    block_pos,
                    best_idx,
                    best_lcp,
                    reused_decoded,
                    match_kind,
                ) = build_closed_loop_prompt(
                    epoch,
                    root_idx,
                    leaf,
                    args.max_model_len,
                    lineages,
                    reuse_policy=args.reuse_policy,
                    out_scale=args.out_scale,
                    extra_think_tokens=args.extra_think_tokens,
                    out_min=args.out_min,
                    out_max=args.out_max,
                    max_seq_tokens=args.max_seq_tokens,
                )
            else:
                prompt_ids, target_out = build_prompt_ids(
                    epoch,
                    root_idx,
                    leaf,
                    args.max_model_len,
                    out_scale=args.out_scale,
                    extra_think_tokens=args.extra_think_tokens,
                    out_min=args.out_min,
                    out_max=args.out_max,
                    max_seq_tokens=args.max_seq_tokens,
                )
                hashes = ()
                block_pos = array('I')
                best_idx = -1
                best_lcp = 0
                reused_decoded = 0
                match_kind = 'synthetic'

            prompt_len = len(prompt_ids)
            prompt_arr = array('I', prompt_ids) if reuse_decoded else None

            seq_counter += 1
            req_id = f'e{epoch}-r{root_idx}-{seq_counter}'
            http_id = str(uuid.uuid4())

            def build_body(include_return_token_ids: bool) -> bytes:
                payload = {
                    'model': args.model,
                    'prompt': prompt_ids,
                    'max_tokens': target_out,
                    'min_tokens': target_out,
                    'ignore_eos': True,
                    'temperature': 0,
                    'stream': True,
                    'stream_options': {'include_usage': True},
                }
                if include_return_token_ids:
                    payload['return_token_ids'] = True
                return json.dumps(payload, separators=(',', ':')).encode('utf-8')

            use_ret_ids = reuse_decoded and return_token_ids_supported
            body = build_body(use_ret_ids)
            if not reuse_decoded:
                del prompt_ids

            start_unix = time.time()
            if t0 is None:
                t0 = start_unix
                deadline = t0 + args.duration
                t0_event.set()
            elif start_unix >= deadline:
                return False

            perf_start = time.perf_counter()
            first_tok = None
            last_tok = None
            usage = None
            finish_reason = None
            streamed_chunks = 0
            gen_ids: list[int] = []
            text_parts: list[str] = []

            running += 1
            sent_count += 1
            peak_inflight = max(peak_inflight, running)
            send_kw = {
                'request_id': req_id,
                'http_request_id': http_id,
                'root_id': root_id,
                'branch': branch,
                'expected_prompt_tokens': prompt_len,
                'target_output_tokens': target_out,
            }
            if reuse_decoded:
                send_kw['reused_decoded_tokens'] = reused_decoded
                send_kw['reuse_match_kind'] = match_kind
                if best_idx >= 0 and reused_decoded > 0:
                    send_kw['parent_http_request_id'] = lineages[best_idx].http_request_id
            log_event('send', **send_kw)
            try:
                for attempt in (0, 1):
                    first_tok = None
                    last_tok = None
                    prev_tok = None
                    usage = None
                    finish_reason = None
                    streamed_chunks = 0
                    gen_ids = []
                    text_parts = []
                    async with session.post(
                        args.url,
                        data=body,
                        headers={'Content-Type': 'application/json', 'X-Request-Id': http_id},
                    ) as resp:
                        if resp.status != 200:
                            err_text = (await resp.text())[:1000]
                            if (
                                attempt == 0
                                and use_ret_ids
                                and not strict_token_ids
                                and resp.status in (400, 422)
                                and (
                                    'return_token_ids' in err_text
                                    or 'extra_forbidden' in err_text
                                    or 'Extra inputs are not permitted' in err_text
                                )
                            ):
                                return_token_ids_supported = False
                                use_ret_ids = False
                                body = build_body(False)
                                perf_start = time.perf_counter()
                                log_event(
                                    'info',
                                    request_id=req_id,
                                    message='Server rejected return_token_ids; retrying with local tokenizer fallback',
                                    detail=err_text[:300],
                                )
                                continue
                            raise RuntimeError(f'HTTP {resp.status} {err_text}')
                        async for chunk in iter_sse_chunks(resp.content):
                            if chunk.get('usage'):
                                usage = chunk['usage']
                            for choice in chunk.get('choices', []):
                                delta = choice.get('delta') or {}
                                text_piece = (
                                    choice.get('text')
                                    or delta.get('content')
                                    or delta.get('reasoning_content')
                                    or ''
                                )
                                tok_ids = choice.get('token_ids')
                                has_toks = isinstance(tok_ids, list) and len(tok_ids) > 0
                                if reuse_decoded:
                                    if has_toks:
                                        gen_ids.extend(int(t) for t in tok_ids if int(t) >= 0)
                                    if text_piece:
                                        text_parts.append(text_piece)
                                # Under --strict-token-ids, anchor TTFT/ITL/streaming throughput
                                # strictly on non-empty token_ids (eliminating UTF-8 partial-byte
                                # empty-text TTFT drift and empty final-frame double-counting).
                                # Always process token_ids BEFORE finish_reason (never mutually
                                # exclusive) so both vLLM (last token + finish_reason in one frame)
                                # and SGLang (separate empty finish_reason frame) work identically.
                                is_tok_event = has_toks if (strict_token_ids and reuse_decoded) else (
                                    has_toks or (bool(text_piece) and not gen_ids)
                                )
                                if is_tok_event:
                                    now = time.perf_counter()
                                    wall_now = time.time()
                                    n_tok = len(tok_ids) if has_toks else 1
                                    stream_tokens_total += n_tok
                                    if deadline is not None and wall_now <= deadline:
                                        stream_tokens_window += n_tok
                                    if t0 is not None:
                                        rel_t = wall_now - t0
                                        for snap_s in snapshot_secs:
                                            if rel_t <= snap_s:
                                                snap_stream_tokens[snap_s] += n_tok
                                    if prev_tok is not None and n_tok > 0:
                                        itl_bin = round(1000.0 * (now - prev_tok) / n_tok, 1)
                                        itl_hist_all[itl_bin] += n_tok
                                        if deadline is not None and wall_now <= deadline:
                                            itl_hist_window[itl_bin] += n_tok
                                        if t0 is not None:
                                            rel_t = wall_now - t0
                                            for snap_s in snapshot_secs:
                                                if rel_t <= snap_s:
                                                    snap_itl_hist[snap_s][itl_bin] += n_tok
                                    first_tok = first_tok or now
                                    last_tok = now
                                    prev_tok = now
                                    streamed_chunks += n_tok
                                if choice.get('finish_reason') is not None:
                                    finish_reason = choice.get('finish_reason')
                        break

                end_unix = time.time()
                if usage is None:
                    usage = {
                        'prompt_tokens': prompt_len,
                        'completion_tokens': streamed_chunks or target_out,
                        'total_tokens': prompt_len + (streamed_chunks or target_out),
                    }
                comp_toks = usage['completion_tokens']

                token_id_source = 'none'
                if reuse_decoded:
                    if gen_ids:
                        if strict_token_ids and len(gen_ids) != target_out:
                            raise RuntimeError(
                                f'Decoded token_ids length mismatch under --strict-token-ids: '
                                f'got {len(gen_ids)} != target_out {target_out} '
                                f'(comp_toks={comp_toks}, finish_reason={finish_reason})'
                            )
                        token_id_source = 'vllm_return_token_ids'
                    elif strict_token_ids and comp_toks > 0:
                        raise RuntimeError(
                            f'Server omitted choices[].token_ids under --strict-token-ids (comp_toks={comp_toks})'
                        )
                    elif text_parts:
                        gen_ids = fallback_tok.encode(''.join(text_parts))
                        if gen_ids:
                            token_id_source = f'tokenizer_fallback:{fallback_tok._mode}'
                        elif not tokenizer_warned:
                            tokenizer_warned = True
                            log_event(
                                'warn',
                                request_id=req_id,
                                message='Could not capture decoded token IDs (server omitted token_ids and local tokenizer failed)',
                                detail=fallback_tok.error or 'empty encode',
                            )
                    token_id_sources[token_id_source] += 1
                    reuse_match_counts[match_kind] += 1
                    total_reused_decoded += reused_decoded
                    total_captured_decoded += len(gen_ids)
                    if reused_decoded > 0:
                        turns_with_decoded_reuse += 1

                    assert lineages is not None and prompt_arr is not None
                    new_lin = Lineage(
                        hash_ids=hashes,
                        orig_in=int(leaf['in']),
                        block_pos=block_pos,
                        prompt_ids=prompt_arr,
                        gen_ids=array('I', gen_ids),
                        http_request_id=http_id,
                    )
                    update_lineages(
                        lineages,
                        best_idx,
                        best_lcp,
                        new_lin,
                        max_lineages=8 if args.reuse_policy == 'spec' else 4,
                    )

                rec = {
                    'request_id': req_id,
                    'root_id': root_id,
                    'branch': branch,
                    'start_unix': start_unix,
                    'end_unix': end_unix,
                    'latency_s': time.perf_counter() - perf_start,
                    'ttft_s': (first_tok - perf_start) if first_tok is not None else None,
                    'tpot_ms': (
                        1000.0 * (last_tok - first_tok) / (comp_toks - 1)
                        if first_tok is not None and last_tok is not None and comp_toks > 1
                        else None
                    ),
                    'usage': usage,
                    'finish_reason': finish_reason,
                }
                if reuse_decoded:
                    rec['reused_decoded_tokens'] = reused_decoded
                    rec['decoded_token_ids_captured'] = len(gen_ids)
                    rec['token_id_source'] = token_id_source
                    rec['reuse_match_kind'] = match_kind
                results.append(rec)
                log_event('done', **rec)
                return True
            except asyncio.CancelledError:
                log_event('cancelled', request_id=req_id, root_id=root_id)
                raise
            except Exception as exc:
                err = {'request_id': req_id, 'root_id': root_id, 'error': repr(exc)}
                errors.append(err)
                log_event('error', **err)
                if args.fail_fast:
                    raise
                return False
            finally:
                running -= 1

        async def run_sequence(
            epoch: int,
            root_idx: int,
            root_id: str,
            items: list[dict],
            branch: str,
            parent_lineages: list[Lineage] | None = None,
        ) -> bool:
            lineages = list(parent_lineages) if (reuse_decoded and parent_lineages is not None) else ([] if reuse_decoded else None)
            i = 0
            n = len(items)
            while i < n:
                if time_up():
                    return False
                if 'requests' in items[i]:
                    batch = []
                    while i < n and 'requests' in items[i]:
                        batch.append(items[i])
                        i += 1
                    snapshot = list(lineages) if lineages is not None else None
                    sub_tasks = [
                        asyncio.create_task(
                            run_sequence(
                                epoch,
                                root_idx,
                                root_id,
                                sub['requests'],
                                sub.get('agent_id') or f'{branch}/sub{k}',
                                snapshot,
                            )
                        )
                        for k, sub in enumerate(batch)
                    ]
                    sub_ok = await asyncio.gather(*sub_tasks)
                    if not all(sub_ok):
                        return False
                else:
                    ok = await send_leaf(epoch, root_idx, root_id, items[i], branch, lineages)
                    if not ok:
                        return False
                    i += 1
            return True

        async def worker(slot: int) -> None:
            nonlocal roots_started, roots_completed
            while not time_up():
                async with root_lock:
                    if time_up():
                        break
                    epoch, root_idx, trace = next(root_gen)
                if trace.get('block_size') != 64 or trace.get('hash_id_scope') != 'local':
                    raise ValueError(f"Unsupported trace schema on root {trace.get('id')}")
                roots_started += 1
                root_id = f"{trace['id']}#e{epoch}"
                log_event('root_begin', root_id=root_id, slot=slot)
                completed = await run_sequence(epoch, root_idx, root_id, trace['requests'], 'main')
                if completed:
                    roots_completed += 1
                    log_event('root_done', root_id=root_id, slot=slot)
                else:
                    log_event('root_stopped', root_id=root_id, slot=slot)
                    if time_up():
                        break

        async def snapshot_loop() -> None:
            if not snapshot_secs:
                return
            await t0_event.wait()
            assert t0 is not None
            for snap_s in snapshot_secs:
                wait_s = (t0 + snap_s) - time.time()
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                cutoff = t0 + snap_s
                snap_recs = [r for r in results if r['end_unix'] <= cutoff]
                snap_obj = {
                    'snapshot_s': snap_s,
                    'wall_time': time.time(),
                    'requests_sent': sent_count,
                    'requests_inflight': running,
                    'requests_failed': len(errors),
                    'peak_inflight_http': peak_inflight,
                    'metrics': summarize_records(
                        snap_recs,
                        snap_s,
                        stream_out_tokens=snap_stream_tokens[snap_s],
                        itl_hist=snap_itl_hist[snap_s],
                    ),
                }
                key = f'{int(snap_s)}s'
                snapshots_written[key] = snap_obj
                (out_dir / f'snapshot_{key}.json').write_text(
                    json.dumps(snap_obj, indent=2) + '\n', encoding='utf-8'
                )

        snap_task = asyncio.create_task(snapshot_loop())
        workers = [asyncio.create_task(worker(s)) for s in range(args.concurrency)]
        try:
            if args.hard_stop:
                await asyncio.sleep(args.duration)
                for w in workers:
                    w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
            else:
                await asyncio.wait_for(asyncio.gather(*workers), timeout=args.duration + args.grace_period)
        except asyncio.TimeoutError:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        finally:
            snap_task.cancel()
            await asyncio.gather(snap_task, return_exceptions=True)
            events_fp.close()

    if t0 is None:
        raise RuntimeError('No requests were sent')
    assert deadline is not None
    last_done = max((r['end_unix'] for r in results), default=time.time())
    in_window_recs = [r for r in results if r['end_unix'] <= deadline]
    in_window_s = min(args.duration, max(0.0, last_done - t0))
    total_s = max(0.0, last_done - t0)

    report = {
        'dataset': 'semianalysisai/cc-traces-weka-062126-256k',
        'trace_file': str(args.traces),
        'ignore_trace_delays': True,
        'hard_stop': bool(args.hard_stop),
        'configured_duration_s': args.duration,
        'concurrency': args.concurrency,
        'roots_started': roots_started,
        'roots_completed': roots_completed,
        'requests_sent': sent_count,
        'requests_completed': len(results),
        'requests_failed': len(errors),
        'peak_inflight_http': peak_inflight,
        'first_send_unix': t0,
        'deadline_unix': deadline,
        'last_done_unix': last_done,
        'in_window': summarize_records(
            in_window_recs,
            in_window_s,
            stream_out_tokens=stream_tokens_window,
            itl_hist=itl_hist_window,
        ),
        'total_including_drain': summarize_records(
            results,
            total_s,
            stream_out_tokens=stream_tokens_total,
            itl_hist=itl_hist_all,
        ),
        'snapshots': snapshots_written,
        'thinking_replay': {
            'enabled': reuse_decoded,
            'reuse_policy': args.reuse_policy if reuse_decoded else 'off',
            'out_scale': args.out_scale,
            'out_min': args.out_min,
            'out_max': args.out_max,
            'extra_think_tokens': args.extra_think_tokens,
            'max_seq_tokens': args.max_seq_tokens,
            'strict_token_ids': strict_token_ids,
            'turns_with_decoded_reuse': turns_with_decoded_reuse,
            'total_reused_decoded_tokens': total_reused_decoded,
            'total_captured_decoded_tokens': total_captured_decoded,
            'decoded_reuse_ratio': (
                total_reused_decoded / total_captured_decoded
                if total_captured_decoded > 0
                else 0.0
            ),
            'token_id_sources': dict(token_id_sources),
            'match_kinds': dict(reuse_match_counts),
        },
    }
    (out_dir / 'summary.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print('AGENTX_COMPLETE', json.dumps(report), flush=True)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description='Zero-delay AgentX trace replay (standalone unified client for vLLM / SGLang)')
    p.add_argument('traces', help='Path to traces.jsonl')
    p.add_argument('out_dir', help='Output directory for events.jsonl and summary.json')
    p.add_argument('--url', default='http://127.0.0.1:8300/v1/completions')
    p.add_argument('--model', default='glm-5')
    p.add_argument('--duration', type=float, default=3600.0, help='Sending duration in seconds')
    p.add_argument('--concurrency', type=int, default=16, help='Concurrent active root session trees')
    p.add_argument('--grace-period', type=float, default=7200.0, help='Max drain seconds after duration')
    p.add_argument('--request-timeout', type=float, default=7200.0)
    p.add_argument('--max-model-len', type=int, default=256000)
    p.add_argument('--max-seq-tokens', type=int, default=0, help='Safety guardrail max(prompt+out), e.g. 253952 (0=use max-model-len)')
    p.add_argument('--hard-stop', action='store_true', help='Cancel inflight requests at duration')
    p.add_argument('--fail-fast', action='store_true', help='Abort immediately on first HTTP error')
    p.add_argument(
        '--bench-spec',
        action='store_true',
        help='Apply unified Preserved-Thinking benchmark contract: reuse=spec, out=min(10240,max(1024,raw*3)), max_seq=253952, strict-token-ids, snapshots=3600,5400,7200',
    )
    p.add_argument(
        '--reuse-decoded-tokens',
        action='store_true',
        help='Closed-loop Preserved-Thinking replay: splice actual D-decoded token IDs into Turn t+1 prompt prefix',
    )
    p.add_argument(
        '--reuse-policy',
        choices=('spec', 'preserve', 'fit'),
        default='preserve',
        help='spec: exact unified benchmark append contract; preserve/fit: legacy splicing policies',
    )
    p.add_argument('--out-scale', type=float, default=1.0, help='Multiplier for target output tokens (default 1.0)')
    p.add_argument('--out-min', type=int, default=0, help='Lower clamp for non-zero raw_out after scaling (0=disabled)')
    p.add_argument('--out-max', type=int, default=0, help='Upper clamp for non-zero raw_out after scaling (0=disabled)')
    p.add_argument('--extra-think-tokens', type=int, default=0, help='Additive thinking tokens per turn (default 0)')
    p.add_argument(
        '--strict-token-ids',
        action='store_true',
        help='Require exact integer token_ids from server (forbid local tokenizer re-encoding fallback)',
    )
    p.add_argument(
        '--snapshot-secs',
        default='',
        help='Comma-separated intermediate snapshot timestamps in seconds, e.g. 3600,5400,7200',
    )
    p.add_argument(
        '--tokenizer',
        default='/models/glm-q',
        help='Local tokenizer path used only if server does not return token_ids (disabled under --strict-token-ids)',
    )
    args = p.parse_args()
    if args.bench_spec:
        args.reuse_decoded_tokens = True
        args.reuse_policy = 'spec'
        args.out_scale = 3.0
        args.out_min = 1024
        args.out_max = 10240
        args.max_seq_tokens = 253952
        args.strict_token_ids = True
        if not args.snapshot_secs:
            args.snapshot_secs = '3600,5400,7200'
    return args


if __name__ == '__main__':
    asyncio.run(run_replay(parse_args()))
