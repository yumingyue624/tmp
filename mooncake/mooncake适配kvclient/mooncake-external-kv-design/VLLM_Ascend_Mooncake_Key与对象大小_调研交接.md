# vLLM-Ascend + Mooncake Store：Key 与对象大小调研交接

更新时间：2026-11-13

面向对象：接手继续调研 **SGLang / vLLM** 的同学。本文只写最终结论、必要依据和待核实项，尽量减少对话过程。

---

## 0. 一句话背景

当前项目要把 KVClient（ASU）接到 Mooncake Store 的外部存储路径。ASU 的新限制是：

> **同一个 namespace 内，每个 key 对应的内容大小必须一致，由用户提前在 ASU 配置 namespace 与大小。**

因此需要先搞清楚：不同推理引擎（vLLM-Ascend / SGLang / vLLM）在 Mooncake 上生成的 key 是什么、一个 key 对应的对象有多大、同一模型/配置下哪些 key 大小不同。

本文已完成 **vLLM-Ascend + Mooncake Store** 的梳理；SGLang / vLLM 还没系统展开。

---

## 1. 核对基线

- 官方仓：`vllm-project/vllm-ascend`
- 本地工作区：`D:\workspace\vllm-ascend`
- origin：`git@github.com:vllm-project/vllm-ascend.git`
- 分支：`main`
- HEAD：`8cce8b8`（2026-11-12）
- 远程 raw 拉取在本机超时，因此本文以该 main 快照为准。新 session 开始前请重新 `git log -1` 确认。
- 相关历史文档（同目录）：
  - `VLLM_Ascend_Mooncake_Store_Key与对象大小调查.md`：更细的 key/大小调查
  - `sglang-mooncake-key-summary.md`：SGLang key 摘要（版本 `5b0be031e7`）
  - `Mooncake_KVClient_项目交接.md`：项目总交接，§9 提到 SWA/不同大小 KV

---

## 2. 术语速查

| 名词 | 含义 |
|---|---|
| KV cache | 每层 attention 缓存的 K/V；MLA 是压缩 latent + rope；DSA/SFA 还有 indexer cache |
| block / page | vLLM 按固定 token 数（如 128）管理 KV，block 是分配和传输的最小单位 |
| block hash | block 内容的指纹，用于前缀缓存 |
| block table | 逻辑块 → 物理块的映射 |
| group | 一组共享同一套 KV cache 规格和 block table 的层；`KVCacheGroupSpec = layer_names + kv_cache_spec` |
| prefix cache | 内容 hash 的跨请求共享缓存 |
| offload | 把 KV 写到 store/DRAM/SSD，腾出 HBM；需要时再恢复 |
| speculative decoding | 投机解码：draft 先猜 token，target 并行验证 |
| target | 正式模型 |
| draft | 草稿模型/草稿头，负责猜 token |
| MTP | Multi-Token Prediction，模型自带的 draft head（如 DeepSeek MTP） |
| DSpark | 一种并行 draft 架构；vllm-ascend 的 `Glm5DSpark` 用 GLM MLA backbone + DSpark heads |
| `non_causal_multi_token_decode` | spec 标记：draft 层一次并行解码多个 token，且 token 间非因果可见 |

---

## 3. 连接器/后端拓扑（先别混）

```text
kv_connector
├─ P2P 直传（无 store、无 key）
│  ├─ MooncakeConnector / V1 / V2 / Pull / Push / Hybrid
│  └─ MooncakeLayerwiseConnector
│        └─ 底层：Mooncake TransferEngine（mooncake.engine）
│
└─ AscendStoreConnector（旧名 MooncakeConnectorStoreV1）
   = Store / KV Pool / 前缀缓存
   └─ backend 三选一：
      ├─ mooncake  → Mooncake Store（对象存储 + mooncake_master）
      ├─ memcache  → 华为 MemCache（memcache_hybrid）
      └─ yuanrong  → Yuanrong（HIXL）
```

关键区分：

| 项 | Mooncake Store | Mooncake P2P |
|---|---|---|
| 有没有 key | 有：block hash / request 级 key | **没有**，只有地址 |
| 定位方式 | 对象 key + range offset | `kv_caches_base_addr` + TransferEngine |
| 用途 | 前缀缓存 + 请求级 offload | P/D 之间直接搬 KV |
| 代码 | `kv_pool/ascend_store/` | `kv_p2p/mooncake_connector.py` |

