# 910C-4P2D GLM-5.2 AgentX（Preserved Thinking）2 小时正式压测交接文档

> **文档用途**：面向接手值守、验收或分析结果的同事，完整说明当前 **4P2D `B4P2D / r1`（7200s，c=128）** 正式压测的运行任务、集群与引擎配置、Workload 契约、实时监控方法、产出文件清单及收尾验收步骤。

---

## 一、任务总览：当前在跑什么？

- **压测目标**：在 **6 台 Ascend 910C（Atlas 800T A3，共 96 Die）** 搭建的 **4P2D** PD 分离集群上，使用 **GLM-5.2-w4a8** 模型运行 **2 小时（7200s）+ 128 并发根会话树** 的 **AgentX Preserved Thinking 闭环零延迟压测**，用于评估对称 **3,840 GiB（640 GiB/机）** 双池预算下的端到端吞吐、延迟分位（TTFT / TPOT / ITL / E2E）、双 D 负载均衡、HBM Indexer K / DRAM 主 KV 占用与 Mooncake Store 前缀命中/淘汰表现（并与 SGLang 侧采用完全一致的 `--bench-spec` 回放契约做公平对标）。
- **控制机与路径**：
  - 控制机：`P1 = 61.28.30.27`（账号 `c60040001`）
  - 仓库目录：`/home/c60040001/yxy/910C-3P1D-W2`
  - 后台 `tmux` 会话名：`b4p2d`
- **步骤 8 启动命令**（当前共享 `services/p.sh`、`services/d.sh`、`services/master.sh` 默认已更新为 `--gpu-memory-utilization 0.85`、`--watermark 0.1`、`--eviction_ratio 0.05`；历史 `B4P2D / r1` 初版跑次曾使用 `0.90` / `0.2` / `0.1`，重跑将按当前脚本参数生效）：
  ```bash
  tmux new -s b4p2d
  cd /home/c60040001/yxy/910C-3P1D-W2
  AGENTX_BENCH_SPEC=1 bash agentx.sh B4P2D r1 7200 128
  ```
- **运行阶段与结果目录**：
  - 组别：`B4P2D` | trial：`r1` | 阶段：`perf`（单轮冷启动直接跑 perf，不跑 W2 的 cal/blocks）
  - 结果输出根目录：`/home/c60040001/yxy/910C-3P1D-W2/runs/B4P2D/agentx_r1_d7200_c128/perf/p1/`
  - 预计总耗时：冷启动约 **10–15 分钟**（权重加载 + 512 GiB DRAM/bf16 MemFabric 注册 + ACLGraph 捕图）+ **2 小时（7200s）** 发压窗口 + **数分钟**在途请求自然收尾 + 自动停容器与报表导出。

---

## 二、集群拓扑、节点分工与双池内存预算

### 1. 节点拓扑（4P + 2D = 6 台，共 96 Die）

| 角色 | 业务 IP | 并行配置 | 对外端口 | 运行服务（均在容器 `glm52-3p1d` 内） | 单机内存池预算 |
|---|---|---|---|---|---|
| **P1（控制机）** | `61.28.30.27` | `DP2 × TP8 × EP16` | `8100` / `8300` / `50088` / `50089` | vLLM Prefill、Proxy (`proxy_reliable.py`)、Mooncake Master、压测客户端 (`bench_agentx.py`) | `640 GiB` Mooncake Store |
| **P2** | `61.28.30.26` | `DP2 × TP8 × EP16` | `8100` | vLLM Prefill（内嵌 640 GiB Store） | `640 GiB` Mooncake Store |
| **P3** | `61.28.30.29` | `DP2 × TP8 × EP16` | `8100` | vLLM Prefill（内嵌 640 GiB Store） | `640 GiB` Mooncake Store |
| **P4** | `61.28.30.21` | `DP2 × TP8 × EP16` | `8100` | vLLM Prefill（内嵌 640 GiB Store） | `640 GiB` Mooncake Store |
| **D1 (`d`)** | `61.28.30.30` | `DP4 × TP4 × EP16` | `8200` | vLLM Decode（HiSparse 512 GiB）+ 独立 16-rank Store donor (`store_d.sh`) | `128 GiB` Store + `128×4=512 GiB` HiSparse = `640 GiB` |
| **D2 (`d2`)** | `61.28.30.23` | `DP4 × TP4 × EP16` | `8200` | vLLM Decode（HiSparse 512 GiB）+ 独立 16-rank Store donor (`store_d.sh`) | `128 GiB` Store + `128×4=512 GiB` HiSparse = `640 GiB` |

