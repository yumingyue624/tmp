# GLM-5.2 / DeepSeek-V4 Flash：AscendStoreConnector 缓存 key 实测（滚动文档）

> 唯一滚动文档，进展直接更新本文件。
> 目标：用 skill 容器实跑开源 vllm-ascend + Mooncake PR #7，拿到 GLM-5.2 与 DeepSeek-V4.x Flash 在
> `AscendStoreConnector` 下各类缓存实际生成的 key（layerwise / 非 layerwise）。

## 0. 结论速览（已实测）

| 模型 | 模式 | key 格式 |
|---|---|---|
| GLM-5.2-w4a8c8 | 非 layerwise | `GLM-5.2-w4a8c8@dcp:0@head_or_tp_rank:0@pp_rank:0@group:0@cache_role:kv@cache_family:default@<64hex>` |
| GLM-5.2-w4a8c8 | layerwise | `GLM-5.2-w4a8c8@<64hex>@0`（`@0` = head_or_tp_rank；无 group/role/family） |
| DeepSeek-V4-Flash-0731-w8a8 | 非 layerwise | `DeepSeek-V4-Flash-0731-w8a8@dcp:0@head_or_tp_rank:0@pp_rank:0@group:<gid>@cache_role:kv@cache_family:<default\|c1>@<64hex>` |
| DeepSeek-V4-Flash-0731-w8a8 | layerwise | `DeepSeek-V4-Flash-0731-w8a8@mooncake_hybrid_v1:<layout64>@group:<gid>@block:<bs>@<64hex>@0` |

- `<64hex>` 是 block 内容 hash（vLLM `BlockHash`）。
- GLM-5.2 只有一个 group（gid=0），所以 key 里 group/role/family 恒定。
- DSV4 是 hybrid（6 个 group），非 layerwise 靠 `group`+`cache_family` 区分；layerwise 额外带
  `mooncake_hybrid_v1:<layout>` 和 `block:<bs>`，其中 `<layout>` 与 group 顺序/每层块大小/tp_size 绑定。

## 1. 实测环境（已核实）

| 项 | 值 |
|---|---|
| 主机 | `root@110.138.0.3`，8×910B3（每卡 64GB） |
| 容器 | `codex_keyobs`（`quay.io/ascend/vllm-ascend:nightly-releases-v0.32.0rc-openeuler`） |
| vLLM | `0.32.0` |
| vllm-ascend | `96972ed7c`（`releases/v0.32.0rc`） |
| CANN | `9.2.1`，Python `3.12.16` |
| Mooncake | PR #7 `ab109eff`，构建 `/workspace/build-mooncake-pr7` |
| UCM | 分支 `refactor/kvclient-string-cache-key`（typed `CacheKey`） |
| 模型 | `/models/GLM-5.2-w4a8c8`（378G）、`/models/DeepSeek-V4-Flash-0731-w8a8`（294G） |

说明：

- 最新开源 vllm-ascend main（`d476b009`，容器内 fetch 到 `5403bd253`）需要 `vllm.v1.core.kv_cache_planning`，
  而 vLLM 0.30/0.32 都没有该模块，**无法运行**。实测用 v0.32 镜像自带的 `96972ed7c`。
- 已比对 key 生成代码：96972 与最新 main 的 `metadata.py` key 字符串完全一致（仅 +22 行，key 字段未变），
  所以本文件的 key 布局对最新开源版同样成立。
- `/models` 下**没有 DeepSeek-V4.1-Flash**，本文件用 `DeepSeek-V4-Flash-0731-w8a8`（`model_type=deepseek_v4`）代跑。

## 2. key 生成代码位置（已核实）

- 非 layerwise 前缀：`ascend_store/metadata.py:342-360`（`_get_key_prefix` / `_make_key_by_hash`）
  `{model}@dcp:{dcp}@head_or_tp_rank:{head}@pp_rank:{pp}@group:{gid}@cache_role:{role}@cache_family:{family}@`
- 非 layerwise hybrid：`ascend_store/pool_scheduler.py:220-260`（`_generate_store_query_keys`，`PoolKey.to_string()`）
- layerwise（单 group / 无 PP）：`ascend_store/backend/mooncake_layerwise.py:27-37`（`make_block_key`）
  `{model}@{hash}@{head}`（PP>1 时插入 `@pp_rank:{pp}` 和 layout namespace）
- layerwise（hybrid）：`ascend_store/backend/mooncake_layerwise.py:169-175`（`hybrid_block_key`）
  `{model}@mooncake_hybrid_v1:{layout}@group:{g}@block:{bs}@{hash}@{head}`
  `layout = sha256(json((namespace, tp_size, [(layer_names, block_size_signature)...])))`（`:143-167`）
