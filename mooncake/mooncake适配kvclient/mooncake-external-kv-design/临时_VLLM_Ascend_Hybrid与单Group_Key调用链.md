# vLLM-Ascend：Hybrid / 单 Group 与 Key 构建调用链

更新时间：2026-11-16

分析对象：`AscendStoreConnector + backend=mooncake + use_layerwise=true`（block-key layerwise）。

代码基线：

```text
faa43c37d  2026-11-16 09:31:38 +0800
[Feature][KV Pool] Support DCP for Mooncake layerwise KV pooling (#21254)
```

---

## 0. 先回答两个问题

### Q1：hybrid 和单 group 是相对概念么？

是。它们描述的是 **`kv_cache_config.kv_cache_groups` 的数量/类型**：

- 单 group：`use_hybrid = False` → 走 `make_block_key`
- hybrid：`use_hybrid = True` → 走 `hybrid_block_key`

两者互斥。

### Q2：`use_hybrid` 是从配置读取的么？

**不是直接读取的用户开关。**

- 用户配置只提供 `use_layerwise`、`backend`、`enable_kvpp` 等。
- `use_hybrid` 由 `kv_cache_config.kv_cache_groups` **推导**：
  - base 条件：group 数 > 1 且至少一个不是 `FullAttentionSpec`
  - block-key 额外条件：只要 group 数 > 1 就为 True
- `kv_cache_config` 由 vLLM/Ascend 的 KV cache 规划产生，不是 `kv_connector_extra_config` 的字段。

---

## 1. 从配置到 connector

### 1.1 用户配置

```json
{
  "kv_connector": "AscendStoreConnector",
  "kv_connector_extra_config": {
    "backend": "mooncake",
    "use_layerwise": true
  }
}
```

`AscendStoreConnector.__init__` 读取：

```python
self.use_layerwise = extra_config.get("use_layerwise", False)
self.backend_name = extra_config.get("backend", "mooncake").lower()
self.backend_class = get_backend_class(self.backend_name) if self.use_layerwise else None
self.layerwise_data_plane = self.backend_class.layerwise_data_plane
self.use_block_key_layerwise = self.use_layerwise and self.layerwise_data_plane == "block_key"
```

见 `ascend_store_connector.py:138-143`。

Mooncake：

```python
MooncakeBackend.layerwise_data_plane = "block_key"
```

见 `backend/mooncake_backend.py:309`。

所以 Mooncake layerwise：

```text
use_block_key_layerwise = True
```

### 1.2 选择 scheduler / worker

```python
scheduler_class = LayerwiseKVPoolScheduler if use_layerwise else KVPoolScheduler
worker_class = LayerwiseKVPoolWorker if use_layerwise else KVPoolWorker
```

见 `ascend_store_connector.py:63-80`。

---

## 2. `use_hybrid` 的推导

### 2.1 base 条件

```python
def uses_hybrid_kv_cache(scheduler_config, kv_cache_groups) -> bool:
    return bool(
        kv_cache_groups
        and not getattr(scheduler_config, "disable_hybrid_kv_cache_manager", False)
        and len(kv_cache_groups) > 1
        and any(not isinstance(group.kv_cache_spec, FullAttentionSpec)
                for group in kv_cache_groups)
    )
```

见 `metadata.py:255-261`。

base 条件要求：

1. `kv_cache_groups` 非空；
2. 没开 `--disable-hybrid-kv-cache-manager`；
3. group 数 > 1；
4. 至少一个 group 的 spec 不是 `FullAttentionSpec`（例如 SlidingWindow、Mamba/state）。

### 2.2 block-key 额外条件

```python
def _use_hybrid(self, vllm_config, kv_cache_groups) -> bool:
    return super()._use_hybrid(vllm_config, kv_cache_groups) or (
        self.use_block_key_layerwise
        and kv_cache_groups is not None
        and len(kv_cache_groups) > 1
    )
```

见 `layerwise/pool_scheduler.py:126-129`。

worker 侧对应：

```python
def _compute_use_hybrid(self, vllm_config, kv_cache_groups) -> bool:
    return super()._compute_use_hybrid(vllm_config, kv_cache_groups) or (
        self.use_block_key_layerwise
        and kv_cache_groups is not None
        and len(kv_cache_groups) > 1
    )
```