### 2. 全集群对称双池配额（`cases.tsv` 行：`B4P2D  128  128  640`）

| 内存池 | 计算公式 | 总容量 | 说明 |
|---|---|---:|---|
| **P 侧 Mooncake Store** | `4 台 × 640 GiB` | **2,560 GiB** | 分布在 4 台 P 的 64 个 worker 上（每 worker 40 GiB Host DRAM） |
| **D 侧 Mooncake Store** | `2 台 × 128 GiB` | **256 GiB** | 由双 D 独立 `store.py` 16-rank donor 提供（已开启双 D 16 Die `device-share`） |
| **Mooncake Store 合计** | `2,560 + 256` | **2,816 GiB** | 全局共享外部前缀缓存池（通过 `P1:50088` Master 统一管理） |
| **D 侧 HiSparse 主 KV 池** | `2 台 × 4 DP × 128 GiB` | **1,024 GiB** | Host DRAM 存放 78 层 BF16 MLA 主 KV，NPU HBM 存放 21 层 Indexer K |
| **全集群总预算** | `6 台 × 640 GiB` | **3,840 GiB (3.75 TiB)** | 每台节点严格对称 640 GiB |

### 3. 软硬件基线

- **模型权重**：宿主机 `/home/caofei/GLM-5.2-w4a8` → 容器只读挂载 `/models/glm-q`，API 服务名 `glm-5`
- **宿主机驱动**：6 台统一 `Ascend Driver 26.1.3`（且双 D `.30`/`.23` 已开启 16 Die `npu-smi device-share`）
- **Docker 镜像**：`sha256:b3c4ed45ab4433bda7a306fdaabdd33481d32df9fd41b54dc0c6066602c34fc6`
- **软件栈**：vLLM `0.30.0` + vLLM-Ascend `0.30.1` + Mooncake `0.3.13`（`protocol=ascend`）+ MemFabric `1.3.1` 4T 补丁（`/deploy/upgrades/memfabric/enable_4t.sh`）

---

## 三、P 端、D 端与 Proxy 关键引擎参数

### 1. Prefill 引擎（`services/p.sh`，4 台一致）

| 参数 | 配置值 | 说明 |
|---|---|---|
| 并行拓扑 | `--data-parallel-size 2 --tensor-parallel-size 8 --enable-expert-parallel` | `DP2 × TP8 × EP16`，单机 16 Die |
| 精度配置 | `--quantization ascend --dtype bfloat16 --kv-cache-dtype bfloat16` | 权重 W4A8，主 KV 为 BF16 |
| Indexer K 精度 | `--attention-config '{"indexer_kv_dtype":"bf16"}'` | `INDEXER_KV_DTYPE=bf16` |
| 上下文与调度 | `--max-model-len 256000 --max-num-seqs 16 --max-num-batched-tokens 4096 --block-size 128` | 开启 `--enable-chunked-prefill` 与 `--enforce-eager` |
| HBM 上限 | `--gpu-memory-utilization 0.85` | 预留 15% HBM 给运行时与通信（历史 `r1` 初版曾用 `0.90`） |
| P 本地 HBM APC | `P_PREFIX_CACHE`（`0`=`--no-enable-prefix-caching` / `1`=`--enable-prefix-caching`） | 以冒烟验证结论为准，运行后在 `params.json` 的 `p_prefix_cache` 字段可查 |
| KV 传输连接器 | `MultiConnector` = `SfaRemoteD2HConnector (kv_producer, memfabric/sdma, kv_port=27000)` + `AscendStoreConnector (mooncake, kv_both)` | 负责把主 KV 推给 D，并读写全局 Mooncake Store |
| 启动超时 | `VLLM_ENGINE_READY_TIMEOUT_S=1800` | 防止冷加载超时 |

