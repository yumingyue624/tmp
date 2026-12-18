# 昇腾 A2 单机运行 GLM-5.2 真实权重

这份教程复现 GLM-5.2 的真实量化权重推理，并验证 KV Cache 经 vLLM-Ascend → Mooncake Store → KVClient → 文件型 FakeBackend 写入和回读。实测节点为 `110.137.0.41`，使用 8 张昇腾 910B3 卡。

## 为什么一台 A2 装得下

| 项目 | 真机配置或实测值 |
| --- | --- |
| 权重 | 已量化的 `GLM-5.2-w4a8c8`，共 95 个索引引用的权重分片 |
| 并行 | 单机 8 卡，TP=8、启用专家并行、PP=1 |
| 每卡可见 HBM | 60.96 GiB |
| 每卡权重 | 约 46.89 GiB |
| 每卡显存预算 | 约 55.47 GiB，即 60.96 × 0.91 |
| 每卡运行开销 | 峰值激活约 0.25 GiB，非 PyTorch 开销约 0.49 GiB |
| 引擎报告的 KV Cache | 7.85 GiB，148,864 token 容量 |

完整 checkpoint 放在文件系统。启动后每个 NPU rank 加载自己的权重分片，TP 分摊可切分的张量，专家并行把 MoE 专家分布到 8 个 rank。预量化 checkpoint 和逐卡分摊一起让权重装进 HBM。实测保留 GLM-5.2 的 78 层，使用真实权重加载。卡上还有激活、通信和 KV Cache 开销，判断能否启动要看**最紧张的 rank**，单看整机 HBM 总量容易高估容量。