名字坑：

- `MooncakeConnectorStoreV1` 是 **Store**，不是 p2p。
- `MooncakeLayerwiseConnector` 是 **p2p layerwise**。
- PR #16004 改的是 `AscendStoreConnector + backend=mooncake + use_layerwise=true` 的 **Store layerwise**，不是 p2p。

---

## 4. Mooncake Store 的 key 格式

前提：`kv_connector=AscendStoreConnector` + `backend=mooncake`。

### 4.1 三种模式

| 模式 | 开关 | 对象粒度 | key 里有 layer_id？ |
|---|---|---|---|
| 非 layerwise | `use_layerwise=false` | 一个 block 一个对象，所有层作为多 buffer | 否，`PoolKey` |
| block_key layerwise | `use_layerwise=true`，backend=mooncake | 一个 block 一个对象，层是对象内 range | 否，block key |
| gva layerwise | `use_layerwise=true`，backend=memcache | 一个 block 的每一层一个对象 | 是，`LayerPoolKey` |

注意：**per-layer 的 `@layer_id` key 不是 Mooncake Store**，是 gva/Memcache 路径。Mooncake Store 没有 per-layer key。

证据：

- `MooncakeBackend.layerwise_data_plane = "block_key"`：`backend/mooncake_backend.py:309`
- `MemcacheBackend.layerwise_data_plane = "gva"`：`backend/memcache_backend.py:145`

### 4.2 非 layerwise key

```text
model@dcp:D@head_or_tp_rank:R@pp_rank:P@group:G@cache_role:kv@cache_family:F@<chunk_hash>
```

- `F`：`default` / `c1` / `c2` / `c4` / `c128` / `mixed`
- `cache_role` 当前固定 `kv`
- PCP 不单独出现，折进 `head_or_tp_rank`：`tp_rank * pcp_size + pcp_rank`

证据：

- `metadata.py:157-167`
- `cache_family`：`metadata.py:185-190、219-252`
- PCP 折入：`pool_worker.py:337-339`

### 4.3 layerwise 单 group（block key）

```text
PP=1： model@<block_hash>@<head_or_tp_rank>
PP>1： model@<namespace>@pp_rank:<stage>@<block_hash>@<head_or_tp_rank>
       namespace = mooncake_pp_v3:<digest>
```

证据：

- `backend/mooncake_layerwise.py:27-35`
- PP namespace：`backend/mooncake_layerwise.py:97-109`

### 4.4 layerwise 多 group（hybrid key）

```text
model@mooncake_hybrid_v1:<layout>[@pp_rank:<stage>]@group:<gid>@block:<block_size>@<block_hash>@<head_or_tp_rank>
```

`<layout>` hash 的输入包含 PP namespace。

证据：`backend/mooncake_layerwise.py:171-175`

### 4.5 PCP 后缀

属于 PCP sharded group 的 key，统一后置追加：

```text
<base_key>@pcp_size:N@pcp_rank:R
```

证据：`backend/layerwise_keys.py:18-23`

### 4.6 gva（Memcache）per-layer key

```text
model@dcp:D@head_or_tp_rank:R@group:G@cache_role:kv@cache_family:F@layer_id:N@<chunk_hash>
```

证据：`layerwise/metadata.py:38-48`

### 4.7 key 各部分关系：分支 + 字段 + 后缀

