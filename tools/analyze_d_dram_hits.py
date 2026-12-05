#!/usr/bin/env python3
"""Analyze per-request D-side per-tag (host:dp) DRAM KV-page hits from Scheme-1 logs.

Reads `<run_p1>/logs/d-dram-hits.jsonl` (written by proxy_reliable.py from dhook)
and optionally joins `<run_p1>/agentx-client/events.jsonl` via `http_request_id`
to measure same-tag hits vs cross-tag misses along each AgentX session root.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys


def load_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.endswith("\n"):
                continue
            s = line.strip()
            if s:
                rows.append(json.loads(s))
    return rows


def analyze_run(pdir: Path) -> dict:
    hit_path = pdir / "logs/d-dram-hits.jsonl"
    if not hit_path.is_file():
        raise FileNotFoundError(f"Missing Scheme-1 log: {hit_path}")
    hits = load_jsonl(hit_path)

    parent_by_http: dict[str, str] = {}
    http_by_req_id: dict[str, str] = {}
    done_http_ids: list[str] = []
    seen_send = False
    seen_http_send = False
    ev_path = pdir / "agentx-client/events.jsonl"
    if ev_path.is_file():
        ev_rows = load_jsonl(ev_path)
        for e in ev_rows:
            if e["event"] == "send":
                seen_send = True
                if "http_request_id" in e:
                    seen_http_send = True
                    http_by_req_id[e["request_id"]] = e["http_request_id"]
                    if "parent_http_request_id" in e:
                        parent_by_http[e["http_request_id"]] = e["parent_http_request_id"]
        if seen_http_send:
            for e in ev_rows:
                if e["event"] == "done":
                    done_http_ids.append(http_by_req_id[e["request_id"]])
    rec_skip_reason = "missing_http_request_id_in_send" if (seen_send and not seen_http_send) else None

    reconciliation = None
    if done_http_ids:
        hit_counts = Counter(r["http"] for r in hits if r["http"] is not None)
        missing_done = [hid for hid in done_http_ids if hit_counts[hid] == 0]
        duplicate_done = [hid for hid in done_http_ids if hit_counts[hid] > 1]
        if missing_done or duplicate_done:
            raise RuntimeError(
                f"Incomplete or duplicate d-dram-hits.jsonl vs completed AgentX requests: "
                f"done={len(done_http_ids)}, missing={len(missing_done)}, duplicate={len(duplicate_done)}"
            )
        reconciliation = {
            "done_requests": len(done_http_ids),
            "matched_done": len(done_http_ids),
            "missing_done": 0,
            "duplicate_done": 0,
        }

    n_req = len(hits)
    n_dram_hit = 0
    n_decode_hit = 0
    tot_prompt_tokens = 0
    tot_prompt_pages = 0
    tot_local_hit_tokens = 0
    tot_local_hit_pages = 0
    tot_decode_hit_pages = 0
    tot_prompt_hit_pages = 0

    by_tag: dict[str, dict] = defaultdict(lambda: {
        "requests": 0,
        "dram_hit_requests": 0,
        "decode_hit_requests": 0,
        "prompt_tokens": 0,
        "local_hit_tokens": 0,
        "local_hit_pages": 0,
        "decode_hit_pages": 0,
        "prompt_hit_pages": 0,
    })

    # Exact parent-lineage routing attribution (immune to parallel sibling subagents)
    tag_by_http: dict[str, str] = {}
    for r in hits:
        hid = r["http"]
        if hid is not None:
            tag_by_http[hid] = r["tag"]
    followup_same_tag = 0
    followup_same_tag_dram_hit = 0
    followup_same_tag_decode_hit = 0
    followup_diff_tag = 0
    followup_diff_tag_dram_hit = 0
    followup_diff_tag_decode_hit = 0

    for r in hits:
        tag = r["tag"]
        ptok = int(r["prompt_tokens"])
        ppg = int(r["prompt_pages"])
        htok = int(r["local_hit_tokens"])
        hpg = int(r["local_hit_pages"])
        dpg = int(r["decode_hit_pages"])
        prpg = int(r["prompt_hit_pages"])

        tot_prompt_tokens += ptok
        tot_prompt_pages += ppg
        tot_local_hit_tokens += htok
        tot_local_hit_pages += hpg
        tot_decode_hit_pages += dpg
        tot_prompt_hit_pages += prpg
        if hpg > 0:
            n_dram_hit += 1
        if dpg > 0:
            n_decode_hit += 1

        bt = by_tag[tag]
        bt["requests"] += 1
        bt["prompt_tokens"] += ptok
        bt["local_hit_tokens"] += htok
        bt["local_hit_pages"] += hpg
        bt["decode_hit_pages"] += dpg
        bt["prompt_hit_pages"] += prpg
        if hpg > 0:
            bt["dram_hit_requests"] += 1
        if dpg > 0:
            bt["decode_hit_requests"] += 1

        http_id = r["http"]
        if http_id is not None and http_id in parent_by_http:
            parent_http = parent_by_http[http_id]
            prev_tag = tag_by_http.get(parent_http)
            if prev_tag is not None:
                if prev_tag == tag:
                    followup_same_tag += 1
                    if hpg > 0:
                        followup_same_tag_dram_hit += 1
                    if dpg > 0:
                        followup_same_tag_decode_hit += 1
                else:
                    followup_diff_tag += 1
                    if hpg > 0:
                        followup_diff_tag_dram_hit += 1
                    if dpg > 0:
                        followup_diff_tag_decode_hit += 1

    tag_summary = {}
    for tag in sorted(by_tag):
        bt = by_tag[tag]
        cnt = bt["requests"]
        tag_summary[tag] = {
            **bt,
            "dram_hit_req_pct": 100.0 * bt["dram_hit_requests"] / cnt,
            "decode_hit_req_pct": 100.0 * bt["decode_hit_requests"] / cnt,
            "avg_local_hit_pages": bt["local_hit_pages"] / cnt,
            "avg_decode_hit_pages": bt["decode_hit_pages"] / cnt,
            "avg_decode_hit_pages_when_hit": (bt["decode_hit_pages"] / bt["decode_hit_requests"]) if bt["decode_hit_requests"] else 0.0,
            "token_hit_pct": (100.0 * bt["local_hit_tokens"] / bt["prompt_tokens"]) if bt["prompt_tokens"] else 0.0,
        }

    return {
        "run_path": str(pdir),
        "requests": n_req,
        "dram_hit_requests": n_dram_hit,
        "dram_hit_req_pct": (100.0 * n_dram_hit / n_req) if n_req else 0.0,
        "decode_hit_requests": n_decode_hit,
        "decode_hit_req_pct": (100.0 * n_decode_hit / n_req) if n_req else 0.0,
        "prompt_tokens": tot_prompt_tokens,
        "prompt_pages": tot_prompt_pages,
        "local_hit_tokens": tot_local_hit_tokens,
        "local_hit_pages": tot_local_hit_pages,
        "decode_hit_pages": tot_decode_hit_pages,
        "prompt_hit_pages": tot_prompt_hit_pages,
        "token_hit_pct": (100.0 * tot_local_hit_tokens / tot_prompt_tokens) if tot_prompt_tokens else 0.0,
        "avg_local_hit_pages": (tot_local_hit_pages / n_req) if n_req else 0.0,
        "avg_local_hit_pages_when_hit": (tot_local_hit_pages / n_dram_hit) if n_dram_hit else 0.0,
        "avg_decode_hit_pages": (tot_decode_hit_pages / n_req) if n_req else 0.0,
        "avg_decode_hit_pages_when_hit": (tot_decode_hit_pages / n_decode_hit) if n_decode_hit else 0.0,
        "session_routing": {
            "followup_same_tag": followup_same_tag,
            "followup_same_tag_dram_hit": followup_same_tag_dram_hit,
            "followup_same_tag_decode_hit": followup_same_tag_decode_hit,
            "followup_diff_tag": followup_diff_tag,
            "followup_diff_tag_dram_hit": followup_diff_tag_dram_hit,
            "followup_diff_tag_decode_hit": followup_diff_tag_decode_hit,
        },
        "reconciliation": reconciliation,
        "reconciliation_skipped_reason": rec_skip_reason,
        "by_tag": tag_summary,
    }


def render_markdown(r: dict) -> str:
    sr = r["session_routing"]
    tot_fu = sr["followup_same_tag"] + sr["followup_diff_tag"]
    rec_info = r.get("reconciliation")
    if rec_info is not None:
        rec_line = (
            f"- **完备性核对**：已完成 AgentX 请求 `{rec_info['done_requests']:,}` 条，全部 1:1 匹配命中记录（缺失 `{rec_info['missing_done']}` / 重复 `{rec_info['duplicate_done']}`）"
        )
    elif r.get("reconciliation_skipped_reason") == "missing_http_request_id_in_send":
        rec_line = "- **完备性核对**：`events.jsonl` 的 `send` 事件未记录 `http_request_id`（跳过 1:1 请求对账与同/跨 Tag 续写归因；全局及分 Tag 命中基于 `d-dram-hits.jsonl` 全量计算）"
    else:
        rec_line = "- **完备性核对**：未发现 `agentx-client/events.jsonl`（跳过请求对账）"
    lines = [
        "# D 端按 Tag（`host:dp`）DRAM KV Page 命中分析",
        "",
        f"- **运行目录**：`{r['run_path']}`",
        rec_line,
        "",
        "## 1. 全局命中总览",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 总路由请求数 | `{r['requests']:,}` |",
        f"| **命中本 Tag DRAM KV Page 的请求数** | **`{r['dram_hit_requests']:,}`** ({r['dram_hit_req_pct']:.2f}%) |",
        f"| **正好命中历史 Decode 留存 KV Page 的请求数** | **`{r['decode_hit_requests']:,}`** ({r['decode_hit_req_pct']:.2f}%) |",
        f"| 总 DRAM 命中 tokens / 总 prompt tokens | `{r['local_hit_tokens']:,}` / `{r['prompt_tokens']:,}` (**{r['token_hit_pct']:.2f}%**) |",
        f"| 总命中 KV Page（Decode 新生页 / Prompt 留存页） | `{r['local_hit_pages']:,}`（`{r['decode_hit_pages']:,}` / `{r['prompt_hit_pages']:,}`） |",
        f"| 全请求平均命中 KV Page / 请求 | `{r['avg_local_hit_pages']:.2f}`（命中时均 `{r['avg_local_hit_pages_when_hit']:.2f}`） |",
        f"| **全请求平均命中历史 Decode Page / 请求** | **`{r['avg_decode_hit_pages']:.2f}`**（命中时均 **`{r['avg_decode_hit_pages_when_hit']:.2f}`**） |",
        "",
    ]
    if tot_fu > 0:
        same_pct = 100.0 * sr["followup_same_tag"] / tot_fu
        same_dec_pct = (100.0 * sr["followup_same_tag_decode_hit"] / sr["followup_same_tag"]) if sr["followup_same_tag"] else 0.0
        diff_dec_pct = (100.0 * sr["followup_diff_tag_decode_hit"] / sr["followup_diff_tag"]) if sr["followup_diff_tag"] else 0.0
        lines += [
            "## 2. 同会话连续轮次路由（同 Tag 命中 vs 跨 Tag 错失）",
            "| 路由情形 | 续写请求数 (占比) | DRAM 命中条数 | 命中历史 Decode 页条数 (命中率) |",
            "|---|---:|---:|---:|",
            f"| 路由回**同一 Tag (`host:dp`)** | `{sr['followup_same_tag']:,}` ({same_pct:.1f}%) | `{sr['followup_same_tag_dram_hit']:,}` | **`{sr['followup_same_tag_decode_hit']:,}`** ({same_dec_pct:.1f}%) |",
            f"| 路由到**不同 Tag** | `{sr['followup_diff_tag']:,}` ({100.0 - same_pct:.1f}%) | `{sr['followup_diff_tag_dram_hit']:,}` | `{sr['followup_diff_tag_decode_hit']:,}` ({diff_dec_pct:.1f}%) |",
            "",
        ]
    lines += [
        "## 3. 分 Tag（`host:dp`）明细",
        "| Tag | 请求数 | DRAM 命中条数 (%) | 命中历史 Decode 页条数 (%) | 均命中 Page | 均 Decode Page (命中时) | Token 命中率 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for tag, bt in r["by_tag"].items():
        lines.append(
            f"| `{tag}` | {bt['requests']:,} | {bt['dram_hit_requests']:,} ({bt['dram_hit_req_pct']:.1f}%) | "
            f"**{bt['decode_hit_requests']:,}** ({bt['decode_hit_req_pct']:.1f}%) | "
            f"{bt['avg_local_hit_pages']:.2f} | {bt['avg_decode_hit_pages']:.2f} ({bt['avg_decode_hit_pages_when_hit']:.2f}) | "
            f"{bt['token_hit_pct']:.2f}% |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description="Analyze D-side per-tag DRAM KV page hit records")
    ap.add_argument("run", type=Path, help="Run p1 directory (e.g. runs/B4P2D_3T/agentx_.../perf/p1)")
    ap.add_argument("--json", action="store_true", help="Output JSON instead of Markdown")
    args = ap.parse_args()
    res = analyze_run(args.run)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        sys.stdout.write(render_markdown(res))


if __name__ == "__main__":
    main()