### 2. Decode 引擎（`services/d.sh` + `services/store_d.sh`，D1/D2 一致）

| 参数 | 配置值 | 说明 |
|---|---|---|
| 并行拓扑 | `--data-parallel-size 4 --tensor-parallel-size 4 --enable-expert-parallel` | `DP4 × TP4 × EP16`，2 台 D 合计 **8 个 DP 引擎** |
| 精度配置 | `--quantization ascend --dtype bfloat16 --kv-cache-dtype bfloat16`、`indexer_kv_dtype=bf16` | 主 KV `bfloat16`，Indexer K `bf16` |
| 并发与水位 | `--max-num-seqs 16 --watermark 0.1 --gpu-memory-utilization 0.85 --max-num-batched-tokens 2048 --block-size 128` | 2 台 D × 4 DP × 16 = **128 物理 decode 槽**；逻辑 KV 达 90% 触发水位准入限制（历史 `r1` 初版曾用 `0.90 / watermark 0.2`） |
| ACLGraph 捕图 | `cudagraph_mode=FULL_DECODE_ONLY`, `cudagraph_capture_sizes=[1, 2, 4, 8, 16]` | 加速小/中 batch 解码 |
| HiSparse 卸载 | `enabled=true, use_fused_overlap=true, topk_buffer_size=4096, dram_size_per_dp_GB=128, keep_device_kv_cache=false` | 主 KV 放 Host DRAM（单 DP 128 GiB），HBM 只存 Indexer K 和 4096 热缓冲 |
| KV 连接器与缓存 | `SfaRemoteD2HConnector (kv_consumer, memfabric/sdma, kv_port=28000)` + `--enable-prefix-caching` | 从 P 拉取 KV；不回写 Mooncake Store |
| D Store Donor | `store_d.sh` → `store.py`（等 `D:8200/health` 通过后拉起 16 rank） | 向 Master 注册 `128 GiB`（8 GiB/rank）；需宿主机已开 `device-share` |
| 启动超时 | `VLLM_ENGINE_READY_TIMEOUT_S=1800` | 覆盖冷加载 + 512 GiB DRAM/bf16 注册 + 捕图耗时 |

### 3. 调度代理（`services/proxy.sh` → `tools/proxy_reliable.py`）

- 监听 `P1 (61.28.30.27):8300`，后端挂载 **4 台 P（`:8100`）+ 2 台 D（`:8200`）**，`--max-retries 1`。
- 已修复 SSE 纯换行分包丢弃导致的 `LineTooLong` 问题，并在 P 侧 prefill 请求中自动剔除 `return_token_ids`。

---

## 四、Workload 详细说明（AgentX + `AGENTX_BENCH_SPEC=1` 统一契约）

### 1. 数据集与回放调度

