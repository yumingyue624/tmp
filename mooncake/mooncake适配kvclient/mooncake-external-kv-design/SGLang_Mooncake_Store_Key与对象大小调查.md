# SGLang + Mooncake Store：Key 格式与对象大小调查

更新时间：2026-11-16。

核查基线：官方仓 `sgl-project/sglang`，`main@ab0a701fbc0907497c66abae78cb63f9880f4ac2`。已通过 `git fetch origin main` 拉取；独立源码目录为 `D:/workspace/.codex-checks/sglang-layout-20261116`。

范围：Mooncake **Store/L3 缓存**，重点是 GLM-5.2、DeepSeek-V4.1-Flash；不将仅用于 PD 传输的 TransferEngine 路径混入存储对象分析。结论来自源码，未运行这两个完整模型的端到端推理。

**核心结论：同配置不等于所有 key 等长。应按“实际存储路径 + 缓存池/组件 + 本地层集合 + page 布局”判断。SGLang 的缓存池不能直接等同于 vLLM 的 UniformType group。**

## 1. 存储路径与对象粒度

| 路径 | 数据来源 | 完整对象的粒度 | 是否每层一个 key |
|---|---|---|---|
| 普通 HiCache + Mooncake | Host KV pool | MHA 通常 K/V 分对象；MLA 将一个 page 的多层数据放入一个对象 | 否 |
| 多缓存池 HiCache + Mooncake | 注册的 KV/indexer/SWA 等 Host pool | 按 pool 生成组件 key；各对象可以包含该池的多层 buffer | 否 |
| Unified cache + Mooncake direct linker | DevicePoolEntry，直接描述设备 buffer | 一个 pool 的一个 page 打包成一个对象；多个 buffer 使用多 buffer Put | 否 |
| direct linker 的 layerwise load | 同一个已存对象 | 按层生成目标 buffer 和对象内 offset，通过范围读加载 | 否；分层的是读取过程 |

主要调用关系：

```text
模型缓存池 → pool 描述/层映射 → page hash
                           ↓
                 按 pool 加组件后缀
                           ↓
          每个 key 对应 ptrs[]、sizes[]
                           ↓
       batch_put_from / batch_put_from_multi_buffers

layerwise load：相同对象 key + 各层对应的 ranges
               → batch_get_into_multi_buffer_ranges
```

依据：`storage/mooncake_store/mooncake_store.py` 的 `_get_hybrid_page_component_keys`、`_pack_multi_buffer_meta`、`_put_batch_zero_copy_impl`；`mooncake_direct_linker.py` 的 `load_all_layers`、`load_layer_wise`、`_get_layer_ranges`。

## 2. Key 格式：公共前缀 + page hash + 位置/组件后缀

### 2.1 公共前缀

```text
[extra_backend_tag_][model_name_]<page_hash>_<suffix>
```

`extra_backend_tag` 可选；模型名中的 `/` 替换为 `-`。DCP>1 时，公共前缀还包含：

```text
tp<TP总数>_dcp<DCP总数>_page<logical_page_size>_pp<PP总数>_cp<attention CP总数>
```

这些带名字的字段描述配置规模，后缀中的 rank/stage 描述当前分片。`extra_backend_tag` 是 key 文本隔离前缀，不是 KVClient 的协议 namespace，也不自动选择 ASU namespace。

依据：`mooncake_store.py:563-582`、`_tag_keys`。

### 2.2 普通 Host 存储后缀

