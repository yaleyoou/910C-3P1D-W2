# 910C-4P2D GLM-5.2 AgentX（Preserved Thinking）一键启动命令手册

> **节点规划（6 台 Atlas 800T A3，共 96 Die，驱动 `26.1.3`）**：
> - **Prefill（4 台，`DP2 × TP8 × EP16`，每台 `P_STORE = 640 GiB`）**：`P1=61.28.30.27`（控制机）、`P2=61.28.30.26`、`P3=61.28.30.29`、`P4=61.28.30.21`
> - **Decode（2 台，`DP4 × TP4 × EP16`，每台 `D_sparse = 128×4 = 512 GiB` + `D_store = 128 GiB` = `640 GiB`）**：`D1=61.28.30.30`、`D2=61.28.30.23`
> - **全集群对称预算**：`6 × 640 GiB = 3,840 GiB (3.75 TiB)`（`2,816 GiB Mooncake Store + 1,024 GiB HiSparse`）
> - **精度与回放契约**：主 KV `bfloat16`、Indexer K `bf16`；`AGENTX_BENCH_SPEC=1` 自动启用 Preserved Thinking 统一契约（`reuse=spec`、`out=min(10240,max(1024,raw*3))`、`max_seq=253952`、`strict-token-ids`、`3600/5400/7200s` 快照）。

## 6 TiB 配额组 `B4P2D_6T`（P 每机 1 TiB Store + D 每 DP 256 GiB HiSparse，max-num-seqs=20）

沿用已有的六节点 `cluster.env`，四台 P 为 `DP2 × TP8`，两台 D 为 `DP4 × TP4`，Indexer K 为 BF16。

| 配置 | 生效值 |
|---|---|
| P 本地 HBM 前缀缓存 | 开启（`P_PREFIX_CACHE=1`） |
| P 的 chunked prefill token 预算 | 每 DP 每步 8192 |
| P / D 单 DP 并发与捕图 | `--max-num-seqs 20`（2D×4DP=**160 decode 槽**，4P×2DP=**160 prefill 槽**）；D 端 `cudagraph_capture_sizes=[1, 2, 4, 8, 16, 20]` |
| P / D 的 HBM 利用率上限 | P 侧 `--gpu-memory-utilization 0.9`，D 侧 `--gpu-memory-utilization 0.85` |
| Mooncake Store（P 侧） | **每台 P 1024 GiB (1 TiB)**，四台合计 **4096 GiB (4 TiB)**；淘汰水位 `0.9`，单次淘汰比例 `0.05` |
| D 的 HiSparse 主 KV 池 | **每 DP 256 GiB**，每台 D（DP4）**1024 GiB (1 TiB)**，两台合计 **2048 GiB (2 TiB)**；`keep_device_kv_cache=false`，`--watermark 0.1` |
| D 的 Mooncake Store | 0 GiB |
| AgentX Preserved Thinking | `AGENTX_BENCH_SPEC=1`：`reuse=spec`、`out_scale=3.0`、`out_min=1024`、`out_max=10240`、`max_seq=253952`、`strict_ids=1` |

两池配置配额合计 **6144 GiB (6 TiB)**（`4 TiB P Mooncake Store + 2 TiB D HiSparse DRAM`）。`B4P2D_6T` 在 `cases.tsv` 内自带 `D_max_num_seqs=20` 覆盖，沿用现有 `cluster.env` 即可自动生效。

## 3 TiB 配额组 `B4P2D_3T`

沿用已有的六节点 `cluster.env`，四台 P 为 `DP2 × TP8`，两台 D 为 `DP4 × TP4`，Indexer K 为 BF16。

| 配置 | 生效值 |
|---|---|
| P 本地 HBM 前缀缓存 | 开启（`P_PREFIX_CACHE=1`） |
| P 的 chunked prefill token 预算 | 每 DP 每步 8192 |
| P / D 的 HBM 利用率上限 | P 侧 `--gpu-memory-utilization 0.9`，D 侧 `--gpu-memory-utilization 0.85` |
| Mooncake Store | 每台 P 384 GiB，四台合计 1536 GiB；淘汰水位 `0.9`，单次淘汰比例 `0.05` |
| D 的 HiSparse 主 KV 池 | 每 DP 192 GiB，每台 768 GiB，两台合计 1536 GiB；`keep_device_kv_cache=false`，`--watermark 0.1` |
| D 的 Mooncake Store | 0 GiB |

