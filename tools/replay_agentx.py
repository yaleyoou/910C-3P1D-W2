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


def compute_target_out(leaf: dict, out_scale: float = 1.0, extra_think_tokens: int = 0) -> int:
    raw_out = max(1, int(leaf.get('out', 1)))
    scaled = int(round(raw_out * out_scale)) + int(extra_think_tokens)
    return max(1, scaled)


def build_prompt_ids(
    epoch: int,
    root_idx: int,
    leaf: dict,
    max_model_len: int,
    out_scale: float = 1.0,
    extra_think_tokens: int = 0,
) -> tuple[list[int], int]:
    n_in = int(leaf['in'])
    n_out = compute_target_out(leaf, out_scale, extra_think_tokens)
    if n_in >= max_model_len:
        n_in = max_model_len - 1
    if n_in + n_out > max_model_len:
        n_out = max(1, max_model_len - n_in)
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


def _lcp_len(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def build_closed_loop_prompt(
    epoch: int,
    root_idx: int,
    leaf: dict,
    max_model_len: int,
    lineages: list[Lineage],
    reuse_policy: str = 'preserve',
    out_scale: float = 1.0,
    extra_think_tokens: int = 0,
) -> tuple[list[int], int, tuple[int, ...], array, int, int, int, str]:
    """Build prompt_ids splicing exact ancestor prompt + decoded tokens when prefix matches.

    Returns:
        (prompt_ids, target_out, hashes, block_pos, best_idx, best_lcp, reused_decoded, match_kind)
    """
    raw_in = int(leaf['in'])
    target_out = compute_target_out(leaf, out_scale, extra_think_tokens)
    max_in = max(1, max_model_len - 1)
    hashes = tuple(int(h) for h in leaf['hash_ids'])
    synth_ids = [tok for h in hashes for tok in token_block(epoch, root_idx, h)]
    if len(synth_ids) < min(raw_in, max_in):
        raise ValueError(f'hash_ids ({len(hashes)} blocks) shorter than in={raw_in}')
    raw_in = min(raw_in, len(synth_ids))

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

    if len(prompt_ids) + target_out > max_model_len:
        target_out = max(1, max_model_len - len(prompt_ids))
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


def summarize_records(records: list[dict], window_s: float) -> dict:
    ttfts = [r['ttft_s'] for r in records if r['ttft_s'] is not None]
    tpots = [r['tpot_ms'] for r in records if r['tpot_ms'] is not None]
    in_toks = sum(r['usage']['prompt_tokens'] for r in records)
    out_toks = sum(r['usage']['completion_tokens'] for r in records)
    return {
        'requests_completed': len(records),
        'input_tokens': in_toks,
        'output_tokens': out_toks,
        'window_s': window_s,
        'output_tokens_per_s': (out_toks / window_s) if window_s > 0 else 0.0,
        'ttft_mean_s': statistics.fmean(ttfts) if ttfts else None,
        'ttft_p50_s': percentile(ttfts, 0.50),
        'ttft_p95_s': percentile(ttfts, 0.95),
        'ttft_p99_s': percentile(ttfts, 0.99),
        'tpot_mean_ms': statistics.fmean(tpots) if tpots else None,
        'tpot_p50_ms': percentile(tpots, 0.50),
        'tpot_p95_ms': percentile(tpots, 0.95),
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
    return_token_ids_supported = True
    tokenizer_warned = False
    fallback_tok = FallbackTokenizer(args.tokenizer)
    token_id_sources: Counter[str] = Counter()
    reuse_match_counts: Counter[str] = Counter()
    total_reused_decoded = 0
    total_captured_decoded = 0
    turns_with_decoded_reuse = 0

    def time_up() -> bool:
        return deadline is not None and time.time() >= deadline

    timeout = aiohttp.ClientTimeout(total=args.request_timeout, sock_read=args.request_timeout)
    connector = aiohttp.TCPConnector(limit=0)
    root_gen = iter_roots(Path(args.traces))
    root_lock = asyncio.Lock()

    async with aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False) as session:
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
                )
            else:
                prompt_ids, target_out = build_prompt_ids(
                    epoch,
                    root_idx,
                    leaf,
                    args.max_model_len,
                    out_scale=args.out_scale,
                    extra_think_tokens=args.extra_think_tokens,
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
            log_event('send', **send_kw)
            try:
                for attempt in (0, 1):
                    first_tok = None
                    last_tok = None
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
                                if text_piece or has_toks:
                                    now = time.perf_counter()
                                    first_tok = first_tok or now
                                    last_tok = now
                                    streamed_chunks += 1
                                finish_reason = choice.get('finish_reason') or finish_reason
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
                        token_id_source = 'vllm_return_token_ids'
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
                    )
                    update_lineages(lineages, best_idx, best_lcp, new_lin)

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
        'in_window': summarize_records(in_window_recs, in_window_s),
        'total_including_drain': summarize_records(results, total_s),
        'thinking_replay': {
            'enabled': reuse_decoded,
            'reuse_policy': args.reuse_policy if reuse_decoded else 'off',
            'out_scale': args.out_scale,
            'extra_think_tokens': args.extra_think_tokens,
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
    p = argparse.ArgumentParser(description='Zero-delay AgentX trace replay for 3P1D vLLM cluster')
    p.add_argument('traces', help='Path to traces.jsonl')
    p.add_argument('out_dir', help='Output directory for events.jsonl and summary.json')
    p.add_argument('--url', default='http://127.0.0.1:8300/v1/completions')
    p.add_argument('--model', default='glm-5')
    p.add_argument('--duration', type=float, default=3600.0, help='Sending duration in seconds')
    p.add_argument('--concurrency', type=int, default=16, help='Concurrent active root session trees')
    p.add_argument('--grace-period', type=float, default=7200.0, help='Max drain seconds after duration')
    p.add_argument('--request-timeout', type=float, default=7200.0)
    p.add_argument('--max-model-len', type=int, default=256000)
    p.add_argument('--hard-stop', action='store_true', help='Cancel inflight requests at duration')
    p.add_argument('--fail-fast', action='store_true', help='Abort immediately on first HTTP error')
    p.add_argument(
        '--reuse-decoded-tokens',
        action='store_true',
        help='Closed-loop Preserved-Thinking replay: splice actual D-decoded token IDs into Turn t+1 prompt prefix',
    )
    p.add_argument(
        '--reuse-policy',
        choices=('preserve', 'fit'),
        default='preserve',
        help='preserve: keep all decoded tokens even on stripped-thinking turns (+2.6%% avg in); fit: never grow trace in length',
    )
    p.add_argument('--out-scale', type=float, default=1.0, help='Multiplier for target output tokens (default 1.0)')
    p.add_argument('--extra-think-tokens', type=int, default=0, help='Additive thinking tokens per turn (default 0)')
    p.add_argument(
        '--tokenizer',
        default='/models/glm-q',
        help='Local tokenizer path used only if server does not return token_ids under return_token_ids=true',
    )
    return p.parse_args()


if __name__ == '__main__':
    asyncio.run(run_replay(parse_args()))
