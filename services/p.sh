#!/usr/bin/env bash
set -e
export TRITON_CACHE_DIR=/root/.cache/triton

source /usr/local/Ascend/ascend-toolkit/set_env.sh
source /usr/local/Ascend/nnal/atb/set_env.sh
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
unset ASCEND_ENABLE_USE_FABRIC_MEM ASCEND_USE_ASYNC_TRANSFER
export VLLM_HOST_IP=$NODE_IP HCCL_IF_IP=$NODE_IP
export GLOO_SOCKET_IFNAME=$IFACE TP_SOCKET_IFNAME=$IFACE HCCL_SOCKET_IFNAME=$IFACE
export HCCL_IF_BASE_PORT=52000 ASCEND_BASE_PORT=20000
export ASCEND_CONNECT_TIMEOUT=10000 ASCEND_TRANSFER_TIMEOUT=10000
export HCCL_BUFFSIZE=200 OMP_NUM_THREADS=1 OMP_PROC_BIND=false
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export PYTHONHASHSEED=0 ACL_OP_INIT_MODE=1
export VLLM_ENGINE_READY_TIMEOUT_S=${VLLM_ENGINE_READY_TIMEOUT_S:-1800}
export ASCEND_LOCAL_COMM_RES='' ASCEND_BUFFER_POOL=4:8 ASCEND_GLOBAL_RESOURCE_CONFIG='{}'
export MOONCAKE_CONFIG_PATH=/run-data/mooncake.json
export no_proxy='*' NO_PROXY='*'

# Per-node GiB divided among TP16 workers.
cat > /run-data/mooncake.json <<EOF
{
  "metadata_server": "P2PHANDSHAKE",
  "protocol": "ascend",
  "device_name": "",
  "master_server_address": "$P1:50088",
  "global_segment_size": $((P_STORE * 1024 * 1024 * 1024 / 16)),
  "local_buffer_size": 0,
  "preferred_segment": false,
  "prefer_alloc_in_same_node": true
}
EOF

mkdir -p /run-data/logs
source /deploy/upgrades/memfabric/enable_4t.sh
exec > /run-data/logs/p.log 2>&1

P_DP=${P_DP:-1}
P_TP=$((16 / P_DP))
P_MAX_NUM_SEQS=${P_MAX_NUM_SEQS:?}
INDEXER_KV_DTYPE=${INDEXER_KV_DTYPE:-bf16}
QUANTIZATION=${QUANTIZATION:-ascend}
P_PREFIX_CACHE=${P_PREFIX_CACHE:-1}
P_MAX_NUM_BATCHED_TOKENS=${P_MAX_NUM_BATCHED_TOKENS:-4096}
apc_flag=--enable-prefix-caching
if [[ $P_PREFIX_CACHE == 0 ]]; then
  apc_flag=--no-enable-prefix-caching
fi
dp_args=()
if ((P_DP > 1)); then
  dp_args=(--data-parallel-address "$NODE_IP" --data-parallel-rpc-port 29540)
fi
exec vllm serve /models/glm-q \
    --host $NODE_IP \
    --port 8100 \
    --served-model-name glm-5 \
    --additional-config '{"ascend_log_path": "/dev/shm/glm52-ascend-logs"}' \
    --tensor-parallel-size "$P_TP" \
    --data-parallel-size "$P_DP" \
    "${dp_args[@]}" \
    --pipeline-parallel-size 1 \
    --enable-expert-parallel \
    --distributed-executor-backend mp \
    --quantization "$QUANTIZATION" \
    --dtype bfloat16 \
    --kv-cache-dtype bfloat16 \
    --attention-config '{"indexer_kv_dtype":"'"$INDEXER_KV_DTYPE"'"}' \
    --max-model-len 256000 \
    --max-num-seqs "$P_MAX_NUM_SEQS" \
    --max-num-batched-tokens "$P_MAX_NUM_BATCHED_TOKENS" \
    --block-size 128 \
    --gpu-memory-utilization 0.9 \
    --enable-chunked-prefill \
    "$apc_flag" \
    --enable-logging-iteration-details \
    --enforce-eager \
    --generation-config vllm \
    --trust-remote-code \
    --seed 0 \
    --kv-transfer-config '{
        "kv_connector": "MultiConnector",
        "kv_role": "kv_producer",
        "engine_id": "prefill-'"$ROLE"'",
        "kv_connector_extra_config": {
            "connectors": [
                {
                    "kv_connector": "SfaRemoteD2HConnector",
                    "kv_role": "kv_producer",
                    "kv_port": 27000,
                    "kv_connector_extra_config": {
                        "transfer_backend": "memfabric",
                        "memfabric_transfer_protocol": "sdma"
                    }
                },
                {
                    "kv_connector": "AscendStoreConnector",
                    "kv_role": "kv_both",
                    "kv_connector_extra_config": {
                        "backend": "mooncake",
                        "lookup_rpc_port": "p"
                    }
                }
            ]
        }
    }'
