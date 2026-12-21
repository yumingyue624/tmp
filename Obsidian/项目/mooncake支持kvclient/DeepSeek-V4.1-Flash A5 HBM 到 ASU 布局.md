# DeepSeek-V4.1-Flash 的 A5 HBM → ASU 布局

**一个 128 token 的 Group 0 块会导出 13 个 Slice。** 传输 132,864 B，按 512 B 对齐起点后占 133,632 B。差额 768 B 全部来自 L2、L8、L14 的 Indexer Scale。SWA 独立计量。

> [!important] 先分清官方部署和本地映射
> 核对日期为 2026-12-18。采用 [vLLM-Ascend 最新正式发布 v0.30.0.post2](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.30.0.post2) 的 950DT（A5）路径，模型为 DeepSeek 官方 MXFP，Runner V2、DP8、TP1、PCP1、PP1、Bulk、block size 128。下图选一个 rank、一个完整块，示例租户为 `tenant-a`。DP8 不会把单个对象乘八。
>
> [官方教程 §5.3.1](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md#L1614-L1631) 明确只验证了 **Memcache 池**，MooncakeHybridConnector 负责 Prefill → Decode。图上半部来自官方 HBM 与 AscendStore 代码，下半部假设这些完整块经 Mooncake 交给本地 KVClient #29，开启映射、对齐 512 B。没有真实 A5 + Mooncake Pool + ASU 端到端实测。

![DeepSeek-V4.1-Flash A5 的物理页、Group 0 与 SWA](assets/dsv41_a5_hbm_to_asu.svg)

## 1. 原笔记哪些地方能沿用

对照 [[DeepSeek-V4.1-Flash 与 GLM-5.3-Flash HBM到ASU布局]] §1.1 和 SVG 页脚。这里只核对 vLLM-Ascend 路径。

| 原笔记内容 | 核对结果 |
|---|---|
| 主图 370,688 B、每层 SWA 131,072 B | 非 A5 路径的算术正确。当前版本 [§5.4](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md#L2346-L2357) 明指 A2，不能据此声称 A3 或 A5 验证过同一 Mooncake 配方。 |
| SVG 页脚 A5 的 133,632 B 和 69,632 B/层 | 两个值都正确。页脚未展开 L20 Folded 的页内位置、C2 累积偏移及共享 SWA 的对象边界。 |
| Group 2–11 各自是 ASU namespace | 这些编号能标识引擎来源组。采用 #29 的共享映射时，它们指向同一个物理 namespace，只有其余 key 身份相同才落入同一个对象。 |
| “仅在 --no-swa-bounded-replay 时写入” | 本版 950DT 示例没有给出这条命令行条件。不能从 Prefill 角色直接推断 SWA 是否写入。应看实际 cacheable groups、导出 key 和本地建表开关。 |

## 2. 为什么 40 层只有四个 Long KV 槽

[官方 config.json 的 text_config](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/314113f8a7dadb388215396ba5fbee2c610a04d6/config.json) 给出 40 层、窗口 128、head_dim 512、index_head_dim 128。另核对 [1017 配置](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017/blob/main/config.json)，本次读取的 JSON 内容一致。层号从 0 开始。

- L0、L1 只有 SWA。L2–19 的压缩比为 2，L20–39 为 1。只有 `kv_source_layer_ids=[2,8,14,20]` 持有 Long KV。一个 C2 块存 64 行，一个 C1 块存 128 行。
- `index_source_layer_ids` 还包括 L24、L28、L32、L36。它们可重新计算索引选择，但构造 Indexer 时，决定是否持有 K 页的 `owns_k` 来自 `role.is_kv_source`。因此不会多出四套 K 和 Scale。
- L20 是唯一的 candidate source。A5 另存一份 Folded 视图供候选选择使用。每 8 行重排为 512 B K 加 32 B Scale，16 行折叠记录共 8,704 B。原来的 K 与 Scale 仍保留。

依据见 [层角色](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/model.py#L520-L550)、[缓存所有权](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/model.py#L714-L740)、[Indexer 分配](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/indexer.py#L74-L100) 和 [折叠内核说明](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/ops/triton/docs/dsv41_cache.md)。

## 3. 读 HBM 图时要区分页步长和有效长度

[A5 硬件能力](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/device/hardware_profile.py#L333-L356) 选中 `DSV41_PACKED_CACHE`。[缓存规格](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/cache_config.py#L36-L123) 决定各行大小。权重量化方式不能直接用作 KV 字节宽度。

| 组件 | A5 每行字节 | C2 每块 | C1 每块 |
|---|---:|---:|---:|
| Long KV | 512/2 + 32×2 = 320，FP4 数据和 BF16 Scale 合在一片 | 20,480 | 40,960 |
| Indexer K | 128/2 = 64，FP4 | 4,096 | 8,192 |
| Indexer Scale | 128/32 = 4，E8M0 | 256 | 512 |
| Folded | 每 8 行 544 | 无 | 8,704 |
| **源层有效数据** | | **24,832** | **58,368** |

同一物理槽可以承载不同组分配到的页。[get_layer_tuples](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/cache_config.py#L147-L178) 对各用途取最大值。前三槽还要容纳 [C2 压缩器环](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/compressor.py#L34-L48)，每环 32 × (2 × 512) × 4 = 131,072 B。第四槽无状态环，SWA 页比 L20 的有效数据大。

| 槽 | Group 0 | Group 1 | 可复用该槽的主干 SWA 层 | HBM 页步长 |
|---|---|---|---|---:|
| 0 | L2 | L2 状态 | 0、4、…、36 | 131,072 |
| 1 | L8 | L8 状态 | 1、5、…、37 | 131,072 |
| 2 | L14 | L14 状态 | 2、6、…、38 | 131,072 |
| 3 | L20 | 无 | 3、7、…、39 | 69,632 |

四槽每个全局 block ID 合计 462,848 B 分配容量。读取某片的地址为 **槽基址 + block ID × 该槽步长 + 页内起点**。例如 L2 的 K 从页内 20,480 开始，导出后却在对象起点 0。HBM 页尾未用空间不随 Slice 发送。Group 1 继承 [CircularBufferSpec.prefix_cacheable=False](https://github.com/vllm-project/vllm/blob/v0.30.0/vllm/v1/kv_cache_interface.py#L865-L900)，由 [缓存组筛选](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/metadata.py#L309-L314) 排除。

## 4. Group 0 的 13 个 Slice 如何重排

[Runner V2](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/worker/v2/attn_utils.py#L1587-L1631) 构造 Long KV → K → Scale → 可选 Folded 的页内视图。[PoolWorker](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1106-L1138) 先按物理层号，再按层内名称排序，因此导出时 `.indexer.k_cache` 先于 `.indexer.k_cache_folded`，最后是 `.long_kv_cache`。这里每个视图第一维都是 num_blocks，[合片条件](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L971-L1050) 中的页数倍率为 1，K 和 Scale 分开导出。

以下均为字节。HBM 从各自槽的页首计，后两种起点从 Group 0 对象首部计。传输长度不含填充。

| 序号 | 层 | 组件 | HBM 页内起点 | 传输长度 | Mooncake 起点 | ASU 起点 | 片后填充 |
|---:|---|---|---:|---:|---:|---:|---:|
| 1 | L2 | K | 20,480 | 4,096 | 0 | 0 | 0 |
| 2 | L2 | Scale | 24,576 | 256 | 4,096 | 4,096 | 256 |
| 3 | L2 | Long KV | 0 | 20,480 | 4,352 | 4,608 | 0 |
| 4 | L8 | K | 20,480 | 4,096 | 24,832 | 25,088 | 0 |
| 5 | L8 | Scale | 24,576 | 256 | 28,928 | 29,184 | 256 |
| 6 | L8 | Long KV | 0 | 20,480 | 29,184 | 29,696 | 0 |
| 7 | L14 | K | 20,480 | 4,096 | 49,664 | 50,176 | 0 |
| 8 | L14 | Scale | 24,576 | 256 | 53,760 | 54,272 | 256 |
| 9 | L14 | Long KV | 0 | 20,480 | 54,016 | 54,784 | 0 |
| 10 | L20 | K | 40,960 | 8,192 | 74,496 | 75,264 | 0 |
| 11 | L20 | Scale | 49,152 | 512 | 82,688 | 83,456 | 0 |
| 12 | L20 | Folded | 49,664 | 8,704 | 83,200 | 83,968 | 0 |
| 13 | L20 | Long KV | 0 | 40,960 | 91,904 | 92,672 | 0 |

**检验点**　L20 的 K 从 74,496 映射到 75,264，累计补了 768 B。直接把 74,496 向上取整到 512 的倍数只得到 74,752，会少算 512 B。末片终点 92,672 + 40,960 = 133,632。

## 5. SWA 的十个来源组如何落入一个对象

每层每 token 为 512 B FP8 数据 + 16 × 2 B BF16 Scale，共 544 B。一个 SWA 层块为 128 × 544 = **69,632 B**，恰好 136 × 512。这里每 token 的 544 B 与 Folded 每八行的 544 B 含义不同。

[官方分组代码](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/models/deepseek_v41/cache_config.py#L181-L224) 横向取四个槽各一层。G2 对应 L0–3，G3 对应 L4–7，直到 G11 的 L36–39。每组 278,528 B。源组 g 的组内第 j 层映射到共享对象的起点为 `(g−2) × 278528 + j × 69632`，适用于 g=2…11、j=0…3。

| 本地 #29 映射条件 | SWA 物理容量 | 加上独立 Group 0 后的容量合计 |
|---|---:|---:|
| 本地 swa_bounded_replay=true，省略 SWA 计划 | 无 | 133,632 |
| 40 层主干按普通来源组传输 | 2,785,280 | 2,918,912 |
| 再包含普通 G12 的 3 层 DSpark | 2,994,176 | 3,127,808 |

容量合计假设相同块身份的组均参与，不能当成单个 key 的长度或每次请求的实际流量。官方示例的 5 是推测 token 数，模型的 3 是 draft 层数。[独立 DSpark companion 对象路径](https://github.com/vllm-project/vllm-ascend/blob/ac653d274ba5da1a05d2b3989177e7ae3cf96865/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1173-L1188) 会剔除纯草稿组，不能只凭启用 DSpark 就把 G12 加进主对象。

本地复核基准为个人仓 [#29 的 model_layout.cc](https://github.com/yumingyue624/unified-cache-management/blob/5dea86e9/kv_semantics/src/common/layout/model_layout.cc) 的 `ExpandVllmDsv4`、`AppendVllmDsv4SwaLayout` 和 `ComputeNamespaceSize`。来源先由 `NamespaceMapping::RemapGnsidAndOffset` 校验边界、加逻辑基址，再由 `AlignEntry` 查表。Query 返回来源容量，Delete 指向共享物理对象。13 片长度与 [本地版本测试预期](https://github.com/yumingyue624/unified-cache-management/blob/5dea86e9/kv_semantics/tests/common/kv_offset_map_test.cc#L722-L748) 一致。本文为源码推导和数值复核，部署时仍需核对实际导出的 key、长度与组号。