| 对象 | 后缀（不含前面的 page hash） |
|---|---|
| MLA，PP=1、DCP=1 | `__k`；`mla_suffix` 为空，因此有两个下划线 |
| MLA，PP>1 | `_<pp_rank>_k` |
| MLA，DCP>1 | `_dcp<dcp_rank>_cp<attn_cp_rank>[_<pp_rank>]_k` |
| MHA K/V，PP=1 | `_<local_rank>_k` / `_<local_rank>_v` |
| MHA K/V，PP>1 | `_<local_rank>_<pp_rank>_k` / `..._v` |
| 显式 indexer 池 | `_<pool_suffix>_indexer` |
| MLA 型 SWA 池 | `_<pool_suffix>_swa` |
| MHA 型 SWA 池 | `_<pool_suffix>_swa_k` / `..._swa_v` |
| DSV4.1 低压缩比池 | `_<pool_suffix>_deepseek_v4_c1` / `..._c2`，及对应 `_indexer` / `_indexer_scale` |

最后几行表示 pool 组件命名规则；具体 `pool_suffix` 取决于所用路径。SWA 窗口池的其它名字也有对应分支，不能只识别字面量 `swa`。

依据：`mooncake_store.py:748-762`、`_get_hybrid_page_component_keys`。

### 2.3 Direct linker 后缀

Direct linker 会设置自己的 suffix，不能直接套用上一表的纯数字后缀：

```text
基础：       [tp<rank>_]cp<rank>_pp<stage>
按池共享：   <tp<rank> 或 tpshared_v1>_[dcp<size>r<rank>_]cp<rank>_pp<stage>
最终对象：   <prefix><page_hash>_<该池的 suffix>_<组件名>
```

主 KV 的组件名使用 `k`；其它池使用自身名字。每个 pool 是否 TP 共享、是否 DCP 分片会影响 suffix 和实际写入者；共享池可能仅由指定 rank 发起写入。**跳过重复写入不是产生一个更小对象。**

依据：`mooncake_direct_linker.py` 的 `_storage_suffix`、`_shared_pool_suffix`、`_storage_sharing`；`mooncake_store.py:1048-1062`。

## 3. 对象大小如何确定

始终以提交 Mooncake 的每个 key 对应的 buffer 元数据为准：

```text
S(key) = Σ sizes[key][j]                  // 多 buffer
S(key) = buffer_size[key]                 // 单 buffer
```

Direct linker 的普通 DevicePoolEntry 按以下方式计算一个 page 中各 buffer 的大小：

```text
buffer_bytes = buffer.nbytes / buffer.shape[0] × row_span
row_span = 1             // buffer 的一行已经是一个 page
row_span = page_size     // buffer 的一行是一个 token
S_pool = Σ buffer_bytes
```

`_component_offsets` 按上述大小累加，range load 使用同一排列。HBM 地址可以分散，不要求将 payload 先复制成连续 buffer。

固定 pool、固定本地层集合、固定物理格式的完整 page，大小固定。不同 pool 即使使用相同 page hash，也可以有不同的 `S_pool`。page hash 表示内容身份，不编码对象长度。

依据：`hybrid_cache/linker_pool_assembler.py:23-82`、`get_page_buffer_meta`、`get_prepared_layer_range_meta`；`mooncake_store.py:1820-1852`。

注意三个不能直接等同的量：

- 模型权重 dtype 与缓存实际存储 dtype；权重 FP8 不代表所有 cache 都是 FP8。
- 一次 range load 的长度与完整对象大小；分层读取并不改变已存对象长度。
- 逻辑 token 数与物理 page 行数；DSV4.1 压缩池使用 `page_size / compress_ratio` 等换算。

## 4. GLM-5.2

### 4.1 缓存组成与聚合

主模型 78 层都有 MLA 缓存，`full` 层拥有独立 indexer，`shared` 层复用前面层的 Top-K。官方 GLM-5.2 配置对应 21 个独立 indexer 层：`0、1、2、6、10……74`。MTP/draft 不计入这 78/21 的基准数量。

| 缓存池 | 内容 | 本地层集合 |
|---|---|---|
| KV | latent KV、RoPE，或它们的 packed/量化表示 | 当前 PP stage 持有的主模型层 |
| INDEXER | index K 和相应 scale | 当前 stage 中实际持有 index buffer 的 full 层 |
| 可选 draft 池/打包 draft | MTP/draft 的 KV、index | 由该路径的 draft packing 决定 |