见 `layerwise/pool_worker.py:160-163`。

结论（Mooncake block-key）：

```text
use_hybrid = (len(kv_cache_groups) > 1)
```

即使所有 group 都是 `FullAttentionSpec`，只要 group 数 > 1，也走 hybrid key。

### 2.3 在哪里赋值

Scheduler：

```python
kv_cache_groups = kv_cache_config.kv_cache_groups if kv_cache_config is not None else None
self.use_hybrid = self._use_hybrid(vllm_config, kv_cache_groups)
```

见 `pool_scheduler.py:72-73`。

Worker：

```python
kv_cache_groups = kv_cache_config.kv_cache_groups if kv_cache_config is not None else None
self.use_hybrid = self._compute_use_hybrid(vllm_config, kv_cache_groups)
```

见 `pool_worker.py:198-199`。

之后：

```python
self.block_key_hybrid = self.use_block_key_layerwise and self.use_hybrid
```

见 `layerwise/pool_scheduler.py:57`、`layerwise/pool_worker.py:136`。

---

## 3. 从 `use_hybrid` 到 `bind_layerwise_keys`

### 3.1 Scheduler 调用

```python
self.layerwise_keys = (
    self.layerwise_backend.bind_layerwise_keys(
        vllm_config=vllm_config,
        kv_cache_config=kv_cache_config,
        model_name=vllm_config.model_config.model.split("/")[-1],
        use_hybrid=self.use_hybrid,
        grouped_block_size=self.grouped_block_size,
    )
    if self.layerwise_backend is not None and self.layerwise_data_plane is not None
    else None
)
```

见 `layerwise/pool_scheduler.py:58-68`。

### 3.2 Worker 调用

```python
self.layerwise_keys = (
    self.layerwise_backend.bind_layerwise_keys(
        vllm_config=vllm_config,
        kv_cache_config=kv_cache_config,
        model_name=self.model_name,
        use_hybrid=self.use_hybrid,
        grouped_block_size=self.grouped_block_size,
    )
    if self.layerwise_backend is not None and self.layerwise_data_plane is not None
    else None
)
```

见 `layerwise/pool_worker.py:146-156`。

### 3.3 `grouped_block_size` 怎么来

```python
self.original_block_size = infer_group_block_sizes(
    vllm_config.cache_config.block_size, kv_cache_groups
)
self.grouped_block_size = [block_size * self.dcp_size for block_size in self.original_block_size]
```

见 `pool_worker.py:205-208`。

`infer_group_block_sizes`：

```python
for group in kv_cache_groups:
    spec = group.kv_cache_spec
    if isinstance(spec, UniformTypeKVCacheSpecs):
        spec = next(iter(spec.kv_cache_specs.values()))
    block_sizes.append(spec.block_size)
```

见 `metadata.py:264-277`。

所以：

```text
grouped_block_size[g] = 该 group 的 block_size × dcp_size
```

hybrid key 里的 `@block:{...}` 用的是 `grouped_block_size[group]`。

---

## 4. `MooncakeBackend.bind_layerwise_keys`

完整代码结构（`backend/mooncake_backend.py:312-395`）：

```python
@classmethod
def bind_layerwise_keys(cls, *, vllm_config, kv_cache_config, model_name,
                        use_hybrid, grouped_block_size) -> LayerwiseKeyBuilder:
    parallel = vllm_config.parallel_config

    pcp_size = parallel_size("prefill_context_parallel_size")
    dcp_size = parallel_size("decode_context_parallel_size")

    # DCP 约束
    if pcp_size > 1 and dcp_size > 1:
        raise ValueError("supports PCP or DCP, not both")
    if (pcp_size > 1 or dcp_size > 1) and enable_kvpp:
        raise ValueError("context parallelism does not support enable_kvpp")
    if dcp_size > 1:
        validate_dcp_groups(kv_cache_config)
        ... put_step >= dcp_size ...
        ... prefix_match_unit 不支持 ...

    validate_pp_groups(kv_cache_config, parallel)
    namespace = layerwise_topology_namespace(vllm_config, kv_cache_config)
    pp_size = parallel.pipeline_parallel_size
    pcp_sharded_group_ids = get_sharded_mamba_group_ids(kv_cache_config)

    if use_hybrid:
        layout = hybrid_layout_id(kv_cache_config, parallel.tensor_parallel_size,
                                  namespace=namespace)
        block_sizes = tuple(grouped_block_size)

        def make_key(group, block_hash, head, stage):
            return hybrid_block_key(
                model_name, layout, group, block_sizes[group],
                block_hash, head,
                pp_rank=stage if pp_size > 1 else None,
            )

        return LayerwiseKeyBuilder(make_key, pp_size, pcp_size,
                                   pcp_sharded_group_ids, dcp_size)

    def make_single_group_key(group, block_hash, head, stage):
        return make_block_key(model_name, block_hash, head,
                              namespace=namespace, pp_rank=stage)

    return LayerwiseKeyBuilder(make_single_group_key, pp_size, pcp_size,
                               pcp_sharded_group_ids, dcp_size)
```