```text
use_layerwise?
│
├─ false → 非 layerwise：PoolKey
│
└─ true（backend=mooncake）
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
| 非 layerwise key | 和 layerwise block key **互斥** |
| block key | layerwise 的单 group 分支 |
| hybrid key | layerwise 的多 group 分支，和 block key **互斥** |
| PP namespace | 不是独立 key；是 block key 的中间字段，同时参与 hybrid 的 layout hash |
| PCP 后缀 | 不是独立 key；是统一后置拼接 |
| cache_family | 不是 key 格式；是非 layerwise key 的字段值 |

### 4.8 key 里有没有 kv / index / state 名字

结论（Mooncake Store）：

- **`index`：任何 key 里都没有。**
- **`state`：没有。** `cache_role=state` 只是接口占位，当前只传 `kv`。
- **`kv`：只在非 layerwise key 里出现，固定 `@cache_role:kv`，不是区分字段。**
- layerwise block key：三个名字都没有。

GLM 5.2：

- 主 KV：`AscendMLAAttentionSpec`
- index：`AscendSFAIndexerCacheSpec`（layer 名 `...indexer.k_cache`）
- 默认同 group，index 不是单独 key：`core/kv_cache_interface.py:313-319`
- 如果某些配置把 index 拆成独立 group，`@group` 会不同，但 key 仍不写 `index`

**不能靠 key 文本判断对象是 KV 还是 index。**

---

## 5. Group 与对象大小

### 5.1 对象大小定义

```text
S_g = sum(group_block_len[g]) = Σ_{cache buffer i ∈ group g} block_len_i
```

full block 时：

```text
size_i = block_len_i × (end - start) / block_size = block_len_i
```

证据：

- 非 layerwise：`metadata.py:477-517`
- 单 group layerwise：`layerwise/pool_worker.py:868-873`
- 多 group layerwise：`backend/mooncake_layerwise.py:305`
  `worker._start_layerwise_put_keys(new, sum(worker.group_block_len[group]))`

### 5.2 group 的三条分组路径（重要）

`get_kv_cache_groups`（`vllm/v1/core/kv_cache_utils.py:1240-1280`）：

1. **`is_kv_cache_spec_uniform`** → 所有层合并成一个 spec → 一个 group
2. **`UniformTypeKVCacheSpecs.from_specs`** → 同类型 + 同 block_size → 一个 group，保留每层 spec
3. **否则** → 先 `unify_kv_cache_spec_page_size`，再按类型/模式拆多个 group

#### 路径 A：完全相同的 spec

`is_kv_cache_spec_uniform` 调用 `merge`，`FullAttentionSpec.merge` 会逐个检查 `AttentionSpec` 字段：

```python
for spec in specs:
    for f in fields(AttentionSpec):
        assert getattr(spec, f.name) == getattr(merged_spec, f.name)