显式多池路径中，KV 和 INDEXER 分别产生对象。因此 **PP=1 也不意味着所有对象等长**。

未量化 MLA、BF16、每 page 为 B 个 token 的示意公式：

```text
S_KV = L_local × B × (512 + 64) × 2
```

普通 FP8 indexer 的源码大小公式为 `index_head_dim + index_head_dim / 128 × 4`；head=128 时，每 token 是 128 字节 K 加 4 字节 scale。FP4 分支有另一套公式：`head / 2 + head / 32`。

```text
S_INDEXER = I_local × B × 132             // 普通 FP8 indexer，未额外改变布局
```

上述公式只用于对应物理格式；量化 MLA、DCP、page padding、draft packing 应使用实际元数据。

兼容分支须单独看：`pool_host/mla.py::get_page_buffer_meta` 的 `page_first_kv_split` 分支还可返回主 KV、index K、scale 的多个 buffer；若这些 buffer 被 `_get_mla_buffer_meta` 打包到同一个 key，大小取它们的总和。**不能脱离 pool 注册和最终 buffer 列表，断言所有 SGLang GLM 路径都拆成两个 key。**

依据：`configs/model_config.py::dsa_layer_skips_topk`；`memory_pool.py:5434-5450、5569-5618`；`index_key_cache.py::_layer_num_pages`；`pool_host/mla.py:1109-1200`。

### 4.2 相同模型及部署配置下，哪些 key 大小不同

| 情况 | 对象大小是否不同 | 原因 |
|---|---|---|
| **PP>1，不同 stage** | **可能不同** | stage 层数不均衡时，主 KV 大小可能不同；即使层数均衡，也可能因 full/indexer 层数量不同，使 indexer 对象大小不同 |
| **不同 pool，例如主 KV 与 indexer** | **不同** | 成员层数量及每 token 的存储字节数不同 |
| **请求尾部不足一个 page** | **不产生对象** | 仅持久化完整 page，尾部不完整 page 不写入外存 |

例如均匀 PP 切分后，各 stage 主 KV 层数即使相同，`full/shared` 分布仍可能使 indexer 数量不同。因此，“PP 层数均匀”还不足以证明所有 indexer key 等长。

## 5. DeepSeek-V4.1-Flash

### 5.1 实际缓存池

主模型 40 层；SWA 窗口为 128 token。主 KV 来源层为 `2、8、14、20`，index 计算来源层为 `2、8、14、20、24、28、32、36`。后四层只重新评分：`DeepseekV41Indexer.owns_k` 仍由是否属于 KV source 决定，不会再生成四份独立 index K。

| 类型 | 主模型内容 | 存储导出 |
|---|---|---|
| C2 KV | 来源层 2、8、14；每两个逻辑 token 对应一份压缩状态 | `deepseek_v4_c2` |
| C2 index K / scale | 上述来源层的 index 数据 | `deepseek_v4_c2_indexer`；scale 独立存在时另有 `_indexer_scale` |
| C1 KV | 来源层 20 | `deepseek_v4_c1` |
| C1 index K / scale | 第 20 层拥有的 index 数据 | 对应 `c1_indexer` / `c1_indexer_scale` |
| SWA | 主模型各层的窗口缓存 | 有可导出 paged SWA 时产生 SWA 对象 |
| 请求私有压缩器状态、request-window SWA | 运行状态 | 不作为普通 page 导出，恢复后重建 |
| 可选 draft SWA 等 | draft/MTP 自身缓存 | 取决于所选策略是否打包或单独导出 |

池注册只导出真实存在的 region；例如 scale 若与 index K 融合，不能再假设还有一个独立 scale key。代码中还保留 C4/C128 等池名用于其它 DeepSeek-V4 家族模型，**不表示 V4.1-Flash 一定拥有这些对象**。

压缩池的大小示意：