---

## 5. 分支一：单 group → `make_block_key`

```python
def make_block_key(model_name, block_hash_or_tail, head_or_tp_rank, *,
                   namespace="", pp_rank=0) -> str:
    """One object per stage-local layer stack; retain the PP=1 protocol."""
    if namespace:
        return f"{model_name}@{namespace}@pp_rank:{pp_rank}@{block_hash_or_tail}@{head_or_tp_rank}"
    if pp_rank:
        raise ValueError("Mooncake PP keys require a layout namespace")
    return f"{model_name}@{block_hash_or_tail}@{head_or_tp_rank}"
```

见 `backend/mooncake_layerwise.py:27-35`。

分支：

| 条件 | key |
|---|---|
| `namespace` 非空（PP>1 或 kvpp） | `model@namespace@pp_rank:{stage}@block_hash@head` |
| `namespace` 为空且 `pp_rank == 0` | `model@block_hash@head` |
| `namespace` 为空但 `pp_rank != 0` | 报错 |

---

## 6. 分支二：hybrid → `hybrid_block_key`

```python
def hybrid_block_key(model, layout, group, block_size, block_hash, head, *,
                     pp_rank=None) -> str:
    stage = "" if pp_rank is None else f"@pp_rank:{pp_rank}"
    return (
        f"{model}@mooncake_hybrid_v1:{layout}{stage}"
        f"@group:{group}@block:{block_size}@{block_hash}@{head}"
    )
```

见 `backend/mooncake_layerwise.py:171-175`。

字段：

| 字段 | 取值 |
|---|---|
| `model` | 模型名 |
| `layout` | `hybrid_layout_id(...)` 的 sha256 |
| `stage` | `@pp_rank:{pp_rank}`，仅 PP>1 |
| `group` | KV cache group id |
| `block_size` | `grouped_block_size[group]`（该 group block_size × dcp_size） |
| `block_hash` | 该 block 的内容 hash |
| `head` | `head_or_tp_rank` |

---

## 7. 关键值怎么算

### 7.1 `model_name`

- Scheduler：`vllm_config.model_config.model.split("/")[-1]`
- Worker：`self.model_name`

见 `layerwise/pool_scheduler.py:62`、`layerwise/pool_worker.py:150`。

### 7.2 `namespace`

```python
namespace = layerwise_topology_namespace(vllm_config, kv_cache_config)
```

见 `backend/mooncake_backend.py:359`。

实现（`backend/mooncake_layerwise.py:56-109`）：

```python
kvpp_size = KVPPConfig.from_vllm_config(vllm_config).size if additional_config else 1
kvpp_namespace = (
    f"kvpp-tp{tp}-pcp{pcp}" if kvpp_size > 1 else ""
)

if pipeline_parallel_size == 1:
    return kvpp_namespace

# PP > 1
partitions = []
for stage in range(pp_size):
    stage_config = copy(parallel)
    stage_config.rank = stage * tp_size
    start, end = model.get_layers_start_end_indices(stage_config)
    ...
    partitions.append((start, end))

identity = (
    tp_size,
    partitions,
    model.compute_hash(),
    cache.compute_hash(),
    cache.cache_dtype,
    cache.block_size,
    speculative.compute_hash() if speculative else None,
)
if kvpp_namespace:
    identity += (kvpp_namespace,)

digest = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
return f"mooncake_pp_v3:{digest}"
```

所以：