- **原始轨迹**：`semianalysisai/cc-traces-weka-062126-256k`（容器内路径 `/deploy/data/traces.jsonl`，真实多轮 Coding Agent 会话树，含主对话轮次、工具调用与并发 subagent 分支，块大小 `block_size=64`，局部块哈希 `hash_id_scope=local`）。
- **回放客户端**：`tools/replay_agentx.py`（由 `tools/bench_agentx.py` 在 P1 容器内拉起，同时 `tools/telemetry.py` 每 2 秒采集全部 4P + 2D + Mooncake Master 的 Prometheus 指标写入 `metrics.jsonl`）。
- **并发与时间盒**：
  - **零延迟回放（`ignore_trace_delays=true`）**：忽略原轨迹中的人工/工具等待时间，上一轮返回后立即发下一轮，完整保留每棵树内的顺序依赖与并发 subagent 批次。
  - **并发度 `c=128`**：同时维持 128 棵活跃根会话树（若某棵树触发并发 subagent，瞬时在途 HTTP 请求数可能略高于 128）。
  - **窗口时长 `7200s`（2 小时）**：从第 1 条请求发出记 `t0`，到 `t0 + 7200s` 停止新发请求，**不强杀在途请求（`hard_stop=false`）**，等待所有在途请求自然完成后结束（同时保留严格 7200s 窗内口径 `window` 与含收尾全量口径 `total`）。
  - **请求协议**：`POST http://61.28.30.27:8300/v1/completions`，输入为整数 token ID 数组，`temperature=0`，`ignore_eos=true`，`min_tokens = max_tokens = target_out`，`stream=true`，`stream_options.include_usage=true`，`return_token_ids=true`。

### 2. `AGENTX_BENCH_SPEC=1` 展开的统一 Preserved Thinking 契约

在命令前加 `AGENTX_BENCH_SPEC=1` 时，`agentx.sh` 会自动展开以下 8 个参数（与 SGLang 侧跑 `replay_agentx.py --bench-spec` 完全等价）：

| 环境变量 / 参数 | 生效值 | 具体规则与作用 |
|---|---|---|
| `AGENTX_REUSE_DECODED` | `1` | 开启闭环解码 token 复用，向 D 请求 `return_token_ids: true` 获取真实解码出的整数 token IDs |
| `AGENTX_REUSE_POLICY` | `spec` | **统一 Preserved Thinking 拼接规则**：当下一轮原始前缀完全包含上一轮（`H_shared == len(P_raw_t)`）时，令 `Prompt_{t+1} = (Prompt_t + Y_t) + DeltaU_{t+1}`（把上一轮真实 `prompt + 解码输出 Y_t` 原样保留，再拼上本轮新增用户/工具尾段 `DeltaU`，若 `DeltaU` 为空取原始末尾 64 tok）；若总长超限先裁 `DeltaU`，仍超则回退 `P_raw_{t+1}`；若发生上下文回退（`H_shared < len(P_raw_t)`）直接用 `P_raw_{t+1}` |
| `AGENTX_OUT_SCALE` | `3.0` | 非零目标输出长度先乘以 `3.0`（模拟更重思维链输出；历史 `r1` 初版曾用 `2.0`） |
| `AGENTX_OUT_MIN` | `1024` | 非零输出缩放后下限钳位为 `1024` tokens |
| `AGENTX_OUT_MAX` | `10240` | 非零输出缩放后上限钳位为 `10240` tokens（即 `target_out = min(10240, max(1024, round(raw_out * 3)))`，原 `out<=0` 钳位为 `1`；历史 `r1` 初版曾用 `4096`） |
| `AGENTX_MAX_SEQ_TOKENS` | `253952` | 单条请求 `len(prompt) + target_out <= 253,952` 安全护栏（比 `max_model_len=256000` 留出 2048 tokens 余量） |
| `AGENTX_STRICT_TOKEN_IDS` | `1` | **严格校验**：强制服务端在 SSE `choices[].token_ids` 返回精确整数 token ID 且总数严格等于 `target_out`（禁止本地 tokenizer 近似回退）；TTFT、ITL 和流式输出吞吐严格锚定在非空 `token_ids` 帧上 |
| `AGENTX_SNAPSHOT_SECS` | `3600,5400,7200` | 在发压第 **1h（3600s）、1.5h（5400s）、2h（7200s）** 自动落盘中间统计快照，便于观察稳态漂移与对比 |

---

## 五、值守与实时监控操作（全部在控制机 `61.28.30.27` 执行）