- `cache_family` 推导：`metadata.py:187-190`（`None→default`、`≤1→c1`、否则 `cN`）
- group 日志：`ascend_store/pool_worker.py:243`（`KVPOOL_GROUP`，测试专用）

## 3. GLM-5.2-w4a8c8 实测

运行参数：TP=8，`--max-model-len 1024 --max-num-seqs 1 --gpu-memory-utilization 0.92 --enforce-eager
--no-enable-prefix-caching --quantization ascend --max-num-batched-tokens 1024`，`use_layerwise=false/true`。

### 3.1 group 结构（8 个 rank 各打印一次，内容一致）

| gid | family | block_size | 层 | 缓存在同一 group 内的层数 | spec |
|---|---|---|---|---|---|
| 0 | default | 128 | 0..77 | 78 × `self_attn.attn` + 21 × `self_attn.indexer.k_cache`（共 99 个 buffer） | `AscendMLAAttentionSpec` + `AscendSFAIndexerCacheSpec` |

- indexer 只在 21 层存在：`[0,1,2,6,10,14,18,22,26,30,34,38,42,46,50,54,58,62,66,70,74]`。
- **KV 与 indexer.k_cache 同 group → 同一个 key、同一个对象**，仅 Slice 不同。

### 3.2 非 layerwise 实测 key

实际抓到 5 个不同 hash（1 个 prompt 的全部可存 block）：

```text
GLM-5.2-w4a8c8@dcp:0@head_or_tp_rank:0@pp_rank:0@group:0@cache_role:kv@cache_family:default@<64hex>
```

- 日志证据：`logs/keyobs-glm52.log`，`KVPOOL_BACKEND op=exists` 9 条，唯一前缀 1 种，hash 5 个。
- 所有 layer（KV + indexer）共用这同一个 key 空间，没有 `layer_id` 字段。

### 3.3 layerwise 实测 key

```text
GLM-5.2-w4a8c8@<64hex>@0
```

- 实测样例（`logs/keyobs-glm52-lw.log`）：

```text
GLM-5.2-w4a8c8@f6f3e97442377ed549762def13c1d78c645f89f0e3575a3250b8f82147452950@0
GLM-5.2-w4a8c8@d825a6dd11f35525db7adfd7e3e5cd10c2a945064948a37dbb08d8c402ffad37@0
```

- 计数：`op=exists` 7、`op=batch_put_session_start` 7、`op=batch_get_session_start` 49；
  一个 group（gid=0，block 128）。
- layerwise **key 里没有 layer**：每层写入靠 Mooncake session 的 layer range 表达（同一 block hash 一个对象，
  多 layer 按段写入）。
- 数据面失败（TCP + 设备指针）：

```text
ClientSession::writeBody failed ... Error: Bad address (value: 14)
scheduler.py: Failing 1 request(s) due to KV load failure (failure_policy=fail, 897 tokens affected)
```

  即：key 能观测，但外部读写跑不通（见第 6 节）。

## 4. DeepSeek-V4-Flash-0731-w8a8 实测

运行参数：TP=8，`--max-model-len 8192`（长 prompt 7801 tokens）/ `1024`（短 prompt），其余同上。

### 4.1 group 结构（6 个 group，8 rank 一致）

| gid | family | block_size | 层 | buffer |
|---|---|---|---|---|
| 0 | default | 128 | 偶数层 2..42（21 层） | `self_attn.attn` + `self_attn.indexer.k_cache`（42 个 buffer，即每层 2 个） |
| 1 | default | 4096 | 奇数层 3..41（20 层） | `self_attn.attn`（c128 压缩 MLA） |
| 2 | c1 | 32 | 偶数层 0..42（22 层） | `self_attn.swa_cache`（`AscendSlidingWindowMLASpec`, compress_ratio=1） |
| 3 | c1 | 32 | 奇数层 1..41（21 层） | `self_attn.swa_cache` |
| 4 | c1 | 2 | 偶数层 2..42（21 层） | `self_attn.compressor.state_cache` ×2/层（42 个） |
| 5 | c1 | 8 | 奇数层 3..41（20 层） | `self_attn.compressor.state_cache` ×1/层（20 个） |

- `model_version=deepseek_v4`，主 MLA buffer 的 spec 是 `AscendMLAAttentionSpec`，
  `cache_role=SparseCacheRole.SPARSE`，page size：indexer 4160B、attn 32768B。
- **compressor state 的 key 里 `cache_role` 仍是 `kv`**（不是静态推演的 `state`），只靠 `cache_family=c1` 区分。

### 4.2 非 layerwise 实测 key（6 种前缀，全部实抓）