两池配置配额合计 3072 GiB（3 TiB）。实际主 KV 池容量由 D 启动时的 memory plan 给出。
组内设置优先于 `cluster.env` 的 P Store、P 前缀缓存和 P token 预算。启动时各 P 会打印生效的 `p_apc` 和 `p_batched_tokens`，运行参数还会写入 `params.json`。

在 P1（`.27`）的 Bash 中整段粘贴下面的命令。它沿用现有六节点 `cluster.env`，更新脚本并同步，启动 160 并发、14400 秒（4 小时）的 `B4P2D_6T` 正式回放。每次运行按时间生成独立的 trial 目录。4 小时发压窗口结束后，客户端等待在途请求完成。

```bash
(
  set -e
  cd /home/c60040001/yxy/910C-3P1D-W2
  git fetch origin main
  files=(
    agentx.sh bench.sh case.sh cases.tsv
    node.sh logs.sh sync_code.sh watch.sh
    setup_nodes.sh stop.sh services/ tools/ dhook/ RUN_4P2D.md
  )
  git checkout FETCH_HEAD -- "${files[@]}"
  bash sync_code.sh
  export AGENTX_BENCH_SPEC=1
  export AGENTX_SNAPSHOT_SECS=3600,7200,10800,14400
  trial="r4h_$(date +%Y%m%d_%H%M%S)"
  bash agentx.sh B4P2D_6T "$trial" 14400 160
)
```

如需先做 120 秒、32 并发冒烟，把上面最后一条 `bash agentx.sh` 命令替换为下行。在另一终端用 `bash logs.sh p1` 查看 `Available KV cache memory` 和 `NPU KV cache size`，确认 P 端支持配置的 256000 token 上下文。

```bash
  bash agentx.sh B4P2D_6T "smoke_$trial" 120 32
```

---

## 步骤 1：在控制机 `61.28.30.27 (P1)` 更新最新脚本

```bash
cd /home/c60040001/yxy/910C-3P1D-W2
git fetch origin
git checkout origin/main -- agentx.sh bench.sh case.sh cases.tsv dhook/ logs.sh node.sh services/ setup_nodes.sh stop.sh sync_code.sh tools/ watch.sh
```

---

## 步骤 2：打通 `.27 -> .23`（及 `.21`）SSH 免密

先尝试直接分发公钥（在 `.27` 执行）：

```bash
ssh-copy-id -o StrictHostKeyChecking=accept-new c60040001@61.28.30.23
```

若 `.23` 禁用了密码 SSH：
1. 在 `.27` 查看公钥并复制整行：
```bash
cat ~/.ssh/id_ed25519.pub
```
2. 登录到 `.23`（`c60040001` 用户）追加公钥：
```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
echo '粘贴刚才复制的公钥整行' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```
3. 回到 `.27` 验证 6 台全部免密互通：
```bash
for ip in 61.28.30.27 61.28.30.26 61.28.30.29 61.28.30.21 61.28.30.30 61.28.30.23; do
  echo -n "$ip -> "
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$ip" hostname
done
```

---

## 步骤 3：6 机预检（驱动 `26.1.3` + 可用内存 + 权重 SHA256）

在 `.27` 执行（输入一次共享 `sudo` 密码即可检查全部 6 台）：

```bash
read -rsp "sudo password: " PW && echo
for ip in 61.28.30.27 61.28.30.26 61.28.30.29 61.28.30.21 61.28.30.30 61.28.30.23; do
  echo "=== $ip ==="
  printf '%s\n' "$PW" | ssh -o BatchMode=yes "$ip" 'sudo -k -S -p "" bash -c "head -n1 /usr/local/Ascend/driver/version.info; free -h | grep Mem:; sha256sum /home/caofei/GLM-5.2-w4a8/config.json /home/caofei/GLM-5.2-w4a8/tokenizer.json"'
done
unset PW
```