| 条件 | `namespace` |
|---|---|
| PP=1，无 kvpp | `""` |
| PP=1，有 kvpp | `kvpp-tp{T}-pcp{P}` |
| PP>1 | `mooncake_pp_v3:<sha256>` |

### 7.3 `layout`

```python
layout = hybrid_layout_id(kv_cache_config, tp_size, namespace=namespace)
```

实现（`backend/mooncake_layerwise.py:143-168`）：

```python
groups = []
for group in kv_cache_config.kv_cache_groups:
    groups.append((
        [] if namespace else sorted(group.layer_names),
        group_block_size_signature(group),
    ))

identity = (namespace, tp_size, groups) if namespace else (tp_size, groups)
encoded = json.dumps(identity, sort_keys=True).encode()
return sha256(encoded).hexdigest()
```

注意：

- PP>1 时 `namespace` 非空 → `layer_names` 用 `[]`，避免 stage-local 成员影响全局 layout identity；PP 身份由 `namespace` 承担。
- PP=1 时 `namespace` 为空 → 使用 `sorted(group.layer_names)`。
- `group_block_size_signature(group)` 返回该 group 内所有 spec 的 block_size 去重排序（`mooncake_layerwise.py:129-140`）。

### 7.4 `block_size`

```python
block_sizes = tuple(grouped_block_size)
...
block_sizes[group]
```

见 `backend/mooncake_backend.py:377-384`。

`grouped_block_size[group] = 该 group 的 block_size × dcp_size`（`pool_worker.py:208`）。

### 7.5 `head`

由调用方的 `KeyMetadata[group].head_or_tp_rank` 提供：

- `_make_layerwise_full_key(group, block_hash)` 使用 `self.metadata[group].head_or_tp_rank`。
- 见 `layerwise/pool_worker.py:766-790`。

### 7.6 `pcp_sharded_group_ids`

```python
pcp_sharded_group_ids = get_sharded_mamba_group_ids(kv_cache_config)
```

实现（`metadata.py:280-295`）：

- 遍历 group 的 layer_names；
- 取对应的 spec（UniformType 则按 layer_name 取）；
- 只关心 `MambaSpec`；
- `tp_replicated=False` 的 Mamba group 加入集合。

### 7.7 `dcp_size`

```python
dcp_size = parallel_size("decode_context_parallel_size")
```

最新 HEAD：

- `dcp_size > 1` 时允许，但 PCP 和 DCP 不能同时 >1；
- 不能和 `enable_kvpp` 组合；
- 要求 `put_step >= dcp_size`；
- 不支持 `prefix_match_unit`。

见 `backend/mooncake_backend.py:329-357`。

---

## 8. `LayerwiseKeyBuilder.make_full_key`

```python
@dataclass(frozen=True)
class LayerwiseKeyBuilder:
    make_base_key: Callable[[int, str, int, int], str]
    pp_size: int
    pcp_size: int = 1
    pcp_sharded_group_ids: set[int] = field(default_factory=set)
    dcp_size: int = 1

    def make_full_key(self, group_id, block_hash, rank, stage,
                      pcp_rank=0, dcp_rank=None) -> str:
        key = self.make_base_key(group_id, block_hash, rank, stage)
        if self.pcp_size > 1 and group_id in self.pcp_sharded_group_ids:
            key = f"{key}@pcp_size:{self.pcp_size}@pcp_rank:{pcp_rank}"
        if self.dcp_size > 1:
            if dcp_rank is None:
                raise ValueError("dcp_rank is required when dcp_size > 1")
            key = f"{key}@dcp_size:{self.dcp_size}@dcp_rank:{dcp_rank}"
        return key
```

见 `backend/layerwise_keys.py:10-36`。

最终 key = **base key + 可选 PCP 后缀 + 可选 DCP 后缀**。

`make_hit_check_keys` 会按 `(stage, pcp_rank, dcp_rank, rank)` 展开所有 shard：

见 `layerwise_keys.py:38-47`。

---

## 9. 三种典型 key

### 9.1 单 group，PP=1

```text
model@<block_hash>@<head>
```

### 9.2 单 group，PP=2，stage=1

```text
model@mooncake_pp_v3:<sha256>@pp_rank:1@<block_hash>@<head>
```

### 9.3 hybrid，PP=1