```text
S_C2_KV = 3 × (B / 2) × bytes_per_C2_row
S_C1_KV = 1 × B × bytes_per_C1_row
```

PP>1 时将 3/1 换为当前 stage 实际持有的 source 数量；某 stage 没有对应 source，就不应假设它仍有同样大小的非空对象。实际字节数由 KVLayout、量化、scale 是否融合和物理 page 格式决定。

依据：`deepseek_v4_memory_pool.py::collect_sources_by_ratio`、`_DSV4_REGION_NAMES`、`get_device_pool_infos`、`_compressed_pool_infos`、`_init_compressed_pools`；`layers/attention/dsv4/dsv41_sparse.py::DeepseekV41Indexer`。

### 5.2 SWA 是否卸载

| 配置/状态 | 对象行为 |
|---|---|
| 正常 paged SWA | 可以导出 SWA pool 对象 |
| `enable_encoder_swa_bounded_replay=true` | 支持该组合时，target SWA 使用 request window；普通 SWA page 描述缺失，不按普通 SWA 对象卸载 |
| 只开启 decoder replay | **不能推导为全部 SWA 不卸载**；encoder replay 是独立开关 |
| pool 不存在/没有当前 stage 的源层 | 没有该类对象，不是一个较小或零字节对象 |

encoder replay 默认关闭；decoder replay 默认值由兼容条件解析。硬件和并行组合有校验，不能声称所有 NPU/GPU 配置都可开启。

依据：`arg_groups/fields/exec_.py:192-209`、`arg_groups/deepseek_v4_hook.py`；`deepseek_v4_memory_pool.py:1504-1540`。

### 5.3 相同模型及部署配置下，哪些 key 大小不同

| 比较情况 | 大小是否不同 | 原因/边界 |
|---|---|---|
| 同 pool、同本地层集合，不同完整 page hash | **相同** | 固定 page 描述重复使用 |
| C1 KV 与 C2 KV | **通常不同** | 压缩比和 source 数量不同；不能仅按共同 head_dim 判断 |
| KV 与 index K | **通常不同** | 存储宽度、量化和 scale 格式不同 |
| index K 与独立 index scale | **通常不同** | payload 与 scale 的物理字节数不同；融合时不存在独立 scale key |
| SWA 与压缩 KV | **通常不同** | 窗口 pool 覆盖的层数、page 行数和格式不同 |
| 不同 PP stage | **可能不同或某类 key 缺失** | source 分布和本地 SWA 层数不同 |
| 同池的不同窗口位置 | **完整 page 大小相同** | 窗口决定保留/转移哪些位置，不自动改变 page 长度 |
| encoder replay 下的 SWA 与普通 SWA | **前者可能没有 SWA key** | 这是导出集合变化，不能算作两种对象大小 |
| 四个额外 reindex 层与 KV source 层 | **不是八份独立 index 对象** | 后四层使用已有 index K；不能按 8 个来源层分配 8 份历史数据 |
| 可选 draft 与 target | **可能不同或已打包** | 按实际 pool 注册判断 |

不同类型“通常不同”不表示字节数在数学上永远不能碰巧相同；ASU 是否可共用定长 namespace，仍以实际对象大小判定。

## 6. 与 vLLM-Ascend 调研结论的对照

| 项目 | vLLM-Ascend + Mooncake | SGLang + Mooncake |
|---|---|---|
| 聚合边界 | 实际导出的 cache group | 实际注册的 pool/组件及其 packing |
| 主 KV/index | 可能属于同一个 UniformType group | 显式多池路径通常分对象；兼容打包分支需看 buffer 列表 |
| layerwise | 最新 block-key 路径按 range 写入完整对象 | direct linker 可按 range 分层读回完整 pool 对象 |
| 组件名字 | 可能只有 group/layout，没有 index 字面量 | 多池路径通常有 indexer、swa、c1/c2 等后缀 |
| partial | 原调研有对应 chunk 分支 | 本次核查的常规 page 接口要求 page 对齐，不直接类推 |
| 存储侧 group_ids | 另看对应实现 | 多组件可能设置同一 page 的 group_id；**关联对象不等于拼成一个对象，更不等于 ASU namespace** |