核对：
- 6 台驱动均为 `Version=26.1.3`；
- 6 台 `config.json` 与 `tokenizer.json` 的 SHA256 完全一致；
- 每台可用内存充裕（`P` 需 `> 750 GiB`，`D` 需 `> 1 TiB`）。

---

## 步骤 4：写入 6 机 `4P2D` 配置文件 `cluster.env`

在 `.27` 仓库根目录执行（先设 `P_PREFIX_CACHE=0` 验证 P 端能否关闭本地 HBM APC）：

```bash
cat > cluster.env <<'EOF'
P1=61.28.30.27
P2=61.28.30.26
P3=61.28.30.29
P4=61.28.30.21
D=61.28.30.30
D2=61.28.30.23
IFACE=auto
MODEL_DIR=/home/caofei/GLM-5.2-w4a8
IMAGE=sha256:b3c4ed45ab4433bda7a306fdaabdd33481d32df9fd41b54dc0c6066602c34fc6
P_STORE=640
P_DP=2
D_DP=4
P_MAX_NUM_SEQS=20
D_MAX_NUM_SEQS=20
INDEXER_KV_DTYPE=bf16
P_PREFIX_CACHE=0
EOF
```

---

## 步骤 5：同步 6 台节点并确保双 D 开启 `device-share`

### 情况 A：`.21` 或 `.23` 尚未导入镜像 / `upgrades/`（推荐首次执行）

```bash
bash setup_nodes.sh
```
*(自动同步代码、镜像、并行 `docker load`、在 `.30` 和 `.23` 上开启 16 Die `device-share` 并完成全节点体检)*

### 情况 B：6 台镜像和 `upgrades/` 都已就绪（1 秒同步）

```bash
bash sync_code.sh
```

`B4P2D` 配置了 `D_STORE=128 > 0`，**两台 D（`61.28.30.30` 和 `61.28.30.23`）都必须开启 `device-share`**（开之前先确认没有占用卡的容器，可先在 `.27` 跑 `bash stop.sh`）。分别登录 `.30` 和 `.23`：

```bash
ssh 61.28.30.30
```
```bash
ssh 61.28.30.23
```

在两台 D 上分别执行以下短命令（确认最后一行输出为 `true` / `Enabled`）：

```bash
sudo -i
S=/usr/local/bin/npu-smi
for c in {0..7}; do
for i in 0 1; do
echo y | $S set -t device-share -i $c -c $i -d 1
done
done
$S info -t device-share -i 0 -c 0
exit
```

*(开跑前如担心有旧容器残留，可先在 `.27` 执行 `bash stop.sh` 清空全部 6 台)*

---

## 步骤 6：120s 冒烟验收（核验四项回执）

```bash
AGENTX_BENCH_SPEC=1 bash agentx.sh B4P2D smoke4p2d 120 32
```

**如果 `P_PREFIX_CACHE=0` 导致 P 报错，或冒烟报告中 Mooncake 外部命中率掉为 `0%`**：
说明 `AscendStoreConnector` 强依赖 P 端 `--enable-prefix-caching` 计算块哈希。执行下面命令切回 `P_PREFIX_CACHE=1` 并重跑冒烟（后续报告会自动拆分单列本地 HBM 命中率与 Mooncake 外部命中率）：

```bash
bash stop.sh
sed -i 's/^P_PREFIX_CACHE=.*/P_PREFIX_CACHE=1/' cluster.env
bash sync_code.sh
AGENTX_BENCH_SPEC=1 bash agentx.sh B4P2D smoke4p2d_apc1 120 32
```

---

## 步骤 7：提取四项回执证据

```bash
/home/miniconda3/bin/python3 tools/analyze_indexer_kv.py --role d
/home/miniconda3/bin/python3 tools/analyze_indexer_kv.py --role d2
```

