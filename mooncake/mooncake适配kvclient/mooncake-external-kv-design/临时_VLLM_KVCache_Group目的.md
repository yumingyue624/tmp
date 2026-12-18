# vLLM / vLLM-Ascend 为什么引入 KV Cache Group

更新时间：2026-11-13

临时笔记，用于同步“group 的目的、引入时间、解决的问题”。

---

## 1. 一句话

**Group 是为了把“不同种类的 KV cache”隔离成独立的 block table / manager / 回收策略，让 hybrid 模型不必退化成全部 full attention，从而省显存并支持多种 attention。**

`KVCacheGroupSpec` 的定义：

> layers that share the same KV cache block table；这些层在 KV cache manager 里被当成一个逻辑层。

代码：`vllm/v1/kv_cache_interface.py:585-595`。

---

## 2. 为什么需要 group

一个模型里可能有多种 KV cache：

| 类型 | 回收策略 | 能否前缀缓存 |
|---|---|---|
| Full attention | 全部保留 | 是 |
| Sliding window | 丢窗口外 | `bounded_replay` 时为否 |
| Mamba / SSM state | 环形/固定容量 | 视配置 |
| MLA + indexer | 独立物理区域 | 是 |
| Compressed KV / state | 不同 page size | 视配置 |
| Draft / MTP / DSpark | 非因果、独立层 | 视配置 |

如果全部塞进一个 group：

- block table 无法同时表达“全保留”和“只保留窗口”；
- 不同 page size / block_size 无法共用一套分配；
- 回收策略冲突；
- 前缀 hash / 命中语义混乱。

所以 group 的作用是：

1. **同 group**：共享一张 block table、一套 spec、一个 manager（`FullAttentionManager` / `SlidingWindowManager` / `MambaManager`）。
2. **不同 group**：各自独立分配、回收、前缀缓存。
3. hybrid 模型可以不退化成“全部 full attention”，从而省显存。
4. 支持 PP 不对称、不同 group 不同 block_size、同类型不同 hidden size。

---

## 3. 解决的具体问题

### 之前

- KV cache manager 假设所有层同一种 spec / page size；
- hybrid 模型要么禁用 hybrid manager，退化为 full attention 分配，**浪费显存**；
- Mamba/SSM、sliding window、indexer、压缩 state 无法共用一套 block table；
- PP 不对称、不同 block_size、不同 hidden size 难以表达。

### 之后

- 每个 group 独立 spec / manager / block table；
- 支持 full + SW、Mamba + attention、MLA + indexer、draft、state、压缩等混合模型；
- 省显存：
  - sliding window 丢窗口外；
  - Mamba state 用环形/固定容量；
  - 压缩 cache 用不同 page size；
- 支持：
  - PP 下每个 stage 按 group 对齐；
  - 不同 group 不同 block_size（#29143）；
  - 同类型不同 hidden size（`UniformTypeKVCacheSpecs`，#25101）。

---

## 4. 引入时间线

日期来自本地 git 历史，官方仓库需复核。

### vLLM 核心抽象

| 时间 | 提交 | 内容 |
|---|---|---|
| 2025-03-21 | `93a00d7dd` `[v1] Refactor KVCacheConfig (#14079)` | 引入 `KVCacheGroupSpec` / `kv_cache_groups` |
| 2025-07-04 | `2f35a022e` `Enable V1 for Hybrid SSM/Attention Models (#20016)` | Hybrid SSM/attention |
| 2025-07-15 | `4ffd963fa` `[v1][core] Support for attention free models (#20811)` | attention-free |
| 2025-07-30 | `555e7225b` `[v1][attention] Support Hybrid Allocator + FlashInfer (#21412)` | Hybrid Allocator + FlashInfer |
| 2025-09-14 | `8e5cdcda4` `[Hybrid Allocator] Support Pipeline Parallel (#23974)` | PP 下按 group 分配 |
| 2025-09-19 | `9607d5eb4` `[Hybrid Allocator] Support full attention with different hidden size (#25101)` | `UniformTypeKVCacheSpecs` |
| 2025-11-25 | `48ddb02b7` `[Hybrid Allocator] Support KV cache groups with different block_size (#29143)` | 不同 group 不同 block_size |

