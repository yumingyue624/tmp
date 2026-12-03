
offset 330支持非512对齐、length 支持非512对齐

## 对齐 `offset` 依赖同一 Key 内「低偏移先到」

若高 offset 请求先于低 offset 到达，无法算出正确偏移。

计算同一个key内的高偏移依赖于低偏移的请求。
![为什么累加计算对齐 Offset 必须保证低 Offset 先到](assets/align_01_offset_order.svg)

**各推理引擎现状**：

| 推理引擎                     | 同一 Key 内请求顺序                                        | 是否满足保序前提      |
| :----------------------- | :-------------------------------------------------- | :------------ |
| **vLLM-Ascend v0.30.0**  | 按低 offset → 高 offset 调用，单接收线程 FIFO 取任务并同步调 Mooncake | **满足**        |
| **SGLang Direct Linker** | 多线程并发执行 LOAD                                        | **不满足**（可能乱序） |

sglang分析：

`sglang v0.5.23` 对 GLM-5.2 的普通 DSA pool，开启 `--enable-unified-cache-external-linker` 后：

1. `_should_elide_dsa_index_k()` 返回 `False`，建池时就不会根据模型的共享层配置传入 `skip_topk_layers`。[分配条件](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/kv_cache_configurator.py#L131) · [建池调用](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/kv_cache_configurator.py#L2368)
2. `DSATokenToKVPool` 把 `skip_topk_layers` 默认设为全 `False`，因此每层都分配 Indexer 页。Direct Linker 组装 `PoolName.INDEXER` 时，使用整个 `index_k_with_scale_buffer` 列表。[默认分配](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/memory_pool.py#L5348) · [Direct Linker 组装](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py#L447)

**21 层独立计算 top‑k，57 层复用 top‑k，但当前这条 Mooncake 写入路径仍提交 78 层的 Indexer buffer**。
**SGLang `v0.5.23` 的 GLM-5.2 普通 DSA + Mooncake Direct Linker 路径，在前面 `PP=1`、64 tokens/page、FP8 FlashMLA、无 draft 的配置下，同一个 key 内的 slice 都等长。**

|对象类型|每个 key 的 slice 数|每个 slice 的原始长度|
|---|---|---|
|主 KV (`_k_pp0`)|78|41,984 B|
|Indexer (`_indexer_pp0`)|78|8,448 B|

所以在这组配置下，**ASU offset 可以直接按 `slice 序号 × 对齐后长度` 算**。主 KV 的步长是 `41,984 B`，Indexer 的步长是 `8,704 B`。即使后面的 slice 先到，也能用它的原始 offset 除以原始 slice 长度，得到序号。

按 **SGLang `v0.5.23` + Mooncake Direct Linker + 不启用 draft** 的写入路径核对，**GLM-5.3 和 DeepSeek-V4.1-Flash 都是同一个 key 内的 slice 等长。不同 key 类型的 slice 长度可以不同。**

|模型|为什么同一个 key 内等长|
|---|---|
|**GLM-5.3**|和 GLM-5.2 一样走普通 DSA pool。主 KV 和 Indexer 各用独立的 key。同一个主 KV 对象里，每层的页宽一致。同一个 Indexer 对象里，每层都是相同大小的 K+scale 页。Direct Linker 开启时，共享 top‑k 的层也保留 Indexer buffer。 [模型配置](https://huggingface.co/zai-org/GLM-5.3/blob/main/config.json) · [DSA 对象组装](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py#L411)|
|**DeepSeek-V4.1-Flash**|C1 和 C2 分别建池，页宽按各自压缩比确定。写入时，`C1 KV`、`C2 KV` 和各自的 `Indexer` 都有独立的 key。如果 Indexer K 和 scale 是拆分存储，scale 也有自己的 key。启用分页 SWA 时，它同样独立存储。每个 key 只打包同一个 pool 的页，因此 slice 等长。 [按压缩比分配](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/deepseek_v4_memory_pool.py#L1550) · [C1/C2 对象组装](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/hybrid_cache/hybrid_pool_assembler.py#L805)|

对 KVClient 来说，这两条路径都可以**按最终 namespace 配一个原始 slice 长度**，然后用 `原始 offset / 原始 slice 长度 × 对齐后 slice 长度` 算 ASU offset。这个结论来自 release 源码，尚未用实际写请求抓取 `sizes` 数组验证。

所以现在对于vllm-ascend单线程能保证低offset先到，即使key内的slice不等长也是能计算出offset的。对于sglang虽然是多线程无法保证低offset先到，但是它保证key内的slice等长，可以计算出目标的offset。

|路径|ASU offset 怎么算|
|---|---|
|**vLLM-Ascend layerwise 完整写入**|同一个 worker 串行提交，同一个 key 的 slice 从低 offset 开始按序到达。只要原始范围连续，并且保留约定的 slice 边界，就能把前面每个 slice **对齐后的长度累加**。slice 可以不等长。|
|**SGLang Direct Linker**|在已核对的 GLM-5.2、GLM-5.3 和 DeepSeek-V4.1-Flash **无 draft** 配置下，同一个 key 内的 slice 等长。用 `原始 offset ÷ 原始 slice 长度 × 对齐后 slice 长度` 就能定位，后面的 slice 先到也可以算。|





问题4：vllm-ascend如何对不同次的kvclient调用计数累加key。


调用线程：SubmitAsync()
          解析 key → 创建 ClientTask → 放进 taskQueue_ → 返回 taskId
                                        │
KVClient worker：                        └─ 取出任务 → prerequisite → Process()
                                                                       └─ DHT 路由、拆任务


* 计算offset时，必须从低offset到高offset的顺序拿到，否则高offset无法计算对齐后offset
* 计算offset位置需要单线程，避免需要加锁。

**`WorkerLoop()` 由每个 KVClient 实例的一个线程执行。** 它拿到的 `ctx->entries` 已经解析了 key 和 namespace，整批也还没被 DHT 拆开。这时可以统一换算 offset，算到对象末尾就删掉该 key 的游标，整张表只由这个线程访问。

```
auto status = AlignOffsets(*task);
if (status.ok()) {
    status = BuildTransportTasks(task);
}
```

# GLM 5.2 HBM布局->ASU布局

![GLM-5.2 HBM -> ASU 布局（vLLM-Ascend）](assets/glm52_vllm_hbm_to_asu.svg)

```
vLLM-Ascend · 128 token · 主 KV packed C8 · Indexer INT8
HBM 中这一层的布局

主 KV buffer     [主 KV 0 · 83,968 B][主 KV 1 · 83,968 B] ...
Indexer backing  [K 0 · 16,384 B][K 1 · 16,384 B] ... [Scale 0 · 256 B][Scale 1 · 256 B] ...

取 block 0 → ASU 同一个对象里这一层的布局

offset    0                     83,968            100,352                  100,864
          │ 主 KV · 83,968 B    │ K · 16,384 B    │ Scale 256 B + 补齐 256 B │ 下一层
```

![GLM-5.2 HBM -> ASU 布局（SGLang Direct Linker）](assets/glm52_sglang_hbm_to_asu.svg)

```
64 token/block · 主 KV FP8 E4M3（FlashMLA KV）· Indexer K FP8 E4M3 + Scale FP32
HBM 中这一层的布局

主 KV buffer     [主 KV 0 · 41,984 B][主 KV 1 · 41,984 B] ...
Indexer backing  [K 0 · 8,192 B | Scale 0 · 256 B][K 1 · 8,192 B | Scale 1 · 256 B] ...


取 block 0 → ASU 中分别写入两个对象

主 KV 对象 · tenant-a_k_pp0
offset    0                             41,984
          │ 主 KV · 41,984 B            │ 下一层


Indexer 对象 · tenant-a_indexer_pp0
offset    0                  8,192            8,448          8,704
          │ K · 8,192 B     │ Scale · 256 B │ 补齐 · 256 B │ 下一层
          └────── Mooncake 传入的一个 8,448 B slice ──────┘
```

 
 **GLM-5.2 + 主 KV C8 + Indexer INT8 + Mooncake 逐层写入**里，带独立 Indexer 的一层通常是 **3 个 slice**。需要区分两种会增加 slice 数的情况：

_get_cache_transfer_segments  代码分析

- 一个逻辑 block **只占一页**时，即使这一页尾部有 padding，这个组件也只发 **1 个 slice**，长度取有效数据。
- 一个逻辑 block **跨两页**时，如果第一页的有效数据结束后紧接第二页，两页合起来发 **1 个 slice**。如果中间有 padding，就发 **2 个 slice**。源码查的是 tensor 的 stride，也就是 NPU 虚拟地址里的间距。硬件可能影响后端选用的布局，实际拆分由布局决定。 [拆分条件](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L988)

一个block一层的主kv占多个slice的情况
**。vLLM-Ascend v0.30.0 的 A3/FIA MLA 路径，有一种布局会把每个 kernel 页组织成 `[NoPE][RoPE][padding]`。** 如果一个逻辑 block 跨两个 kernel 页，那么从 **NoPE 这个组件**看，两段 NoPE 数据中间隔着第一个页的 RoPE，也可能有 padding。[A3/FIA 的 tensor view 构造](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L5764)

```
NPU 虚拟地址 →
[NoPE 页 0][RoPE 页 0][可选 padding] [NoPE 页 1][RoPE 页 1][可选 padding]
 └─ NoPE slice 0 ─┘                 └─ NoPE slice 1 ─┘
```

**`_get_cache_transfer_segments()` 只决定「一个 cache tensor 拆成几段」。** 一个 block 一层的主 KV 最终有几个 slice，要看两层代码：

1. **`_infer_cache_group_metadata()`** 先取出这层主 KV 有几个 tensor。Packed C8 只有一个。NoPE 和 RoPE 分开存的布局有两个。然后对每个 tensor 调用 `_get_cache_transfer_segments()`。[按 tensor 取分段](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1106)
2. **`_get_cache_transfer_segments()`** 再决定每个 tensor 发几段。一个逻辑 block 只占一页，或跨多页但有效数据连续，就返回一段。跨多页且页间有空隙，就每页返回一段。[分段条件](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L988)

页间有没有空隙是引擎在启动时根据“模型结构”和“block 配置”算出来的

| 情况                                            | 一层传几个 slice                                                                                                                                                                                                                                                                                                                                                                                           |
| --------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Block Size = 128**，未设置发送分段上限                | **3 个**。主 KV、Indexer K、Indexer Scale 各一个。SFA 的 kernel block 是 128 token，一个逻辑 block 对应一个物理页。[SFA kernel block 大小](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/attention/sfa_v1.py#L394)                                                                                                                                                                                       |
| **Block Size = 256**，各组件的两个物理页在 HBM 地址上紧挨着    | **仍是 3 个**。每个组件的一段覆盖完整 256 token。Block Size 变大本身不会增加 slice 数。                                                                                                                                                                                                                                                                                                                                         |
| **Block Size = 256**，某个组件的两个物理页之间有空隙          | **该组件从 1 个拆成 2 个**。例如只有主 KV 有空隙，一层就是 **4 个**，顺序为 `主 KV 页 0 → 主 KV 页 1 → Indexer K → Indexer Scale`。[物理页切分条件](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L988)                                                                                                                                                   |
| 设置了 **`layerwise_max_transfer_bytes`**，某段超过上限 | 发送前还会再拆。例如上限设为 **64 KiB**，原来的 `83,968 B` 主 KV 会拆成 `65,536 B + 18,432 B`，这一层从 **3 个变成 4 个**。这个上限默认是 `0`。[配置默认值](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L293) · [发送分段](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/kv_transfer.py#L780) |

| 情况                                                                                                  | 这一层传几个 slice                                                                                                                                                                                                                                                                                                                                                                                                               |
| --------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ** Block Size = 128**，`layerwise_max_transfer_bytes=0`                                              | **3 个**。SFA 的 kernel block 是 128 token。主 KV、Indexer K、Indexer Scale 各传一个 slice。 [SFA kernel block 大小](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/attention/sfa_v1.py#L394) · [Indexer tensor 构造](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L5659)                                                                                           |
| ** Block Size = 256**，三个组件各自的有效数据在 NPU 虚拟地址上连续                                                      | **仍是 3 个**。即使一个组件在 tensor 中跨两个 kernel block，只要它们的有效数据首尾相接，该组件仍传一个覆盖 256 token 的 slice。 [连续区间的判断](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L988)                                                                                                                                                                                    |
| ** Block Size = 256**，主 KV tensor 的一个逻辑 block 跨两个 kernel block，两段有效数据在 NPU 虚拟地址上有空隙，K 和 Scale 各只有一段 | **4 个**，顺序为 `主 KV 第 0 段 → 主 KV 第 1 段 → Indexer K → Indexer Scale`。Block Size 配为 256 本身不能推导出有空隙。 [按 kernel block 分段的代码](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L988)                                                                                                                                                              |
| **显式设置 `layerwise_max_transfer_bytes`**，某段超过上限                                                      | 发送前按字节数再切分。例如 Block Size 128 时，上限设为 **64 KiB**，`83,968 B` 的主 KV 分成 `65,536 B + 18,432 B`，这一层共 **4 个**。你们用默认值 `0`，这一步不会分段。 [配置默认值](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L293) · [发送分段代码](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/kv_transfer.py#L780) |

**Indexer K 和 Scale 可以共用一块 HBM allocation，但它们是两个 tensor view。** 前一段存所有 block 的 K，后一段存所有 block 的 Scale。比如要写 `block 1`，就分别取图中的三个 `block 1`，按 `主 KV → Indexer K → Indexer Scale` 传给 Mooncake。[Indexer 内存分配](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L5304) · [K 和 Scale 的 tensor view](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L5638)

**每段覆盖全部 128 个 token**，是因为 tensor 的形状是 `[num_blocks, block_size, num_kv_heads, head_size]`。取 `cache[block_id]` 只选中了第一维的一个 block，剩下的 `block_size` 维完整保留。发送代码也对应这个布局，用 `base_addr + block_id * block_stride` 找起始地址，用 `cache[0].numel() * element_size()` 算一个物理 block 的字节数。这就是例子里三段分别为 **83,968 B、16,384 B、256 B** 的依据。[Tensor shape](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/attention/sfa_v1.py#L374) · [block 长度计算](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L972) · [发送地址计算](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/kv_transfer.py#L461)



计算器设计
**GLM-5.2 在 vLLM-Ascend v0.30.0 的 SFA 路径上，生效的逻辑 Block Size 不能是 64。** SFA 只支持 **128 token** 的 kernel block，而 vLLM 要求 kernel block 大小能整除逻辑 Block Size。128 不能整除 64，所以如果 `--block-size 64` 原样进入这一步，启动会报 `No common block size for 64.`。这一选择逻辑不会把 64 自动改成 128。[SFA 支持的大小](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/attention/sfa_v1.py#L394) · [vLLM 选块逻辑](https://github.com/vllm-project/vllm/blob/ced6857afa0ea7b2e3f0846a62e1394e90f15607/vllm/v1/worker/utils.py#L306)

所以计算器对这条路径应继续要求 **Block Size 是 128 的正整数倍**。填 64 就提示配置无效，不能把 128 对应的 slice 长度减半来算。


**vLLM-Ascend 则有两个独立参数**，`--kv-cache-dtype` 和 `--attention_config.indexer_kv_dtype`。
**SGLang `v0.5.23` 的 GLM-5.2 昇腾路径里，Indexer 的存储 dtype 不能独立配置。** 主 KV 和 Indexer K 都按同一个 pool 的 `store_dtype` 分配。

sglang glm5.2计算

| Namespace              | 每个 slice 的有效长度                               | 512 B 对齐后的步长 | Slice 数 | 对象大小                                           |
| ---------------------- | -------------------------------------------- | ------------ | ------- | ---------------------------------------------- |
| `tenant-a_k_pp0`       | `(512 + 64 × 2 + 4 × 4) × 64` = **41,984 B** | 41,984 B     | 78      | `78 × 41,984` = **3,274,752 B（3.12 MiB）**      |
| `tenant-a_indexer_pp0` | `(128 + 4) × 64` = **8,448 B**               | 8,704 B      | 78      | `77 × 8,704 + 8,448` = **678,656 B（0.65 MiB）** |

- **主 KV** 每个 token 有 `512 B` 的 FP8 NoPE、`128 B` 的 BF16 RoPE（RoPE 数据有 64 个值，用 BF16 存储，每个值占 2 B）、`16 B` 的 FP32 scale（512 个 FP8 NoPE 值按每 128 个一组，共 4 组。每组存一个 FP32 scale，占 4 B）。每层每页一片，`41,984 B` 刚好是 512 B 的倍数。
- **Indexer** 每个 token 有 `128 B` 的 FP8 K 和 `4 B` 的 FP32 scale。两部分在同一个 slice 里。前 77 片每片留 `256 B` 空隙，让下一片起点对齐，**最后一片只计原始的 `8,448 B`**。



vllm-ascend **DeepSeek-V4.1-Flash**不支持layer-wise
```
DeepSeek-V4.1-Flash does not support layerwise KV Cache Pool access because its
CED hybrid-attention model structure is incompatible with layer-by-layer KV
save and load. Keep `use_layerwise` set to `false` on both Prefill and Decode.
```


**GLM-5.2 的模型配置、两个引擎的 buffer 分配代码，以及 Mooncake 取 buffer 的代码**。模型配置给出 `kv_lora_rank=512`、`qk_rope_head_dim=64`、`index_head_dim=128`。这些值决定数据宽度，**K 和 Scale 怎么排，由各引擎的分配和写入代码决定**。[GLM-5.2 模型配置](https://huggingface.co/zai-org/GLM-5.2/blob/main/config.json)

### vLLM-Ascend v0.30.0 · 128 token · 主 KV packed C8 · Indexer INT8

| 图里的结论                                              | 源码依据                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **主 KV `83,968 B/block`**                          | `get_sfa_qsfa_packed_head_dim()` 算出每 token 是 `512 B` 的量化 NoPE、`64 × 2 B` 的 BF16 RoPE 和 `4 × 4 B` 的 FP32 scale。合计 `656 × 128 = 83,968 B`。 [主 KV 公式](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/attention/utils.py#L180)                                                                                                                                                                                                                                                       |
| **Indexer K `16,384 B/block`，Scale `256 B/block`** | Indexer spec 是 `num_kv_heads=1`、K 宽度 `128`、`scale_dim=1`。INT8 K 每元素 `1 B`，Scale 用 FP16，每元素 `2 B`。乘以 128 token 后分别是 `16,384 B` 和 `256 B`。 [Indexer spec](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L6448) · [Scale dtype](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L466)                                                                                                                     |
| **先排所有 K block，再排所有 Scale block**                  | `_allocate_sparse_c8_indexer_tensors()` 从一次分配中切出两个 view。K 从偏移 `0` 开始，Scale 从 `align_up(K 区总字节数, 2)` 开始。每个 K block 是 `16,384 B`，所以这组配置下两区之间无需 padding。runner 把 K 和 Scale 作为两个 tensor 交给 connector，写一个 block 时分别取两段。 [两段内存怎么切](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L4983) · [connector 按 tensor 取传输段](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1106) |

### SGLang v0.5.23 CUDA Direct Linker · 64 token · 主 KV FP8 + FlashMLA KV

|图里的结论|源码依据|
|---|---|
|**主 KV `41,984 B/block`**|`calculate_mla_kv_cache_dim()` 的 CUDA scaled-FP8 分支算出 `512 + (512 ÷ 128) × 4 + 64 × 2 = 656 B/token`，所以一页是 `656 × 64 = 41,984 B`。这组数字对应 FlashMLA KV，TRTLLM 走另一条布局分支。 [主 KV 公式与后端分支](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/kv_cache_configurator.py#L3412)|
|**每页先 K `8,192 B`，再 Scale `256 B`**|`IndexKeyCache` 分配的是 `[页数, 每页字节数]`，每页 `64 × (128 + 4) = 8,448 B`。写入代码把**页内** Scale 起点设为 `page_size × index_head_dim = 8,192 B`。因此地址顺序是 `[K 0][Scale 0][K 1][Scale 1]…`。 [每页分配公式](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/index_key_cache.py#L40) · [Scale 页内偏移](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/kernels/ops/kvcache/dsa_index_k_cache.py#L200)|
|**K 和 Scale 合成一个 `8,448 B` 的 Indexer slice**|Direct Linker 把 `index_k_with_scale_buffer` 作为 `PoolName.INDEXER` 的数据来源，并设为 `rows_are_pages=True`。取一个页 ID 时，拿到的就是包含 K 和 Scale 的整行。主 KV 走单独的 `PoolName.KV`。 [Direct Linker 取数](https://github.com/sgl-project/sglang/blob/v0.5.23/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py#L439)|

所以，**vLLM-Ascend 是 K 区和 Scale 区各取一段，SGLang CUDA 是从 Indexer buffer 里取一整页**。表里的长度都是引擎交给 Mooncake 的原始数据长度，ASU 的 512 B 对齐在后续计算。