查看冒烟完整窗口报告（若重跑了 `smoke4p2d_apc1`，把目录名换为 `agentx_smoke4p2d_apc1_d120_c32`）：

```bash
cat runs/B4P2D/agentx_smoke4p2d_d120_c32/perf/p1/detailed-report-window.md
```

核验回执四项：
1. `analyze_indexer_kv.py` 显示 `indexer_kv_dtype=bf16` 及实测 HBM/DRAM 规划行；
2. 确认 `P_PREFIX_CACHE` 最终取值（`0` 或 `1`）；
3. 报告顶部 `闭环 Thinking 解码复用` 显示 `来源 {'vllm_return_token_ids': ...}` 且 `失败请求 = 0`；
4. `4P(DP2xTP8)+2D(DP4xTP4)`、`总预算 3840 GiB`、`D Store 128 GiB × 2 = 256 GiB` 全部正常注册且双 D 均有请求。

---

## 步骤 8：启动正式 2 小时（`7200s`，`c=128`）压测

建议先开 `tmux`（防止 SSH 断开中断压测）：

```bash
tmux new -s b4p2d
cd /home/c60040001/yxy/910C-3P1D-W2
AGENTX_BENCH_SPEC=1 bash agentx.sh B4P2D r1 7200 128
```

*(跑完后自动产出：`detailed-report-window.md`、`detailed-report.md`、`detailed-metrics.json/csv`、`agentx-client/snapshot_3600s.json`、`snapshot_5400s.json`、`snapshot_7200s.json`)*

---

## 步骤 9：实时监控、看日志与停服

另开终端登录 `.27`：

```bash
cd /home/c60040001/yxy/910C-3P1D-W2

# 实时看板（每 2s 刷新，支持 4P2D、双 D 各 DP 负载、Batch/HBM/DRAM Tag 命中）
bash watch.sh --fetch-dlog
```

查看任意节点/服务日志：

```bash
bash logs.sh d          # D1 (.30) 引擎日志
bash logs.sh d2         # D2 (.23) 引擎日志
bash logs.sh store-d    # D1 (.30) Store donor 日志
bash logs.sh store-d2   # D2 (.23) Store donor 日志
bash logs.sh p1         # P1 (.27) 引擎日志（p2/p3/p4 同理）
bash logs.sh proxy      # Proxy 路由日志
bash logs.sh master     # Mooncake Master 日志
```

一键安全停止全部 6 台节点容器：

```bash
bash stop.sh
```

---

## 步骤 10：跑完后一键深度数据分析（P/D 排队、PD 数据重复量、淘汰与分时段趋势）

跑完后在控制机 `.27` 执行以下短命令（先修复容器 `root` 创建目录的当前用户权限，再运行 `tools/analyze_run_deep.py`）：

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

- 产出文件位于 `$P/deep/`：
  - `deep-analysis-window.md`（完整中文深度分析报告：双口径对比、P/D 排队与容量等待全分位、TTFT Little's Law 归因、8-DP 负载均衡、PD 主 KV 重复量、Store 溢出/淘汰与锯齿回落、双 D HBM/DRAM 效率、输入长度/分支/Thinking 拆解、每 15 分钟稳态趋势表、失败明细）
  - `deep-analysis-window.json`（全结构化 JSON）
  - `timeline-buckets.csv`（每 15 分钟分时段 CSV，可直接画图）
- 可选参数：含收尾全量加 `--scope total`；自定义分桶粒度加 `--bucket-min 10`；省略 `$P` 默认自动分析最新一轮。

---

## 附录：SGLang 侧共用同一份独立回放脚本

可直接把仓库中的 `tools/replay_agentx.py` 发给 SGLang 侧（仅依赖 Python 标准库 + `aiohttp`，零 vLLM 依赖），对准 SGLang 统一入口执行：

```bash
python3 replay_agentx.py traces.jsonl ./sglang_out \
  --url http://<SGLANG_ROUTER_IP>:<PORT>/v1/completions \
  --model glm-5 \
  --duration 7200 \
  --concurrency 128 \
  --bench-spec
```