## 7. ASU 定长 namespace 的判断方法

先按实际提交项记录：

```text
key、pool 名、PP stage、有效本地层集合、物理布局、sum(buffer_sizes)
```

再按对象大小和兼容布局选择 namespace：

- 同 pool、同导出范围的完整 page 可以复用同一固定大小规则。
- GLM-5.2 显式主 KV/indexer 对象不能仅按模型名混放；PP 层数相同也要核对 indexer 层数。
- DSV4.1 的 C1/C2、KV/index/scale、SWA 需要分别计算实际大小，缺失对象不参与分类。
- 不同池大小若相同，并非必须拆 namespace；不同池大小若不同，必须拆分或另行设计固定大小聚合。
- 当前后缀区分身份，**不会自动把对象路由到不同 KVClient/ASU namespace**。

## 8. 固定提交的代码证据

以下链接均固定到本次拉取的 SHA。源码根目录为 `python/sglang/srt/`。

| 内容 | 文件/函数 |
|---|---|
| 前缀、常规 suffix | `mem_cache/storage/mooncake_store/mooncake_store.py:563-582、748-762` |
| 多池 key | 同上 `_get_hybrid_page_component_keys`（1048 起） |
| 单/多 buffer Put | 同上 `_put_batch_zero_copy_impl`（1820 起） |
| Direct linker 共享 suffix | `mem_cache/storage/mooncake_store/mooncake_direct_linker.py:45-116` |
| Layerwise range load | 同上 `load_layer_wise`、`_get_layer_ranges` |
| DevicePoolEntry 大小、offset | `mem_cache/hybrid_cache/linker_pool_assembler.py:23-168` |
| GLM index 每 token 字节数/层筛选 | `mem_cache/memory_pool.py:5434-5450、5569-5618` |
| shared 层无 index page | `mem_cache/index_key_cache.py::_layer_num_pages` |
| Host 兼容多组件打包 | `mem_cache/pool_host/mla.py:1109-1200` |
| DSV4.1 池/实际导出集合 | `mem_cache/deepseek_v4_memory_pool.py:105-127、986-1008、1504-1589` |
| DSV4.1 独立 index K 所有权 | `layers/attention/dsv4/dsv41_sparse.py::DeepseekV41Indexer` |
| Replay 配置 | `arg_groups/fields/exec_.py:192-209`、`arg_groups/deepseek_v4_hook.py` |

[官方基线提交](https://github.com/sgl-project/sglang/commit/ab0a701fbc0907497c66abae78cb63f9880f4ac2) · [Mooncake key/Put 实现](https://github.com/sgl-project/sglang/blob/ab0a701fbc0907497c66abae78cb63f9880f4ac2/python/sglang/srt/mem_cache/storage/mooncake_store/mooncake_store.py) · [Direct linker](https://github.com/sgl-project/sglang/blob/ab0a701fbc0907497c66abae78cb63f9880f4ac2/python/sglang/srt/mem_cache/storage/mooncake_store/mooncake_direct_linker.py) · [DevicePoolEntry](https://github.com/sgl-project/sglang/blob/ab0a701fbc0907497c66abae78cb63f9880f4ac2/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py) · [DSV4 池](https://github.com/sgl-project/sglang/blob/ab0a701fbc0907497c66abae78cb63f9880f4ac2/python/sglang/srt/mem_cache/deepseek_v4_memory_pool.py)

## 9. 限制

本文给出固定版本的分支与大小计算规则，不承诺所有列出的硬件/量化/并行组合均能运行。缓存物理格式可能含 padding、融合 scale 或预打包 page；最终大小必须由该部署实际产生的 `buffer_sizes` 确认。运行时仍需区分“源码支持的分支”与“当前选择的分支”。