```

见 `vllm/v1/kv_cache_interface.py:235-240`。

这包含 `block_size / num_kv_heads / head_size / head_size_v / dtype / kv_quant_mode / page_size_padded`。

`AscendMLAAttentionSpec.merge` 还检查 Ascend layout 字段和 `non_causal_multi_token_decode`：

- `vllm-ascend/core/kv_cache_interface.py:262-283`

**所以“dtype/head_size/num_kv_heads/layout 全部相同”只适用于路径 A。**

#### 路径 B：`UniformTypeKVCacheSpecs`

`is_uniform_type` 只检查：

- block_size 唯一
- spec 类型一致（FullAttention / CrossAttention / SlidingWindow（同 window）/ ChunkedLocal（同 chunk）/ Mamba（同 speculative blocks））

**不检查 dtype / head_size / num_kv_heads / page_size。**

见 `vllm/v1/kv_cache_interface.py:521-560`。

group 大小：

```python
page_size_bytes = sum(spec.page_size_bytes for spec in kv_cache_specs.values())
```

见 `vllm/v1/kv_cache_interface.py:509-511`。

**所以主 MLA（bf16、head 576）和 indexer（uint8、head 132）可以同组，尽管 dtype/head_size 完全不同。**

#### 路径 C：不同类型 / 不同 block_size

- `unify_kv_cache_spec_page_size`：通过增大较小层的 block_size 对齐 page size；不能整除则报错
- `_get_kv_cache_groups_uniform_page_size`：按类型拆组、必要时 padding，保证每组层数相同

见 `vllm/v1/core/kv_cache_utils.py:925-962、970-1089`。

### 5.3 page size 公式

| spec | 公式 | 代码 |
|---|---|---|
| 普通 attention | `2 × block_size × num_kv_heads × head_size × dtype_size` | `vllm/v1/kv_cache_interface.py:147-155` |
| MLA | `block_size × num_kv_heads × head_size × dtype_size` | `:303-314` |
| Ascend MLA | `storage_block_size × num_kv_heads × (head_size×dtype + scale_dim×scale_dtype)` | `vllm-ascend/core/kv_cache_interface.py:243-249` |
| Ascend SFA indexer | `block_size × num_kv_heads × sfa_dcp_replicated_indexer_size × (head_size×dtype + scale_dim×scale_dtype)` | `:347-354` |
| UniformType | 各层 page_size 之和 | `vllm/v1/kv_cache_interface.py:509-511` |

---

## 6. GLM 5.2

模型：`GlmMoeDsaForCausalLM`，vllm-ascend 注册为 `AscendGlmMoeDsaForCausalLM`（`models/__init__.py:90`）。

### 6.1 默认分组

- 主 KV：`AscendMLAAttentionSpec`
- index：`AscendSFAIndexerCacheSpec`
- 默认 generic 分组 → 两者在同一个 `UniformTypeKVCacheSpecs` group
- `cache_role=kv`，`cache_family=default`

默认 1 个 group：

```text
S = N_layers × (P_main + P_index)
```

### 6.2 同配置下哪些情况大小不同

| 情况 | 是否不同 | 原因 |
|---|---|---|
| PP>1 且 stage 层数不均衡 | **不同** | 每个 stage 只存自己的层；`mooncake_layerwise.py:112-126` 允许不均衡 |
| MTP/draft 单独成 group | **不同** | target 与 draft 层数不同；仅 `non_causal_multi_token_decode` 强制拆组（`core/kv_cache_interface.py:280-283`，目前只有 `models/glm5_dspark.py:41` 设置） |
| 非 layerwise 保存 partial chunk | **可能更小** | `discard_partial_chunks=false` 时按实际 token 数算 |
| layerwise 的 partial block | **不变** | Mooncake Store block_key 不存 partial；gva/Memcache 的 `_lastblock` 按 full `S_g` 分配 |
| 不同 block hash | 相同 | group 总大小固定 |
| kv vs index | 相同 | 同一个 key/对象 |
| TP rank | 相同 | 等价 shard |
| cache_family | 相同 | GLM 5.2 为 default |

结论：**PP=1、单 group、只存完整 block 时，所有 key 对象大小一样。**

---

## 7. DeepSeek V4.1 Flash

### 7.1 多 group 是常态

`models/deepseek_v41/cache_config.py:150-260` 的 `group_cache_specs` 会生成：

| group | 内容 | 大小 |
|---|---|---|
| MLA group | `kv + index + folded index` 等 | 最大，约 `Σ page_sizes` |
| State group | `CircularBufferSpec` | `num_state × page_size` |
| SWA group（按列拆） | 每列一个 `UniformTypeKVCacheSpecs` | `num_slots_in_column × page_size` |
| Draft SWA group | MTP 的 SWA | 又一种大小 |

`padded` 规则（`:200-225`）：

- kv：`page_size_padded = kv_bytes`
- index：`index_bytes` 或 `page_size - kv_bytes`
- folded：`page_size - kv_bytes - index_bytes`
- state/SWA alias：`page_size_padded = page_size`

所以：

```text
MLA group   = Σ_slot page_size        （最大，等于整个 block 总容量）
State group = num_states × page_size  （子集）
SWA group   = num_slots × page_size   （子集，按 column）
```

`get_deepseek_v41_pool_bytes_per_block` 返回 `sum(page_sizes)`，即 MLA group 总大小（`:260-263`）。

### 7.2 同配置下哪些情况大小不同

| 情况 | 是否不同 | 原因 |
|---|---|---|
| 不同 group（MLA/state/SWA/draft SWA） | **不同** | key 里有 `@group` |
| 不同 cache_family（c1/c2/c4/c128/mixed） | **不同** | 压缩比不同，page 布局不同 |
| source layer 组 vs 非 source 组 | **不同** | c1/c2 只有源层持有，层数少 |
| PP>1 且不均衡 | **不同** | 每个 stage 层数不同 |
| PCP-sharded state 组 vs 非 sharded | **不同** | 每个 rank 只持有自己的 shard |
| MTP/draft SWA 组 | **不同** | 单独 group，层数/规格不同 |
| bounded_replay SWA | **没有 key** | `prefix_cacheable=False`（`core/kv_cache_interface.py:413-414`） |
| partial chunk（非 layerwise） | **可能更小** | 按实际 token 数算 |
| 同一 group 内不同 block | **相同** | group 总大小固定 |

结论：**DeepSeek V4.1 Flash 即使模型和 TP 相同，不同 group 的 key 大小也不一样，不能放进同一个固定大小 namespace。**

---

## 8. Partial block 与 offload（重要更正）

### 8.1 Mooncake Store 不存 layerwise 的 partial block

- layerwise 的保存只按完整 block 切：`start_block = save_start_token // block_size`，`end_block = save_end_token // block_size`（`layerwise/pool_worker.py:926-927`）
- `_lastblock` 分支需要 `partial_block_index`，而 Mooncake Store 的 `layerwise_offload=False`，所以 `partial_block_index=None`
- 结论：**Mooncake Store block_key 不会生成 `_lastblock`，partial 尾巴不存**

