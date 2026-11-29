#!/usr/bin/env bash
# One-click closed-loop Preserved-Thinking AgentX replay wrapper.
#
# Feeds the exact token IDs decoded by D in Turn t verbatim into Turn t+1's
# prompt prefix (Case 1: Preserved Thinking / Interleaved Thinking), while
# keeping the exact same cluster.env, cases.tsv, node.sh, and metrics pipeline
# as agentx.sh.
#
# Usage:
#   bash agentx_thinking.sh DP4_128 r1_think 1800 32
#   AGENTX_REUSE_POLICY=fit bash agentx_thinking.sh DP4_128 r1_fit 1800 32
#   AGENTX_OUT_SCALE=2.0 bash agentx_thinking.sh DP4_128 r2_2x 1800 32
#
# Optional env knobs:
#   AGENTX_REUSE_POLICY=preserve|fit  (default: preserve; keeps 100% decoded tokens on
#                                      stripped-thinking turns with ~+2.6% avg input len)
#   AGENTX_OUT_SCALE=1.0              (output length multiplier to simulate heavier thinking)
#   AGENTX_EXTRA_THINK_TOKENS=0       (fixed additive thinking tokens per turn)
#   AGENTX_HARD_STOP=0|1              (default: 0, drain inflight requests cleanly)
set -euo pipefail
base="$(cd "$(dirname "$0")" && pwd)"
export AGENTX_REUSE_DECODED=1
export AGENTX_REUSE_POLICY="${AGENTX_REUSE_POLICY:-preserve}"
export AGENTX_OUT_SCALE="${AGENTX_OUT_SCALE:-1.0}"
export AGENTX_EXTRA_THINK_TOKENS="${AGENTX_EXTRA_THINK_TOKENS:-0}"
exec bash "$base/agentx.sh" "$@"