`--max-model-len 4096`、`--max-num-batched-tokens 1024`、`--max-num-seqs 2` 和 `--enforce-eager` 复现的是低并发验证工况，限制运行开销。模型权重仍按 checkpoint 的完整层数加载。通用并行机制可参阅 [vLLM 专家并行文档](https://docs.vllm.ai/en/latest/serving/expert_parallel_deployment/)。

## 1. 准备权重、镜像和运行包

在分配到的 A2 Linux 主机上执行。需要 8 张空闲卡、可用 Docker，以及对公共模型目录和运行包的读取权限。

```bash
export WORK="$HOME/kvclient-glm52-real"
export MODEL_ROOT=/mnt/model
export IMAGE=quay.io/ascend/vllm-ascend:v0.30.0
export CONTAINER=kvclient-glm52-real
mkdir -p "$WORK/run"
npu-smi info
findmnt -T "$MODEL_ROOT"
test -r "$MODEL_ROOT/GLM-5.2-w4a8c8/config.json"
docker pull "$IMAGE"
docker image inspect --format '{{.Id}}' "$IMAGE"
```

现场公共路径为 `/mnt/model/GLM-5.2-w4a8c8`，挂到容器里的 `/data/model/GLM-5.2-w4a8c8`。主机已有本地 checkpoint 时，将 `MODEL_ROOT` 指向它的父目录。如果目标主机看不到公共目录，从有权限的来源用 `rsync -a --partial --info=progress2` 复制整个模型目录到自己的盘，保留配置、tokenizer、量化描述、权重索引和所有分片。磁盘容量以源目录 `du -sh` 和目标盘 `df -h` 为准。

实测镜像 ID 是 `sha256:74224d25260decde6abdd26c6ebc383faadbaf792115631bdbe966793742c4db`。若镜像仓库不可达，可以从已持有该镜像的节点用 `docker save` 导出并在目标主机用 `docker load` 导入。镜像里是 vLLM-Ascend v0.30.0 和 CANN 9.2.1。

Mooncake 与 KVClient 使用在该容器环境下构建的运行包。原归档为 `110.138.0.3:/home/ymy/kvclient_e2e_workspace/glm52-pr23-86dc70ae/abi-matched-stripped.tar.gz`。通过有权限的账号拷贝到 `$WORK`，或由运行包维护者提供同一归档，然后执行：

```bash
tar -xzf "$WORK/abi-matched-stripped.tar.gz" -C "$WORK"
bundle="$WORK/glm52-runtime-abi-matched"
cat "$bundle/mooncake-commit.txt" "$bundle/kvclient-commit.txt"
test -x "$bundle/mooncake_master"
test -x "$bundle/kv_ns_size_tool"
test -d "$bundle/python/mooncake"
```

KVClient 复测提交为 `86dc70ae1d1460e11d6b1449b4213ff28622f8cc`，文件型 FAKE provider 已编入。Mooncake 使用 `nrj868/Mooncake` 的 `develop` 外部存储实现，实际版本以包内 `mooncake-commit.txt` 为准。若要重新构建，需在相同容器中启用 KVClient 的 `BUILD_KV_CLIENT_PROVIDER_FAKE=ON`，Mooncake 使用 `USE_ASCEND_DIRECT=ON`、`STORE_USE_KVCLIENT=ON` 并链接同批构建的 `libkv_client.so`，同时打包 `_store` Python 扩展、`mooncake_master`、配套共享库和模型布局配置。以下步骤使用已打包产物。

## 2. 启动容器并校验 checkpoint

```bash
docker run -d --name "$CONTAINER" --network host --privileged --shm-size=32g \
  --device /dev/davinci_manager --device /dev/devmm_svm --device /dev/hisi_hdc \
  -v "$WORK:/workspace/e2e" -v "$MODEL_ROOT:/data/model:ro" \
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \
  -v /usr/local/dcmi:/usr/local/dcmi -v /usr/local/sbin:/usr/local/sbin \
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi "$IMAGE" sleep infinity

docker exec -it "$CONTAINER" bash
npu-smi info
export MODEL=/data/model/GLM-5.2-w4a8c8
python - <<'PY'
import json
import os
from pathlib import Path

model = Path(os.environ["MODEL"])
index = json.loads((model / "quant_model_weights.safetensors.index.json").read_text())
shards = set(index["weight_map"].values())
assert len(shards) == 95, len(shards)
for name in sorted(shards):
    path = model / name
    with path.open("rb") as stream:
        header_size = int.from_bytes(stream.read(8), "little")
        assert 0 < header_size < 100_000_000, name
        header = json.loads(stream.read(header_size))
    end = max(t["data_offsets"][1] for k, t in header.items() if k != "__metadata__")
    assert path.stat().st_size == 8 + header_size + end, name
print(f"Verified {len(shards)} safetensors shards")
PY
```

## 3. 配置 KVClient 并启动服务

以下在容器内执行。用目标机器的业务网 IP 和对应网卡替换示例中的 `HCCL_IF_IP`、`GLOO_SOCKET_IFNAME`，可先用 `ip -br addr` 确认。示例需要主机端口 52901、52902、52903 和 52910 空闲。

```bash
cd /workspace/e2e/run
cat > kv_client_view.conf <<'EOF'
view_epoch=1
view_id=1
asu_ids=1
asu_info.1=protocol=TCP,local.comm_id=127.0.0.1,port=19001
EOF

cat > kvclient.conf <<'EOF'
client.client_id=e2e-glm52-real
wait_timeout_ms=10000
client.use_batch_io_for_single_key=true
view.config_path=/workspace/e2e/run/kv_client_view.conf
inference.engine=vllm_ascend
client.offset_alignment=512
transport.asu_ids=1
asu_info.1=protocol=TCP,local.comm_id=127.0.0.1,port=19001
transport.provider_type=FAKE
transport.device_id=0
transport.sc=true
transport.fake_backend.path=/workspace/e2e/run/fake-store
transport.fake_backend.latency_us=100
transport.fake_backend.worker_threads=8
transport.fake_backend.complete_immediately=false
model.name=glm-5.2
model.base_kvns=tenant-a
model.block_size=128
model.kv_dtype=c8
model.indexer_dtype=bf16
model.tp_size=8
model.pp_size=1
model.vllm.use_layerwise=true
model.vllm.hardware_profile=a2_a3
model.vllm.mtp_layers=0
model.vllm.bulk_coalesced_main_kv=false
model.vllm.main_kv_stride_split=false
EOF

cat > mooncake.json <<'EOF'
{
  "local_hostname": "127.0.0.1",
  "metadata_server": "http://127.0.0.1:52902/metadata",
  "global_segment_size": 0,
  "local_buffer_size": 268435456,
  "protocol": "ascend",
  "device_name": "",
  "master_server_address": "127.0.0.1:52901",
  "tenant_id": "tenant-a"
}
EOF

cat > vllm-entry.py <<'PY'
import vllm_ascend.patch.platform.patch_indexer_kv_dtype
import vllm_ascend.patch.worker.patch_kv_cache_dtype
from vllm.entrypoints.cli.main import main

if __name__ == "__main__":
    main()
PY
```

checkpoint 只有部分 Indexer 层声明了 INT8。复测将 Indexer 统一为 BF16，主 KV 保持 C8。引擎的 `--attention-config` 和 KVClient 的 `model.indexer_dtype` 必须同时设置为 BF16。按全 INT8 Indexer 布局配置时，第一处失配发生在 `tenant-a`、raw offset `83,968`，引擎请求 `32,768 B`，KVClient 预计 `16,384 B`。

```bash
cat > serve.sh <<'SH'
#!/usr/bin/env bash
set -e -o pipefail
source /usr/local/Ascend/cann/set_env.sh
set -u
cd /workspace/e2e/run
root="$PWD"
bundle=/workspace/e2e/glm52-runtime-abi-matched
export ASCEND_RT_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export HCCL_IF_IP="${HCCL_IF_IP:?export the host network IP}"
export GLOO_SOCKET_IFNAME="${GLOO_SOCKET_IFNAME:?export the network interface}"
export VLLM_WORKER_MULTIPROC_METHOD=spawn VLLM_SERVER_DEV_MODE=1
export VLLM_RPC_BASE_PATH="$root/lookup"
export ASCEND_GLOBAL_RESOURCE_CONFIG='{}'
export PYTHONPATH="$bundle/python:${PYTHONPATH:-}"
export LD_LIBRARY_PATH="$bundle/python/mooncake:${LD_LIBRARY_PATH:-}"
export MC_EXTERNAL_STORE_BACKEND=kvclient
export MC_EXTERNAL_STORE_OPTIONS="{\"config_path\":\"$root/kvclient.conf\"}"
export MOONCAKE_CONFIG_PATH="$root/mooncake.json"
export VLLM_ASCEND_KVPOOL_RANGE_DEBUG=1
mkdir -p "$VLLM_RPC_BASE_PATH" fake-store
python -c 'from mooncake.store import MooncakeDistributedStore'
"$bundle/kv_ns_size_tool" --config kvclient.conf | tee cli.log
grep -Fx 'tenant-a:7237632' cli.log

"$bundle/mooncake_master" --rpc_port=52901 --enable_http_metadata_server=true \
  --http_metadata_server_port=52902 --http_metadata_server_host=127.0.0.1 \
  --metrics_port=52903 > mooncake.log 2>&1 &
master=$!
trap 'kill "$master" 2>/dev/null || true' EXIT
sleep 2
kill -0 "$master"

python -u vllm-entry.py serve /data/model/GLM-5.2-w4a8c8 \
  --served-model-name glm-5.2 --trust-remote-code --quantization ascend \
  --host 127.0.0.1 --port 52910 --tensor-parallel-size 8 \
  --enable-expert-parallel --pipeline-parallel-size 1 --max-model-len 4096 \
  --max-num-batched-tokens 1024 --max-num-seqs 2 --enforce-eager \
  --enable-prefix-caching --gpu-memory-utilization 0.91 --block-size 128 \
  --kv-cache-dtype int8 --attention-config '{"indexer_kv_dtype":"bf16"}' \
  --kv-transfer-config '{"kv_connector":"AscendStoreConnector","kv_role":"kv_both","kv_connector_extra_config":{"use_layerwise":true,"discard_partial_chunks":true}}'
SH

export HCCL_IF_IP=110.137.0.41 GLOO_SOCKET_IFNAME=enp189s0f0
bash serve.sh 2>&1 | tee service.log
```

启动后看 `service.log` 中的 `Loading model weights took`、`Available KV cache memory` 和 `Application startup complete`。Mooncake master 保留元数据服务，`global_segment_size=0`，实际 KV 数据交给外部 KVClient 和 FakeBackend。

## 4. 验证生成与外部 KV 回读

在另一终端执行 `docker exec -it "$CONTAINER" bash`，进入 `/workspace/e2e/run`。首次测试使用空的 `fake-store`，避免把之前留下的对象算作本次写入。

```bash
cd /workspace/e2e/run
curl -fsS http://127.0.0.1:52910/v1/models
python - <<'PY'
import json
import time
from pathlib import Path
from urllib.request import Request, urlopen

url = "http://127.0.0.1:52910"
def post(path, body):
    req = Request(url + path, json.dumps(body).encode(),
                  {"Content-Type": "application/json"})
    with urlopen(req, timeout=180) as response:
        return json.load(response)

body = {
    "model": "glm-5.2",
    "prompt": "Ascend GLM cache test. This common prefix checks external key value persistence. " * 60,
    "temperature": 0, "max_tokens": 8, "seed": 9,
}
first = post("/v1/completions", body)
for _ in range(45):
    files = list(Path("fake-store").rglob("*.bin"))
    if files:
        break
    time.sleep(2)
assert files, "No FakeBackend objects"
assert {f.stat().st_size for f in files} == {7_237_632}
for _ in range(15):
    if post("/reset_prefix_cache", {}).get("success"):
        break
    time.sleep(2)
else:
    raise RuntimeError("Local prefix cache reset failed")
second = post("/v1/completions", body)
assert first["choices"][0]["text"] == second["choices"][0]["text"]
print("Generated:", second["choices"][0]["text"])
print("FakeBackend objects:", len(files))
PY

grep -m 2 $'PR23_WIRE\tget\t' service.log
```

复测实测 7 个对象，每个 `7,237,632 B`。第二次请求前清空本机前缀缓存，逐笔日志确认读自外部存储。归档内的 `audit.py` 用独立的逐层长度表核对了 6,237 条映射，另核对 693 条写和 5,544 条读的 512 B 对齐及数据摘要。想复核同一批证据，可从原测试归档提取 `glm52-real-bf16-indexer/audit.py`，放在对应 `service.log` 旁执行 `python audit.py`。逐笔日志依赖带观测代码的运行包。

测试结束后，在宿主机用 `docker stop "$CONTAINER"` 停止自己的容器，再用 `npu-smi info` 确认该容器的推理进程和 NPU 占用已清理。

## 其他模型的实测范围

| 模型 | 真实权重状态 |
| --- | --- |
| GLM-5.3-Flash W4A8 | 在 `110.138.0.5` 单机 TP4 + 专家并行跑通，实测每卡权重约 40.42 GiB。BF16、C8、MTP 1 token、MTP 2 token 的冒烟均通过。它使用 bulk，布局配置和 GLM-5.2 不同。 |
| GLM-5.3 | 有 dummy 验证记录。上面的真实权重结果对应 GLM-5.3-Flash。 |
| DeepSeek-V4.1-Flash 1017 W4A8 | 公共目录 `/mnt/model/DeepSeek-V4.1-Flash-1017-w4a8` 已校验，95 个文件共 528,805,292,902 字节，约 492.5 GiB。已有双机启动预检方案，计划每机 TP8、DP2 并开启专家并行。现有记录只证明权重就绪与预检，真实权重端到端仍待执行。磁盘字节数和各 rank 运行时的 HBM 占用需要分别核对。 |

内部复测证据来自 `glm52-real-20261210-logs.tar.gz`、`other-models-20261210-logs.tar.gz` 和 `dsv41-real-preflight-03.tar.gz`。