### 8.2 非 layerwise 的 partial block

- 默认 `discard_partial_chunks=true`（`pool_scheduler.py:124-126`）→ `num_tokens_to_save` 向下对齐，partial 不存
- `discard_partial_chunks=false` → `num_tokens_to_save=target_token_len`，`process_tokens` 产出 partial block，`prepare_value` 按实际 token 数算 size：
  `size = block_len × (end-start) / block_size < block_len`
- 结论：**只有 `discard_partial_chunks=false` 时，非 layerwise 的最后一个 key 会更小**

### 8.3 `_lastblock` 与 `layerwise_offload` 更正

- `layerwise_offload` **只属于 gva/Memcache**：
  - `get_layerwise_reuse_config` 要求 `layerwise_data_plane == "gva"`（`layerwise/layerwise_cache_layout.py:146-150`）
  - `_init_layerwise_offload` 只在 `use_layerwise_transfer`（gva）时调用（`layerwise/pool_scheduler.py:55-56`）
- Mooncake Store 是 `block_key`，`layerwise_offload` 始终 False
- 所以 `_lastblock` 实际只会在 gva/Memcache 的 layerwise offload 路径出现
- gva 的 `_lastblock` 仍按 full `S_g` 分配，不会变小

### 8.4 `layerwise_offload` 是什么

由 layerwise buffer 复用布局推导：

```python
has_layer_reuse = len(reused_layers) > num_shared_buffers
```

见 `layerwise/layerwise_cache_layout.py:207-209`。

相关配置：

| 配置 | 含义 | 默认 |
|---|---|---|
| `layerwise_num_shared_buffers` | 实际分配多少物理 layer buffer | 等于 `num_layers` |
| `layerwise_independent_layers` | 永远独占 buffer 的层 | `[0]` |
| `layerwise_prefetch_layers` | 提前多少层预取 | 2 |

- 默认 `num_shared_buffers = num_layers` → 无复用 → offload false
- 调小 `num_shared_buffers`（例如 60 层只分配 4 个 buffer）→ 复用 → offload true
- offload true 时：buffer 复用前把旧 layer KV 写到 store，需要时再恢复
- partial block 也要 offload，key 是 `{req_id}_lastblock`，请求私有，不参与前缀命中

---

## 9. 同配置下大小差异汇总

| 因素 | GLM 5.2 | DeepSeek V4.1 Flash |
|---|---|---|
| 不同 block hash | 相同 | 同 group 内相同 |
| kv vs index | 相同（同对象） | 同 group 内相同（MLA group 内） |
| TP rank | 相同（等价 shard） | 相同（等价 shard） |
| PP stage 不均衡 | 不同 | 不同 |
| partial block | 非 layerwise `discard=false` 时更小 | 同左 |
| 不同 group | 通常没有；MTP/DSpark 拆组时才有 | **必然有，且大小不同** |
| cache_family | 无差异（default） | c1/c2/c4/c128/mixed 不同 |
| PCP/DCP shard | 按 group 是否 sharded | 按 group 是否 sharded |
| bounded_replay SWA | 不涉及 | 不产生 key |

一句话：

- **GLM 5.2**：PP=1、单 group、完整 block → 所有 key 一样大。
- **DeepSeek V4.1 Flash**：必然存在多种 group，**不同 group 的 key 大小不同**；size 要按 `(group, PP stage, PCP shard)` 分组。

---

## 10. 对 ASU namespace 的建议（vLLM-Ascend 侧）

namespace 划分至少要是：

```text
(model, group, PP stage, TP/DCP/PCP, dtype/layout)
```