### 1. 查看前台 `tmux` 压测进度
```bash
tmux attach -t b4p2d
```
> **重要**：看完退出 `tmux` 请按 **`Ctrl+b` 松手后再按 `d`**（detach 挂后台），**千万不要按 `Ctrl+c`**，否则会直接中断压测！

### 2. 新开终端看实时大盘（推荐，每 5s 刷新，安全按 `Ctrl+c` 退出）
```bash
cd /home/c60040001/yxy/910C-3P1D-W2
sudo bash watch.sh --fetch-dlog
```
看板关键观测项：
- **引擎状态**：`P1..P4:200 | D1:200 | D2:200 | Proxy:200`
- **AgentX & Thinking**：已完成数、在途数（峰）、失败数（应为 `0`）、`复用轮次` 与 `来源 vllm_return_token_ids`
- **吞吐与延迟**：总输出 `tok/s` 与近 60s 稳态 `tok/s`、TTFT / TPOT / E2E 均值与 P50/P90/P95/P99
- **双 D 负载与 KV**：`D1/D2` 各自 `DP0..DP3` 的 Running BS、逻辑 KV%、容量等待 `w`、DRAM 主 KV 与 HBM `[bf16]` Indexer K 占用
- **前缀命中与 Store**：4 台 P 各自的本地 HBM 命中 vs Mooncake 外部命中、P Store（/2560 GiB）与 D Store（/256 GiB）占用

### 3. 查看任意节点/组件实时日志
```bash
cd /home/c60040001/yxy/910C-3P1D-W2
bash logs.sh d          # D1 (.30) 引擎日志
bash logs.sh d2         # D2 (.23) 引擎日志
bash logs.sh store-d    # D1 (.30) 128G Store donor 日志
bash logs.sh store-d2   # D2 (.23) 128G Store donor 日志
bash logs.sh p1         # P1 (.27) 引擎日志（p2/p3/p4 同理）
bash logs.sh proxy      # Proxy 路由日志
bash logs.sh master     # Mooncake Master 日志
```

### 4. 若需手动紧急停服（仅在确认异常中止时使用）
```bash
cd /home/c60040001/yxy/910C-3P1D-W2
bash stop.sh
```
*(只停止带 `experiment=glm52-3p1d` 标签的本实验容器，不影响节点其他作业。)*

---

## 六、跑完后的自动产出文件与交接验收清单

### 1. 自动产出目录与文件说明

主目录：`/home/c60040001/yxy/910C-3P1D-W2/runs/B4P2D/agentx_r1_d7200_c128/perf/p1/`

| 文件路径（相对主目录） | 内容说明 | 用途 |
|---|---|---|
| `detailed-report-window.md` | **严格 7200s 窗内**详细中文 Markdown 报告 | **对外汇报/横向对标首选**（含 Thpt、TTFT/TPOT/ITL/E2E、BS、双 D 各 DP 负载、命中率拆解、Store 占用、DRAM/HBM 占用、闭环 Thinking 统计） |
| `detailed-report.md` | **含收尾全量**详细中文 Markdown 报告 | 与窗内口径对照核验 |
| `detailed-metrics.json` / `detailed-metrics.csv` | 结构化全指标 JSON / 扁平 CSV | 方便画图或拼多组对比表 |
| `agentx-client/snapshot_3600s.json` | 第 1 小时（3600s）客户端指标快照 | 检查 1h/1.5h/2h 吞吐与 ITL 稳态趋势 |
| `agentx-client/snapshot_5400s.json` | 第 1.5 小时（5400s）客户端指标快照 | 同上 |
| `agentx-client/snapshot_7200s.json` | 第 2 小时（7200s）客户端指标快照 | 同上 |
| `agentx-client/summary.json` | 客户端完整汇总（含 `in_window`、`total_including_drain`、`snapshots`、`thinking_replay`） | 核验 `reuse_policy=spec`、失败数、`token_id_sources` |
| `agentx-client/events.jsonl` | 逐请求 `send`/`done`/`error` 原始时间线 | 事后精细分桶分析与问题排查 |
| `result-window.md` / `result.md`（及 `.csv`） | 17 列精简汇总表（窗内 / 含收尾） | 快速查看核心指标 |
| `per-P.json` | 4 台 P 各自查询量、本地/外部命中、排队、Store 占用 | 排查 P 侧负载均衡 |
| `params.json` | 本次运行的全部固化配置（含 `p_prefix_cache`、`indexer_kv_dtype`、`bench_spec` 参数） | 复现与审计依据 |
| `metrics.jsonl` / `before.json` / `after.json` | 每 2s 一次的 4P+2D+Master Prometheus 时序采集 | 绘时间序列曲线 |
| `d-kv-summary.log` / `d2-kv-summary.log` | 停服前从 D1/D2 提取的 KV/HBM/DRAM 规划与迭代日志摘要 | HBM/DRAM 瓶颈判定原始证据 |
| `runs/summary_agentx_r1_d7200_c128.md` | 跨组自动汇总表（位于 `runs/` 根目录） | 多组对比 |

