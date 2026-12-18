# vLLM-Ascend + Mooncake Store：Key 格式与对象大小调查

更新时间：2026-11-13

适用前提：`kv_connector=AscendStoreConnector`（旧名 `MooncakeConnectorStoreV1`）+ `backend=mooncake`。

核对基线：官方仓 `vllm-project/vllm-ascend`，`main@8cce8b8`（2026-11-12）。仓库 origin 指向官方仓；远程 raw 拉取在本机超时，因此以该 main 快照为准。代码仍在演进，结论需按最新 SHA 复核。

本文回答三个问题：

1. vLLM-Ascend 接 Mooncake Store 时，不同配置下的 key 长什么样。
2. key 里是否包含 `kv` / `index` / `state` 这些名字。
3. GLM 5.2 和 DeepSeek V4.1 Flash 在相同模型/TP 等配置下，不同 key 的对象大小为什么不同。

---

## 1. 三种模式

Mooncake Store 只有两种 layerwise 数据面相关形态，加上非 layerwise，共三种：

| 模式 | 开关 | 对象粒度 | key 里有 layer_id？ |
|---|---|---|---|
| 非 layerwise | `use_layerwise=false` | 一个 block 一个对象，所有层作为多 buffer 一起写 | 否，`PoolKey` |
| block_key layerwise | `use_layerwise=true`，backend=mooncake | 一个 block 一个对象，层是对象内 range | 否，block key |
| gva layerwise | `use_layerwise=true`，backend=memcache | 一个 block 的每一层一个对象 | 是，`LayerPoolKey` |

注意：**per-layer 的 `@layer_id` key 不是 Mooncake Store**，是 `gva`（Memcache）路径。Mooncake Store 没有 per-layer key。

证据：

- `MooncakeBackend.layerwise_data_plane = "block_key"`：`backend/mooncake_backend.py:309`
- `MemcacheBackend.layerwise_data_plane = "gva"`：`backend/memcache_backend.py:145`
- base 默认 `None`：`backend/base.py:75`

---

## 2. Key 格式大全

### 2.1 非 layerwise（`PoolKey`）

```text
model@dcp:D@head_or_tp_rank:R@pp_rank:P@group:G@cache_role:kv@cache_family:F@<chunk_hash>
```

- `F` 取值：`default` / `c1` / `c2` / `c4` / `c128` / `mixed`
- `cache_role` 当前固定为 `kv`
- PCP 不单独出现在 key，折进 `head_or_tp_rank`：`group_tp_rank = tp_rank * pcp_size + pcp_rank`

证据：

- `metadata.py:157-167`
- `cache_family` 取值：`metadata.py:185-190、219-252`
- PCP 折入：`pool_worker.py:337-339`

### 2.2 layerwise 单 group（block key）

```text
PP=1： model@<block_hash>@<head_or_tp_rank>
PP>1： model@<namespace>@pp_rank:<stage>@<block_hash>@<head_or_tp_rank>
       namespace = mooncake_pp_v3:<digest>
```

证据：

- `backend/mooncake_layerwise.py:27-35`
- PP namespace：`backend/mooncake_layerwise.py:97-109`

### 2.3 layerwise 多 group（hybrid key）

```text
model@mooncake_hybrid_v1:<layout>[@pp_rank:<stage>]@group:<gid>@block:<block_size>@<block_hash>@<head_or_tp_rank>
```

`<layout>` 的 hash 输入里包含 PP namespace。

证据：`backend/mooncake_layerwise.py:171-175`

### 2.4 PCP 后缀

对属于 PCP sharded group 的 key，统一后置追加：

```text
<base_key>@pcp_size:N@pcp_rank:R
```

证据：`backend/layerwise_keys.py:18-23`

### 2.5 gva（Memcache）per-layer key

```text
model@dcp:D@head_or_tp_rank:R@group:G@cache_role:kv@cache_family:F@layer_id:N@<chunk_hash>
```

证据：`layerwise/metadata.py:38-48`

---

## 3. 这些 key 的关系：分支 + 字段 + 后缀