### vLLM-Ascend 专用分组

| 时间 | 提交 | 内容 |
|---|---|---|
| 2026-10-29 | `bed50c167` `Add GLM KDA RecoverSSM framework integration (#20131)` | 本地历史中 `AscendKVCacheConfigBuilder` 最早出现 |
| 2026-10-30 | `33b77e4f7` `Add Qwen3.8 Flash Next support (#16981)` | Qwen3.8 分组 |
| 2026-11-06 | `743e1f1cf` `Adapt Ascend KV cache planning to upstream KVCacheConfigBuilder (#18359)` | 对齐上游 builder |
| 2026-11-10 | `8e07a81fc` `Integrate Kimi K3.1 on main (#20878)` | Kimi K3.1 分组 |

vLLM-Ascend 的 `AscendKVCacheConfigBuilder` 把 Ascend 特有布局映射到 group 抽象：

- DSV4.1 shared-tuple / padding（MLA/state/SWA/draft）
- GLM 5.2 主 MLA + indexer
- Kimi K3.1 / Qwen3.8 Flash Next
- A5 packed cache、C8 indexer、bounded replay

代码：`core/kv_cache_config_builder.py:52-88`。

---

## 5. group 的三种形态

| 形态 | 条件 | page size |
|---|---|---|
| 完全相同的 spec | 所有层 `merge` 成功 | 单个 spec 的 page size |
| `UniformTypeKVCacheSpecs` | 同 spec 类型 + 同 block_size | 各层 page size 之和 |
| 多类型多 group | 类型/block_size 不同 | 每组各自计算，必要时 padding |

关键代码：

- `get_kv_cache_groups`：`vllm/v1/core/kv_cache_utils.py:1240-1280`
- `is_kv_cache_spec_uniform`：`:777-799`
- `UniformTypeKVCacheSpecs.is_uniform_type`：`vllm/v1/kv_cache_interface.py:521-560`
- `page_size_bytes = sum(...)`：`vllm/v1/kv_cache_interface.py:509-511`
- 多类型分组：`vllm/v1/core/kv_cache_utils.py:970-1089`

---

## 6. 对 Store / KVClient 的意义

- group 就是**对象大小的边界**；
- key 里有 `@group`（非 layerwise；layerwise hybrid 也有）；
- 同 group 的完整 block 大小一致，不同 group 可以不同；
- DSV4.1 通过 `page_size_padded` 尽量把各 group 对齐到同一个 per-block 大小，但成员数不足或不可缓存的 group 仍可能不同；
- 不能靠 key 文本判断 KV vs index；要按 group/spec 布局算大小。

---

## 7. 证据索引

| 内容 | 文件:行号 |
|---|---|
| `KVCacheGroupSpec` 定义 | `vllm/v1/kv_cache_interface.py:585-595` |
| `UniformTypeKVCacheSpecs` | `vllm/v1/kv_cache_interface.py:499-572` |
| `is_uniform_type` | `vllm/v1/kv_cache_interface.py:521-560` |
| page size 求和 | `vllm/v1/kv_cache_interface.py:509-511` |
| group 生成 | `vllm/v1/core/kv_cache_utils.py:1240-1280` |
| 多类型分组 | `vllm/v1/core/kv_cache_utils.py:970-1089` |
| Ascend group builder | `vllm-ascend/core/kv_cache_config_builder.py:52-88` |
| DSV4.1 分组/padding | `vllm-ascend/models/deepseek_v41/cache_config.py:154-243` |
| GLM 主 MLA + indexer | `vllm-ascend/core/kv_cache_interface.py:313-319` |
| `non_causal` 拆组 | `vllm-ascend/core/kv_cache_interface.py:280-283` |