```text
...@group:0@cache_role:kv@cache_family:default@006dc1a5905c04a7e88369b8cabdca732f5cd14fa7e5ae5a8f27f9e39b89ff60
...@group:1@cache_role:kv@cache_family:default@<64hex>
...@group:2@cache_role:kv@cache_family:c1@<64hex>
...@group:3@cache_role:kv@cache_family:c1@<64hex>
...@group:4@cache_role:kv@cache_family:c1@<64hex>
...@group:5@cache_role:kv@cache_family:c1@<64hex>
```

完整样例：

```text
DeepSeek-V4-Flash-0731-w8a8@dcp:0@head_or_tp_rank:0@pp_rank:0@group:0@cache_role:kv@cache_family:default@0207d800ec97405c454558ce8ba2db90cea6967fdfe601aa136ba3adffbe49b0
```

- 证据：`logs/keyobs-dsv4-long.log`，`KVPOOL_BACKEND op=exists` 89 条；`KVPOOL_KEYLOG tag=key_prefix` 六个 group
  各 1 条，`tag=chunk_ids` 为 group 0 的实际 hash（其余 group 由 coordinator 汇总查询）。
- 所有 group 的 `cache_role` 都是 `kv`；`head_or_tp_rank` 单 TP 组下为 0。

### 4.3 layerwise 实测 key（hybrid 专用格式）

```text
DeepSeek-V4-Flash-0731-w8a8@mooncake_hybrid_v1:f74509a3eae85b72cecd94b7e696809ab08d76c1b52813bf376aee9f7f26bc6f@group:0@block:128@8d3a8e875160fe2daeb01ee225447e7678b251d4a67b08980b6ac989e0bffe89@0
```

- 6 个 group 的 `block` 分别为 128/4096/32/32/2/8，与 4.1 表一致；`<layout64>` 本次为
  `f74509a3...`（同一进程内所有 key 相同）。
- 证据：`logs/keyobs-dsv4-lw.log`，`op=exists` 122 条；按 group/block 统计：
  gid0=64、gid1=2、gid2=8、gid3=8、gid4=8、gid5=32 条 exists。
- 请求全部成功（3 个请求：7801/7801/7 prompt tokens，59–70s），但同样出现
  `ClientSession::writeBody failed ... Bad address (value: 14)`（读路径）。
- 与 GLM 不同：DSV4 layerwise **不能**用 `make_block_key` 的短格式，必须是
  `mooncake_hybrid_v1:<layout>@group:@block:`，因为 6 个 group 的 block size 和层归属不同。

## 5. 关键结论

1. **key 里区分“哪类缓存”的唯一手段是 `group` + `cache_family`**，不是 `cache_role`：
   GLM 的 KV 与 sparse indexer 完全同 key（同 group、同 role、同 family），只能靠 Slice 区分；
   DSV4 的 compressor state 也写成 `cache_role:kv`（family `c1`）。
2. **GLM-5.2 非 layerwise：所有 99 个 layer buffer 共用 1 个 key 空间**（gid=0），一个 block 一个对象。
3. **DSV4 非 layerwise：6 组前缀**，block 128/4096/32/32/2/8；同一 prompt 的同一截断位置在不同 group
   会产生不同 hash（block 边界不同），但 128/32/2/8 组在 128 对齐处会出现相同 hash。
4. **layerwise 格式两套**：
   - 单 group（GLM）：`model@hash@rank`，层信息在 session range 里；
   - hybrid（DSV4）：`model@mooncake_hybrid_v1:<layout>@group:@block:@hash@rank`，layout 由
     `(tp_size, 每 group 的 layer 名单和 block size 集合)` 哈希得到，跨进程必须一致
     （`mooncake_layerwise.py:143-167` 有专门注释：曾经因为 scheduler/worker 视图不同导致 key 空间分裂）。
5. **layerwise 的 `@0` 是 `head_or_tp_rank`**，不是 layer id；`pp_rank` 只在 PP>1 时出现。
6. `KVPOOL_GROUP` 显示的 `details=(name, spec_type, compress_ratio, model_version, sparse_role, page_bytes)`
   可直接映射到“哪个 group 是 KV / index / SWA / compressor state”。

## 6. 数据面问题（未闭环）