不是同一层级的并列格式，而是：

```text
use_layerwise?
│
├─ false → 非 layerwise：PoolKey
│    model@dcp:D@head_or_tp_rank:R@pp_rank:P@group:G@cache_role:kv@cache_family:F@<chunk_hash>
│
└─ true（backend=mooncake）
     │
     ├─ 单 group → make_block_key
     │    PP=1： model@<block_hash>@<head>
     │    PP>1： model@<namespace>@pp_rank:<stage>@<block_hash>@<head>
     │
     └─ 多 group（hybrid）→ hybrid_block_key
          model@mooncake_hybrid_v1:<layout>[@pp_rank:<stage>]@group:<gid>@block:<size>@<block_hash>@<head>

     单 group / hybrid 的 base key 再交给 LayerwiseKeyBuilder：
        如果 group ∈ PCP sharded group：
            base_key + "@pcp_size:N@pcp_rank:R"
```

| 项 | 关系 |
|---|---|
| 非 layerwise key | 和 layerwise block key **互斥**，由 `use_layerwise` 决定 |
| block key | layerwise 的**单 group 分支** |
| hybrid key | layerwise 的**多 group 分支**，和 block key **互斥** |
| PP namespace | 不是独立 key；是 block key 的**中间字段**（PP>1 时插入），同时参与 hybrid 的 `<layout>` hash |
| PCP 后缀 | 不是独立 key；是**统一后置拼接**，可拼在 block key 或 hybrid key 后面 |
| cache_family | 不是 key 格式；是**非 layerwise key 里的一个字段值** |

---

## 4. key 中是否包含 kv / index / state 的名字

直接回答（Mooncake Store）：

- **`index`：任何 key 里都没有。**
- **`state`：没有。** `cache_role=state` 只是接口占位，当前代码只传 `kv`。
- **`kv`：只在非 layerwise key 里出现，固定为 `@cache_role:kv`，不是区分字段。**
- **layerwise 的 block key：三个名字都没有。**

对 GLM 5.2：

- 主 KV：`AscendMLAAttentionSpec`
- index：`AscendSFAIndexerCacheSpec`（layer 名 `...indexer.k_cache`）
- 默认在同一个 UniformType group，index 不是单独 key：`core/kv_cache_interface.py:313-319`
- 如果某些配置把 index 拆成独立 group，`@group` 会不同，但 key 仍不写 `index`

结论：**不能靠 key 文本判断对象是 KV 还是 index**；只能按 group / spec / layer 布局算大小。

---

## 5. 对象大小定义

完整 block 的对象大小：

```text
S_g = sum(group_block_len[g]) = Σ_{cache buffer i ∈ group g} block_len_i
```

full block 时：

```text
size_i = block_len_i × (end - start) / block_size = block_len_i
```

证据：

- 非 layerwise：`metadata.py:477-517`（`prepare_value`）
- 单 group layerwise：`layerwise/pool_worker.py:868-873`
- 多 group layerwise：`backend/mooncake_layerwise.py:305`
  `worker._start_layerwise_put_keys(new, sum(worker.group_block_len[group]))`

layerwise 与否只改变 key 粒度，不改变“一个 group 一个完整 block 的总大小”这个定义。

---

## 6. GLM 5.2

### 6.1 分组

GLM 5.2 是 `GlmMoeDsaForCausalLM`：`models/__init__.py:90`。

- 主 KV：`AscendMLAAttentionSpec`
- index：`AscendSFAIndexerCacheSpec`
- 默认 generic 分组 → 两者在同一个 group（`core/kv_cache_interface.py:313-319`）

默认 1 个 group：

```text
S = N_layers × (P_main + P_index)

P_main  = storage_block_size × num_kv_heads
          × (head_size × dtype_bytes + scale_dim × scale_bytes)
P_index = block_size × num_kv_heads × sfa_dcp_replicated_indexer_size
          × (head_size × dtype_bytes + scale_dim × scale_bytes)
```

公式来源：`core/kv_cache_interface.py:243-249、347-354`。

###  相同模型及配置下，哪些情况key大小不同