```text
model@mooncake_hybrid_v1:<sha256>@group:2@block:256@<block_hash>@<head>
```

### 9.4 hybrid，PP=2，stage=1

```text
model@mooncake_hybrid_v1:<sha256>@pp_rank:1@group:2@block:256@<block_hash>@<head>
```

### 9.5 PCP sharded group

```text
<base>@pcp_size:2@pcp_rank:1
```

### 9.6 DCP > 1

```text
<base>@dcp_size:2@dcp_rank:0
```

---

## 10. 分支总结

```text
use_layerwise?
├─ false → 非 layerwise PoolKey（不进 bind_layerwise_keys）
└─ true
   ├─ backend=mooncake → use_block_key_layerwise=true
   │  ├─ kv_cache_groups > 1 → use_hybrid=true → hybrid_block_key
   │  │    └─ PP>1 时加 @pp_rank
   │  └─ kv_cache_groups == 1 → use_hybrid=false → make_block_key
   │       └─ PP>1 时加 namespace + @pp_rank
   └─ backend=memcache → gva 路径（per-layer key，不在本文范围）
```

最终所有 key 再经过：

```text
LayerwiseKeyBuilder.make_full_key
  → 可选 @pcp_size/@pcp_rank
  → 可选 @dcp_size/@dcp_rank
```

---

## 11. 对 GLM 5.2 / DSV4.1 的含义

| 模型 | kv_cache_groups | use_hybrid | key |
|---|---|---|---|
| GLM 5.2 默认 | 1（主 MLA + indexer 同 group） | false | `make_block_key` |
| GLM 5.2 + DSpark/MTP 拆组 | ≥2 | true | `hybrid_block_key`，带 `@group` |
| DSV4.1 Flash | ≥2（MLA/state/SWA） | true | `hybrid_block_key`，带 `@group` |

注意：

- `use_hybrid` 不是用户配置，是 `kv_cache_groups` 数量的推导结果。
- `@block` 不是全局 `cache_config.block_size`，而是 `grouped_block_size[group] = 该 group block_size × dcp_size`。
- PP>1 时 `namespace` 是 hash；PP=1 时为空（除非 kvpp）。
- `layout` hash 在 PP>1 时忽略 stage-local layer_names，避免不同 stage 产生不同的 layout identity。

---

## 12. 代码索引

| 内容 | 文件:行号 |
|---|---|
| `use_layerwise` / `backend` / `layerwise_data_plane` | `ascend_store_connector.py:138-143` |
| scheduler/worker 选择 | `ascend_store_connector.py:63-80` |
| base `uses_hybrid_kv_cache` | `metadata.py:255-261` |
| scheduler `use_hybrid` 赋值 | `pool_scheduler.py:72-73` |
| worker `use_hybrid` 赋值 | `pool_worker.py:198-199` |
| layerwise scheduler `_use_hybrid` | `layerwise/pool_scheduler.py:126-129` |
| layerwise worker `_compute_use_hybrid` | `layerwise/pool_worker.py:160-163` |
| `block_key_hybrid` | `layerwise/pool_scheduler.py:57`、`layerwise/pool_worker.py:136` |
| `bind_layerwise_keys` 调用（scheduler） | `layerwise/pool_scheduler.py:58-68` |
| `bind_layerwise_keys` 调用（worker） | `layerwise/pool_worker.py:146-156` |
| `grouped_block_size` | `pool_worker.py:205-208` |
| `infer_group_block_sizes` | `metadata.py:264-277` |
| `MooncakeBackend.bind_layerwise_keys` | `backend/mooncake_backend.py:312-395` |
| `make_block_key` | `backend/mooncake_layerwise.py:27-35` |
| `hybrid_block_key` | `backend/mooncake_layerwise.py:171-175` |
| `layerwise_topology_namespace` | `backend/mooncake_layerwise.py:56-109` |
| `hybrid_layout_id` | `backend/mooncake_layerwise.py:143-168` |
| `group_block_size_signature` | `backend/mooncake_layerwise.py:129-140` |
| `LayerwiseKeyBuilder` | `backend/layerwise_keys.py:10-47` |
| `get_sharded_mamba_group_ids` | `metadata.py:280-295` |
| DCP 校验 | `backend/mooncake_backend.py:329-357` |