- GLM 5.2：PP=1、单 group、full block 时可以一个 namespace；PP>1 要按 stage 再分。
- DeepSeek V4.1 Flash：至少按 group 分；MLA / state / SWA / draft SWA 不能混。
- 同一 namespace 只放同一 group 的完整 block key。
- 不能靠 key 文本判断 KV vs index；要按 group/spec 布局算大小。

---

## 11. 下一步：SGLang / vLLM 要调研什么

### 11.1 SGLang

现有材料：`sglang-mooncake-key-summary.md`（版本 `5b0be031e7`），已记录：

- key 前缀（model、拓扑）
- 内容指纹 H
- v1/v2 对象 key（MHA K/V、MLA、mixed、SWA、indexer、deepseek_v4 side pools）
- Direct linker 的 `_k` / `_indexer` 等后缀
- 单对象 side pool 名称列表
- 常见模型对象大小表

需要在新 session 重新核实/补齐：

1. 最新 SGLang 版本是否仍保持这些 key 规则；给出 `file:line`。
2. GLM 5.2（`GlmMoeDsaForCausalLM`）在 SGLang 里的 pool 结构：
   - main KV、indexer、是否同 group、key 后缀
   - `is_deepseek_dsa` / `dsa_layer_skips_topk` 是否导致逐层 index 差异
3. DeepSeek V4.1 Flash：
   - `group_cache_specs` / `deepseek_v4_memory_pool` 的 pool 列表
   - c1/c2/c4/c128/SWA/indexer/state 的 key 和大小
   - SWA 的 per-request window、TRAILING_PAGES、是否 1:1
4. SGLang 的“对象”粒度：
   - 一个 key = 一个 page × pool（所有层）？
   - 还是 per-layer？
   - 与 vllm-ascend 的“一个 key = 一个 block × group”对比
5. SGLang 是否也有 partial block、last block、offload 特例。
6. 产出：SGLang 侧每种 pool 的对象大小公式和“同配置下哪些 key 不同大小”的表。

### 11.2 vLLM（原生）

要调研：

1. vLLM 原生 KV cache spec / group 逻辑是否与 vllm-ascend 相同（本文的路径 A/B/C 来自 vLLM core）。
2. vLLM 是否有自己的 Mooncake connector / store 集成；key 格式是否与 vllm-ascend 的 AscendStoreConnector 一致。
3. vLLM 的 `KVCacheSpec` 对 GLM 5.2 indexer / DeepSeek V4.1 多 group 的处理。
4. vLLM 的 partial block / prefix cache / offload 语义。
5. 产出：vLLM 侧 key 与对象大小的对照表，标明与 vllm-ascend 的差异。

### 11.3 横向对比目标

最终需要一张表：

| 引擎 | 模型 | group/pool 结构 | 一个 key 的粒度 | key 是否区分 kv/index | 同配置下不同大小的情况 |
|---|---|---|---|---|---|
| vLLM-Ascend | GLM 5.2 | 单 group（main+indexer） | block × group | 否 | PP 不均衡、MTP/DSpark 拆组、非 layerwise partial |
| vLLM-Ascend | DSV4.1 Flash | 多 group（MLA/state/SWA） | block × group | 否 | 跨 group、cache_family、PP、PCP、partial |
| SGLang | GLM 5.2 | 待核实 | 待核实 | 待核实 | 待核实 |
| SGLang | DSV4.1 Flash | 待核实 | 待核实 | 待核实 | 待核实 |
| vLLM | 待核实 | 待核实 | 待核实 | 待核实 | 待核实 |

---

## 12. 已核实 / 待核实

### 已核实（vllm-ascend main@8cce8b8）

- 三种模式与 key 格式
- key 部分的分支/字段/后缀关系
- key 不含 index/state 名字
- group 三条分组路径、page size 公式、UniformType 求和
- GLM 5.2 单 group、DSV4.1 多 group
- partial block 行为、`_lastblock` 属于 gva/Memcache
- `layerwise_offload` 的推导与配置

### 待核实

- 最新远程 main 是否已变化（本机 raw 拉取超时）
- SGLang 最新版本的 key/pool 规则
- vLLM 原生 Mooncake 集成是否存在、key 格式
- 各模型实际 `block_size / head_size / dtype / TP` 下的具体字节数
- SGLang 的 partial block / offload 特例
- vLLM 对 GLM 5.2 indexer、DeepSeek V4.1 多 group 的处理

---