| 情况 | 是否不同 | 原因 |
|---|---|---|
| PP>1 且 stage 层数不均衡 | **不同** | 每个 stage 只存自己的层；`mooncake_layerwise.py:112-126` 允许不均衡 partition |
| group不同（MLA / state / SWA / draft SWA） MTP/draft 单独成 group | **不同** | key 里有 @group（非 layerwise）或 mooncake_hybrid_v1...@group（layerwise hybrid） |
| 非 layerwise 保存 partial chunk | **可能更小** | `size = block_len × (end-start) / block_size` 默认 discard_partial_chunks=true：所有 key 都是 full block，大小一致。设成 false：同一个请求的最后一个 key 可能比其他 key 小。 |
| layerwise 的 `_lastblock` | **不变** | `batch_put_start` 仍按完整 `S_g` 分配（`layerwise/pool_worker.py:944-946、868-873`）layerwise_offload=false：不保存 partial block，_lastblock 不会出现。layerwise_offload=true：partial block 保存为 {req_id}_lastblock，用于同一个请求的 offload/恢复。Mooncake Store 的 block_key 路径不启用它 |


结论：**GLM 5.2 在 PP=1、单 group、只存完整 block 时，所有 key 对象大小一样。**

---

## 7. DeepSeek V4.1 Flash

### 7.1 多 group 是常态

`models/deepseek_v41/cache_config.py:150-260` 的 `group_cache_specs` 会生成：

| group | 内容 | 大小 |
|---|---|---|
| MLA group | `kv + index + folded index` 等 `AscendMLAAttentionSpec` | 最大，约 `Σ page_sizes` |
| State group | `CircularBufferSpec` | `num_state × page_size` |
| SWA group（按列拆） | 每列一个 `UniformTypeKVCacheSpecs` | `num_slots_in_column × page_size` |
| Draft SWA group | MTP 的 SWA | 又一种大小 |

`padded` 规则（`:200-225`）：

- kv：`page_size_padded = kv_bytes`
- index：`index_bytes` 或 `page_size - kv_bytes`
- folded：`page_size - kv_bytes - index_bytes`
- state/SWA alias：`page_size_padded = page_size`

因此：

```text
MLA group   = Σ_slot page_size        （最大，等于整个 block 总容量）
State group = num_states × page_size  （子集）
SWA group   = num_slots × page_size   （子集，按 column）
```

`get_deepseek_v41_pool_bytes_per_block` 返回 `sum(page_sizes)`，即 MLA group 总大小（`:260-263`）。

### 7.2 相同配置下，哪些情况大小不同

| 情况 | 是否不同 | 原因 |
|---|---|---|
| **不同 group**（MLA / state / SWA / draft SWA） | **不同** | key 里有 `@group`（非 layerwise）或 `mooncake_hybrid_v1...@group`（layerwise hybrid） |
| **不同 cache_family**（c1/c2/c4/c128/mixed） | **不同（一个group的cache_family是确定的）** | 压缩比不同，page 布局不同；**在固定模型和配置下，同一个 group 的 `cache_family` 是确定的**`metadata.py:185-252` |
| **source layer 组 vs 非 source 组** | **不同** | c1/c2 只有 `kv_source_layer_ids` 等源层持有，层数少；c4/c128 所有相关层都有 |
| **PP>1 且不均衡** | **不同** | 每个 stage 层数不同 |
| **PCP-sharded state 组 vs 非 sharded 组** | **不同** | 每个 rank 只持有自己的 shard |
| **MTP/draft SWA 组** | **不同** | 单独 group，层数和规格不同 |
| **bounded_replay SWA** | **没有 key** | `prefix_cacheable=False`（`core/kv_cache_interface.py:413-414`），不进 store |
| **partial chunk（非 layerwise）** | **可能更小** | 按实际 token 数计算 |
| **同一 group 内不同 block** | **相同** | group 总大小固定；即使某些层 `page_size_padded` 不同，group 求和后固定 |

