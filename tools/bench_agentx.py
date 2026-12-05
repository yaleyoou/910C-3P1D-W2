#!/usr/bin/env python3
"""Run zero-delay AgentX replay inside P1 container with P/D/Master telemetry."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, '/deploy/tools')
from telemetry import sample, scrape

os.umask(0o022)
p = Path('/run-data')
ip = os.environ['P1']
workload = os.environ.get('AGENTX_WORKLOAD', 'agentx')
if workload not in ('agentx', 'openswe'):
    raise SystemExit(f'Unsupported AGENTX_WORKLOAD={workload!r} (expected agentx or openswe)')
trace_rel = os.environ.get('AGENTX_TRACES', '/deploy/data/traces.jsonl')
duration = os.environ.get('AGENTX_DURATION', '3600')
concurrency = os.environ.get('AGENTX_CONCURRENCY', '16')
hard_stop = os.environ.get('AGENTX_HARD_STOP', '0') == '1'
allow_warm = os.environ.get('AGENTX_ALLOW_WARM', '0') == '1'
reuse_decoded = os.environ.get('AGENTX_REUSE_DECODED', '0') == '1'
reuse_policy = os.environ.get('AGENTX_REUSE_POLICY', 'preserve')
out_scale = float(os.environ.get('AGENTX_OUT_SCALE', '1.0'))
out_min = int(os.environ.get('AGENTX_OUT_MIN', '0'))
out_max = int(os.environ.get('AGENTX_OUT_MAX', '0'))
extra_think_tokens = int(os.environ.get('AGENTX_EXTRA_THINK_TOKENS', '0'))
max_seq_tokens = int(os.environ.get('AGENTX_MAX_SEQ_TOKENS', '256000'))
strict_token_ids = os.environ.get('AGENTX_STRICT_TOKEN_IDS', '0') == '1'
snapshot_secs = os.environ.get('AGENTX_SNAPSHOT_SECS', '')
tokenizer_path = os.environ.get('AGENTX_TOKENIZER', '/models/glm-q')

assert os.environ['ROLE'] == 'p1'
assert Path(trace_rel).is_file(), f'Trace file not found inside container: {trace_rel}'
openswe_script = Path(trace_rel).parent / 'replay_openswe.py'
if workload == 'openswe':
    openswe_meta = Path(trace_rel).with_suffix('.meta.json')
    assert openswe_script.is_file(), f'Missing Open-SWE replay script: {openswe_script}'
    assert openswe_meta.is_file(), f'Missing Open-SWE sidecar meta: {openswe_meta}'

active_p = [r for r in ('P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7') if os.environ.get(r)]
active_d = [r for r in ('D', 'D2', 'D3', 'D4', 'D5', 'D6', 'D7') if os.environ.get(r)]
active_roles = active_p + active_d

# Wait up to 300s for active nodes' Mooncake Store segments (including delayed store_d) to register
deadline = time.time() + 300
last_err = None
while time.time() < deadline:
    try:
        m = scrape('master')
        ok = True
        for role in active_roles:
            exp = int(os.environ['D_STORE' if role in active_d else 'P_STORE'])
            got = m[role + '_segment_total_capacity_bytes']
            if abs(got - exp) >= 1e-6:
                ok = False
                last_err = f'{role}: registered {got:.3f} GiB != expected {exp} GiB'
                break
        if ok:
            break
    except Exception as exc:
        last_err = str(exc)
    time.sleep(3)
else:
    raise SystemExit(f'Timed out waiting for Mooncake Store segments: {last_err}')

(p / 'params.json').write_text(json.dumps({
    'case': os.environ['CASE'],
    'ps': int(os.environ['P_STORE']),
    'p_count': len(active_p),
    'd_count': len(active_d),
    'ds': int(os.environ['D_STORE']),
    'sparse': int(os.environ['SPARSE']),
    'p_dp': int(os.environ.get('P_DP', '1')),
    'd_dp': int(os.environ.get('D_DP', '1')),
    'p_max_num_seqs': int(os.environ['P_MAX_NUM_SEQS']),
    'd_max_num_seqs': int(os.environ['D_MAX_NUM_SEQS']),
    'd_watermark': float(os.environ['D_WATERMARK']),
    'indexer_kv_dtype': os.environ.get('INDEXER_KV_DTYPE', 'bf16'),
    'p_prefix_cache': int(os.environ.get('P_PREFIX_CACHE', '1')),
    'p_max_num_batched_tokens': int(os.environ.get('P_MAX_NUM_BATCHED_TOKENS', '4096')),
    'hosts': [os.environ[k] for k in active_roles],
    'duration_s': float(duration),
    'concurrency': int(concurrency),
    'workload': workload,
    'traces': trace_rel,
    'reuse_decoded_tokens': True if workload == 'openswe' else reuse_decoded,
    'reuse_policy': 'openswe_closed_loop' if workload == 'openswe' else (reuse_policy if reuse_decoded else 'off'),
    'out_scale': 1.0 if workload == 'openswe' else out_scale,
    'out_min': 0 if workload == 'openswe' else out_min,
    'out_max': 0 if workload == 'openswe' else out_max,
    'extra_think_tokens': 0 if workload == 'openswe' else extra_think_tokens,
    'max_seq_tokens': 253952 if workload == 'openswe' else max_seq_tokens,
    'strict_token_ids': True if workload == 'openswe' else strict_token_ids,
    'snapshot_secs': (snapshot_secs or '3600,7200,10800') if workload == 'openswe' else snapshot_secs,
}))

before = sample()
if not allow_warm:
    assert before['master']['allocated'] == 0, 'Restart all containers for cold Store (or set AGENTX_ALLOW_WARM=1)'
assert not (p / 'before.json').exists(), 'Run directory already used'
(p / 'before.json').write_text(json.dumps(before))

tel = subprocess.Popen([sys.executable, '/deploy/tools/telemetry.py', str(p / 'metrics.jsonl')])
try:
    time.sleep(5)
    assert tel.poll() is None, 'telemetry failed to start'
    if workload == 'openswe':
        cmd = [
            sys.executable, '-u', str(openswe_script),
            '--prepared', trace_rel,
            '--out-dir', str(p / 'agentx-client'),
            '--url', f'http://{ip}:8300/v1/completions',
            '--model', 'glm-5',
            '--out-mode', 'trace',
            '--concurrency', str(concurrency),
            '--duration', str(duration),
            '--grace-period', '7200',
            '--request-timeout', '7200',
            '--max-seq-tokens', '253952',
            '--snapshot-secs', snapshot_secs or '3600,7200,10800',
            '--fail-fast',
        ]
    else:
        cmd = [
            sys.executable, '/deploy/tools/replay_agentx.py',
            trace_rel, str(p / 'agentx-client'),
            '--url', f'http://{ip}:8300/v1/completions',
            '--duration', str(duration),
            '--concurrency', str(concurrency),
        ]
        if hard_stop:
            cmd.append('--hard-stop')
        if reuse_decoded:
            cmd.extend([
                '--reuse-decoded-tokens',
                '--reuse-policy', reuse_policy,
                '--tokenizer', tokenizer_path,
            ])
        if strict_token_ids:
            cmd.append('--strict-token-ids')
        if abs(out_scale - 1.0) > 1e-9:
            cmd.extend(['--out-scale', str(out_scale)])
        if out_min > 0:
            cmd.extend(['--out-min', str(out_min)])
        if out_max > 0:
            cmd.extend(['--out-max', str(out_max)])
        if extra_think_tokens > 0:
            cmd.extend(['--extra-think-tokens', str(extra_think_tokens)])
        if max_seq_tokens > 0:
            cmd.extend(['--max-seq-tokens', str(max_seq_tokens)])
        if snapshot_secs:
            cmd.extend(['--snapshot-secs', snapshot_secs])
    alert_path = p / 'logs/fatal-alert.json'
    replay = subprocess.Popen(cmd)
    try:
        while replay.poll() is None:
            if alert_path.is_file():
                alert = json.loads(alert_path.read_text(encoding='utf-8'))
                replay.terminate()
                try:
                    replay.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    replay.kill()
                    replay.wait()
                banner = (
                    '\n' + '=' * 72 + '\n'
                    f"[FATAL] {alert['message']}\n"
                    f"节点: {alert['role']} ({alert['host']}:dp{alert['dp']}) | "
                    f"watermark={alert['watermark']} | SPARSE={alert['sparse_gib']} GiB/DP\n"
                    f"触发请求: {alert['resumed_req_ids']}\n"
                    '已立即中止回放，崩溃前干净数据已保留。\n'
                    + '=' * 72 + '\n'
                )
                sys.stderr.write(banner)
                sys.stderr.flush()
                raise SystemExit(2)
            time.sleep(1.0)
    finally:
        if replay.poll() is None:
            replay.terminate()
            replay.wait()
    if replay.returncode != 0:
        raise subprocess.CalledProcessError(replay.returncode, cmd)
    time.sleep(8)
    (p / 'after.json').write_text(json.dumps(sample()))
    assert tel.poll() is None, 'telemetry sampler died during replay'
finally:
    tel.terminate()
    tel.wait()

for scope, suffix in (('total', ''), ('window', '-window')):
    csv_out = subprocess.check_output([
        sys.executable, '/deploy/tools/summarize_agentx.py', str(p),
        '--scope', scope,
        *(('--details', str(p / 'per-P.json')) if scope == 'total' else ()),
    ], text=True)
    md_out = subprocess.check_output([
        sys.executable, '/deploy/tools/summarize_agentx.py', str(p),
        '--scope', scope, '--markdown',
    ], text=True)
    (p / f'result{suffix}.csv').write_text(csv_out, encoding='utf-8')
    (p / f'result{suffix}.md').write_text(md_out, encoding='utf-8')

print((p / 'result.md').read_text(encoding='utf-8'))