## 13. 代码索引（vLLM-Ascend / vLLM）

### vLLM-Ascend

| 内容 | 文件:行号 |
|---|---|
| 非 layerwise key | `metadata.py:157-167` |
| cache_family | `metadata.py:185-190、219-252` |
| PCP 折入 | `pool_worker.py:337-339` |
| 非 layerwise 对象大小 | `metadata.py:477-517` |
| block key | `backend/mooncake_layerwise.py:27-35` |
| PP namespace | `backend/mooncake_layerwise.py:97-109` |
| hybrid key | `backend/mooncake_layerwise.py:171-175` |
| PCP 后缀 | `backend/layerwise_keys.py:18-23` |
| gva per-layer key | `layerwise/metadata.py:38-48` |
| 单 group layerwise 对象大小 | `layerwise/pool_worker.py:868-873` |
| 多 group layerwise 对象大小 | `backend/mooncake_layerwise.py:305` |
| GLM 5.2 注册 | `models/__init__.py:90` |
| 主 MLA/indexer spec | `core/kv_cache_interface.py:191-196、313-319、243-249、347-354` |
| indexer spec 创建 | `worker/v2/attn_utils.py:348-386` |
| 非因果 draft 拆组 | `core/kv_cache_interface.py:280-283` |
| DSpark flag | `models/glm5_dspark.py:41` |
| `prefix_cacheable`（SWA bounded replay） | `core/kv_cache_interface.py:413-414` |
| DSV4.1 分组与 padding | `models/deepseek_v41/cache_config.py:150-260` |
| DSV4.1 pool bytes | `models/deepseek_v41/cache_config.py:260-263` |
| PP 不均匀允许 | `backend/mooncake_layerwise.py:112-126` |
| partial block key | `layerwise/pool_worker.py:944-946` |
| `discard_partial_chunks` 默认 | `pool_scheduler.py:124-126` |
| `layerwise_offload` gva-only | `layerwise/layerwise_cache_layout.py:146-150`、`layerwise/pool_scheduler.py:55-56` |
| layerwise reuse 布局 | `layerwise/layerwise_cache_layout.py:163-227` |

### vLLM

| 内容 | 文件:行号 |
|---|---|
| group 生成 | `vllm/v1/core/kv_cache_utils.py:1240-1280` |
| `is_kv_cache_spec_uniform` | `vllm/v1/core/kv_cache_utils.py:777-799` |
| `UniformTypeKVCacheSpecs` | `vllm/v1/kv_cache_interface.py:499-572` |
| `is_uniform_type` | `vllm/v1/kv_cache_interface.py:521-560` |
| `page_size_bytes` 求和 | `vllm/v1/kv_cache_interface.py:509-511` |
| `AttentionSpec` 字段 | `vllm/v1/kv_cache_interface.py:125-155` |
| `FullAttentionSpec.merge` | `vllm/v1/kv_cache_interface.py:204-240` |
| `MLAAttentionSpec` | `vllm/v1/kv_cache_interface.py:298-334` |
| `unify_kv_cache_spec_page_size` | `vllm/v1/core/kv_cache_utils.py:925-962` |
| 多类型分组 | `vllm/v1/core/kv_cache_utils.py:970-1089` |

---

## 14. 结论速查

1. Mooncake Store 的 key 不含 `index` / `state`；`kv` 只在非 layerwise key 里固定出现。
2. 一个 key 的对象大小 = `S_g = sum(group_block_len[g])`。
3. 一个 group 一种大小；多个 group 多种大小。
4. `UniformTypeKVCacheSpecs` 只要求同类型 + 同 block_size；dtype/head_size/page_size 可以不同，大小是各层之和。
5. GLM 5.2 默认单 group；PP 不均衡、MTP/DSpark 拆组、非 layerwise partial 是例外。
6. DeepSeek V4.1 Flash 天生多 group，跨 group 大小必然不同。
7. `_lastblock` 是 gva/Memcache 的 layerwise offload，不是 Mooncake Store。
8. Mooncake Store layerwise 不存 partial block；非 layerwise 默认也不存，只有 `discard_partial_chunks=false` 才存且更小。
9. 下一步：按本文第 11 节，先核实 SGLang 的 pool/key 规则，再核实 vLLM 原生集成，最后产出三引擎横向对照表。