| 编号 | 现象 | 证据 | 影响 |
|---|---|---|---|
| D1 | GLM-5.2 layerwise 外部写失败：`ClientSession::writeBody failed ... Bad address (value: 14)`，随后读失败导致请求 500（`KV load failure`, 897 tokens） | `logs/keyobs-glm52-lw.log` | key 可观测，但 layerwise 外部读写不可用（TCP + 设备指针） |
| D2 | DSV4 layerwise 也出现 `Bad address`（读路径），但 3 个请求均成功 | `logs/keyobs-dsv4-lw.log` | 可能是 fallback 到 HBM，外部缓存实际未命中 |
| D3 | DSV4 非 layerwise save 已生成 key（`stored_keys`），但 `m_store.exists` 返回“全存在”，因此**没有执行 put**；同一 store 用随机 key 探测 `batch_is_exist` 返回 0 | `logs/keyobs-dsv4-long.log` + 独立探针 | 需要 Mooncake PR7/kvclient 侧确认 fake transport 的 exists 语义 |
| D4 | `DeepSeek-V4.1-Flash` 模型目录不存在 | `ls /models` | 用 `DeepSeek-V4-Flash-0731-w8a8` 代跑，结论仅对 `deepseek_v4` 成立 |
| D5 | 最新 vllm-ascend main 无法在 vLLM 0.30/0.32 运行（缺 `vllm.v1.core.kv_cache_planning`） | 启动报错 | 用 v0.32 镜像自带 `96972ed7c`；key 代码与 main 一致 |
| D6 | 容器 `codex_keyobs` 缺 glog/gflags/liburing/xxhash/yaml-cpp；glog 0.6 SONAME 为 `libglog.so.1`，PR7 需要 `.so.0` | `ldd`/启动报错 | 已装 dnf 包 + 从 `codex_pr4_kvclient` 复制库到 `/opt/compat-libs`，`runtime_env_pr7.sh` 已加该路径 |

## 7. 复现命令

容器内（key 观测已内置 `KVPOOL_KEY_LOG=1`、`KVPOOL_GROUP_LOG=1`）：

```bash
# GLM-5.2 非 layerwise
MODEL=/models/GLM-5.2-w4a8c8 DTYPE=bfloat16 MAX_MODEL_LEN=1024 MAX_NUM_SEQS=1 GPU_MEM=0.92 \
EXTRA_ARGS="--tensor-parallel-size 8 --trust-remote-code --quantization ascend --max-num-batched-tokens 1024" \
LAYERWISE=false bash /workspace/keyobs.sh glm52 /workspace/prompts/keyobs_short.json

# GLM-5.2 layerwise
LAYERWISE=true ... bash /workspace/keyobs.sh glm52-lw /workspace/prompts/keyobs_short.json

# DSV4 非 layerwise（长 prompt，才能覆盖 block 4096 的 group）
MODEL=/models/DeepSeek-V4-Flash-0731-w8a8 DTYPE=bfloat16 MAX_MODEL_LEN=8192 MAX_NUM_SEQS=1 GPU_MEM=0.92 \
EXTRA_ARGS="--tensor-parallel-size 8 --trust-remote-code --quantization ascend --max-num-batched-tokens 2048" \
LAYERWISE=false bash /workspace/keyobs.sh dsv4-long /workspace/prompts/keyobs_long.json

# DSV4 layerwise
LAYERWISE=true ... bash /workspace/keyobs.sh dsv4-lw /workspace/prompts/keyobs_long.json
```

抓取 key 的命令：

```bash
grep -o "KVPOOL_BACKEND op=[a-z_]* key=[^ ]*" /workspace/logs/keyobs-<scenario>.log | sort -u
grep -o "KVPOOL_GROUP gid=[0-9]* family=[a-z0-9]* block_size=[0-9]*" /workspace/logs/keyobs-<scenario>.log | sort -u
```

## 8. 产物与下一步

- 原始日志已备份到本目录 `logs/`：
  `keyobs-glm52.log`、`keyobs-glm52-lw.log`、`keyobs-dsv4-long.log`、`keyobs-dsv4-lw.log`、`keyobs-dsv4-short.log`。
- 测试专用改动（**只在容器镜像内，未提交上游**）：
  `metadata.py`（`_kvlog_emit` 打 prefix/chunk key）、`pool_scheduler.py`（`sched_query`）、
  `kv_transfer.py`（put/stored 诊断）、`layerwise/kv_transfer.py`（layerwise_put）、
  `pool_worker.py`（coordinator/lookup exists、group 日志、wait_for_save）、
  `backend/mooncake_backend.py`（backend op key、`KVPOOL_EXISTS_RESULT`、允许 `("ascend","tcp")`）。
- 待办：
  1. 与 Mooncake PR7 侧确认 D3（fake transport 下 `batch_is_exist` 为什么对真实 key 返回存在、随机 key 返回 0）。
  2. 若要做 GLM layerwise 真实读写，需要设备内存直通（非 TCP），或换 `protocol=ascend` 的 fake/真实传输。
  3. 可选：启用 MTP（`--speculative-config '{"method":"mtp","num_speculative_tokens":1}'`）观察 draft group 的
     key（GLM/DSV4 均未覆盖）。
  4. 若要严格对齐“V4.1”，需要先提供 `DeepSeek-V4.1-Flash` 权重；当前结论基于 `deepseek_v4`。