### 2. 跑完交接验收 6 项核对

压测结束（`tmux` 内打印 `Detailed MD:` 且 6 台容器已自动 `down`）后，按下面命令做最后验收：

```bash
cd /home/c60040001/yxy/910C-3P1D-W2
cat runs/B4P2D/agentx_r1_d7200_c128/perf/p1/detailed-report-window.md
```

逐项核对以下 6 点即算交付合格：
1. **容器已清空**：6 台节点均无残留 `glm52-3p1d` 容器（`agentx.sh` 跑完会自动执行 `node.sh down`）。
2. **零失败 / 严格契约**：`失败请求 = 0`，`thinking_replay` 显示 `policy=spec, out_scale=3.0, out_min=1024, out_max=10240, max_seq=253952, strict_token_ids=True`，`来源` 100% 为 `vllm_return_token_ids`。
3. **拓扑与配额吻合**：报告顶部显示 `4P(DP2xTP8)+2D(DP4xTP4)`、`总预算 3840 GiB`（P Store `2560 GiB` + D Store `256 GiB` + D Sparse `1024 GiB`），以及确认 `params.json` 中的 `p_prefix_cache` 最终取值。
4. **双 D 与 4P 均正常承压**：`per-P.json` 中 P1–P4 均有查询量与 Store 占用；双 D（D1/D2）8 个 DP 均有解码请求与 KV 占用。
5. **三份中间快照齐全**：确认 `agentx-client/snapshot_3600s.json`、`snapshot_5400s.json`、`snapshot_7200s.json` 均非空可读。
6. **精确 HBM/DRAM 证据归档**：确认 `d-kv-summary.log` 与 `d2-kv-summary.log` 均已生成并记录了 `indexer_kv_dtype=bf16` 与 `Sparse KV offload memory plan`；若需单独核验 D1/D2，可跑：
   ```bash
   /home/miniconda3/bin/python3 tools/analyze_indexer_kv.py --role d
   /home/miniconda3/bin/python3 tools/analyze_indexer_kv.py --role d2
   ```

### 3. 一键生成深度分析报告（P/D 排队、PD 主 KV 重复量、Store 淘汰与分时段趋势）

```bash
cd /home/c60040001/yxy/910C-3P1D-W2
git fetch origin
git checkout origin/main -- tools/analyze_run_deep.py
sudo chown -R $(id -u):$(id -g) runs
sudo chmod -R a+rX runs
P=runs/B4P2D/agentx_r1_d7200_c128/perf/p1
python3 tools/analyze_run_deep.py $P --out-dir $P/deep
cat $P/deep/deep-analysis-window.md
```

*(同时生成 `$P/deep/deep-analysis-window.json` 与 `$P/deep/timeline-buckets.csv`；看含收尾全量可加 `--scope total`。)*