结论：**DeepSeek V4.1 Flash 即使模型和 TP 完全相同，MLA / state / SWA / draft SWA 之间的 key 大小也不一样，不能放进同一个固定大小 namespace。**

---

## 8. 同配置下大小差异汇总

| 因素 | GLM 5.2 | DeepSeek V4.1 Flash |
|---|---|---|
| 不同 block hash | 相同 | 同 group 内相同 |
| kv vs index | 相同（同对象） | 同 group 内相同（MLA group 内） |
| TP rank | 相同（等价 shard） | 相同（等价 shard） |
| PP stage 不均衡 | 不同 | 不同 |
| partial block | 非 layerwise 可能更小 | 非 layerwise 可能更小 |
| 不同 group | 通常没有；MTP 拆组时才有 | **必然有，且大小不同** |
| cache_family | 无差异（default） | c1/c2/c4/c128/mixed 不同 |
| PCP/DCP shard | 按 group 是否 sharded | 按 group 是否 sharded |
| bounded_replay SWA | 不涉及 | 不产生 key（不落池） |

一句话：

- **GLM 5.2**：PP=1、单 group、完整 block → 所有 key 一样大。
- **DeepSeek V4.1 Flash**：必然存在多种 group，**不同 group 的 key 大小不同**；size 要按 `(group, PP stage, PCP shard)` 分组。

---

## 9. 对 ASU 固定大小 namespace 的建议

namespace 划分至少要是：

```text
(model, group, PP stage, TP/DCP/PCP, dtype/layout)
```

- **GLM 5.2**：PP=1、单 group、full block 时可以一个 namespace；PP>1 要按 stage 再分。
- **DeepSeek V4.1 Flash**：**至少按 group 分**；MLA / state / SWA / draft SWA 不能混在一个固定大小 namespace。
- 同一 namespace 内只放**同一 group 的完整 block key**；partial block 要么单独处理，要么不落池。
- 不能靠 key 文本判断 KV vs index；要按 group/spec 布局算大小。

---

## 10. 证据索引

| 内容 | 文件:行号 |
|---|---|
| 非 layerwise key | `metadata.py:157-167` |
| cache_family 取值 | `metadata.py:185-190、219-252` |
| PCP 折入 head_or_tp_rank | `pool_worker.py:337-339` |
| 对象大小（非 layerwise） | `metadata.py:477-517` |
| 单 group layerwise block key | `backend/mooncake_layerwise.py:27-35` |
| PP namespace | `backend/mooncake_layerwise.py:97-109` |
| hybrid key | `backend/mooncake_layerwise.py:171-175` |
| PCP 后缀 | `backend/layerwise_keys.py:18-23` |
| gva per-layer key | `layerwise/metadata.py:38-48` |
| 单 group layerwise 对象大小 | `layerwise/pool_worker.py:868-873` |
| 多 group layerwise 对象大小 | `backend/mooncake_layerwise.py:305` |
| GLM 5.2 模型注册 | `models/__init__.py:90` |
| 主 MLA / indexer spec | `core/kv_cache_interface.py:191-196、313-319、243-249、347-354` |
| indexer spec 创建 | `worker/v2/attn_utils.py:348-386` |
| 非因果 draft 拆组 | `core/kv_cache_interface.py:280-283` |
| `prefix_cacheable`（SWA bounded replay） | `core/kv_cache_interface.py:413-414` |
| DSV4.1 分组与 padding | `models/deepseek_v41/cache_config.py:150-260` |
| DSV4.1 pool bytes | `models/deepseek_v41/cache_config.py:260-263` |
| PP 不均匀允许 | `backend/mooncake_layerwise.py:112-126` |
| partial block key | `layerwise/pool_worker.py:944-946` |

---

## 11. 限制

- 本文以 `main@8cce8b8` 为准；代码后续可能变化。
- 具体字节数需要模型的 `block_size`、`head_size`、`dtype`、TP/PP 等配置，本文给的是可代入的公式。
- 当前 main 已支持多 group 的 layerwise 对象大小按 group 取 `sum(group_block_len[group])`；PR #16004 合入时还不支持 hybrid/多 group，这一点属于后续演进。
