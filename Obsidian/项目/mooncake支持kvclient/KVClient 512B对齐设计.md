
## 1. 背景与对齐约束

推理引擎通过 Mooncake Store 向 ASU 写入 KV Cache 时，部分组件（如 Indexer Scale `256 B`、SGLang Indexer 页 `8,448 B`）长度不是 512 B 的整数倍。当前版本下的对齐约束如下：

| 约束维度 | 当前支持情况 | 330 版本规划 | 对设计的影响 |
| :--- | :--- | :--- | :--- |
| **`length`** | **已支持非 512 B 对齐** | 持续支持 | 无需引入中转 Buffer，直接按原始有效长度读写 |
| **`offset`** | **要求 512 B 对齐** | 支持非 512 B 对齐 | 仅需保证每个 slice 的起始偏移 512 B 对齐；前 `N-1` 片若长度非 512 B 倍数需留出对齐空隙，**最后一个 slice 无需对齐 512 B** |

> **核心一致性约束**：离线 ASU namespace 大小计算工具与运行时 KVClient 的 PUT / GET 偏移换算，必须使用同一套 Slice 拆分与 512 B 起点对齐规则，逐层分批提交时亦保持一致。

## 2. 推理引擎 HBM → ASU 布局分析

以 GLM-5.2（`kv_lora_rank=512`、`qk_rope_head_dim=64`、`index_head_dim=128`，共 78 层，其中 21 层独立计算 top-k、57 层复用 top-k）为例，不同推理引擎的 HBM 排布与向 Mooncake 导出的 slice 结构差异显著，直接决定了离线对象大小计算与在线 offset 换算策略。

### 2.1 vLLM-Ascend（v0.30.0）

![GLM-5.2 HBM -> ASU 布局（vLLM-Ascend）](assets/glm52_vllm_hbm_to_asu.svg)

**布局与 Slice 拆分规则**

- **同对象合并写入**：主 KV、Indexer K、Indexer Scale 共用同一个 ASU 对象；Indexer K 与 Scale 在 HBM 中共用一块连续 allocation，但作为两个独立 tensor view 分别导出（先排所有 block 的 K，再排所有 block 的 Scale），写 `block 0` 时按 `主 KV → Indexer K → Indexer Scale` 顺序提交。
- **典型长度来源（128 token/block · 主 KV packed C8 · Indexer INT8）**：
  - 主 KV：每 token 为 `512 B` 量化 NoPE + `64 × 2 B` BF16 RoPE + `4 × 4 B` FP32 scale = `656 B`，整块 `656 × 128 = 83,968 B`（512 B 倍数）。
  - Indexer K：`128 × 1 B × 128 = 16,384 B`（512 B 倍数）。
  - Indexer Scale：`1 × 2 B (FP16) × 128 = 256 B`（非 512 B 倍数，其后需留 `256 B` 空隙使下一片起点对齐至 `100,864`）。
- **每层 Slice 数量变化条件**（由 `_infer_cache_group_metadata()` 决定 tensor 数、`_get_cache_transfer_segments()` 决定单 tensor 分段数）：

| 场景配置 | 带 Indexer 单层 Slice 数 | 说明 |
| :--- | :--- | :--- |
| `block_size = 128`，`layerwise_max_transfer_bytes = 0`（默认） | **3 个** | SFA kernel block 固定为 128 token，1 个逻辑 block 对应 1 个物理页，主 KV / K / Scale 各发 1 段 |
| `block_size = 256`，各组件两物理页在 NPU 虚拟地址上连续 | **3 个** | 有效数据首尾相接时合并为 1 段覆盖完整 256 token |
| `block_size = 256`，主 KV 两物理页间存在 stride 空隙（如 A3/FIA `[NoPE][RoPE][padding]` 布局） | **4 个** | 顺序为 `主 KV 段 0 → 主 KV 段 1 → Indexer K → Indexer Scale` |
| 显式设置 `layerwise_max_transfer_bytes`（如 64 KiB） | **按上限再拆** | 如 `83,968 B` 主 KV 拆为 `65,536 B + 18,432 B`（默认 `0` 不拆分） |

- **关键配置约束**：
  - **Block Size 校验**：SFA 仅支持 128 token 的 kernel block，逻辑 `block_size` 必须为 **128 的正整数倍**（传入 64 启动报错 `No common block size for 64.`，计算工具须直接提示无效）。
  - **独立 Dtype 配置**：通过 `--kv-cache-dtype` 与 `--attention_config.indexer_kv_dtype` 分别控制主 KV 与 Indexer 的存储精度。
  - **不支持模型路径**：DeepSeek-V4.1-Flash 因 CED 混合注意力结构限制，在 vLLM-Ascend 中不支持 layerwise（`use_layerwise` 须保持 `false`）。

**ASU 计算工具计算（GLM-5.2 · `PP=1` · `block_size=128` · 78 层，其中 21 层独立 Indexer、57 层跳过 Indexer，Namespace：`tenant-a`）**

| 数据 | 每个 slice 的有效长度 | 512 B 对齐后 | Slice 数 | 合计 |
| :--- | ---: | ---: | ---: | ---: |
| 主 KV | `(512 + 64 × 2 + 4 × 4) × 128 = 83,968 B` | 83,968 B | 78 | 6,549,504 B |
| Indexer K | `128 × 128 = 16,384 B` | 16,384 B | 21 | 344,064 B |
| Indexer scale | `2 × 128 = 256 B` | 512 B | 21 | 10,752 B |
| **总计** | | | **120** | **6,904,320 B** |

> **说明**：最后一个 slice 无需对齐 512 B。上表总计 **6,904,320 B（6.58 MiB）** 对应每片 `Indexer scale` 后均有后续 slice（如最后一层以已对齐的主 KV 结尾）；若最后一片恰好为 `Indexer scale`（`256 B`），尾部不补 `256 B` 空隙，对象大小为 **6,904,064 B**。离线计算工具按 PP stage 与实际 KV group 展开有序 slice，仅在前 `N-1` 片后补齐 512 B 起点空隙；若同一最终 namespace 对应不同对象布局，工具直接报告冲突。

### 2.2 SGLang Direct Linker（v0.5.23）

![GLM-5.2 HBM -> ASU 布局（SGLang Direct Linker）](assets/glm52_sglang_hbm_to_asu.svg)

**布局与同 Key 等长特征**

- **按 Pool 拆分独立 Namespace**：主 KV 与 Indexer 分别写入独立 namespace（`tenant-a_k_pp0`、`tenant-a_indexer_pp0`）。Indexer 在 HBM 中按 `[K 0 | Scale 0][K 1 | Scale 1]...` 页内交错排布，Direct Linker 按整页取数（`rows_are_pages=True`），每层作为 **1 个 `8,448 B` slice** 传给 Mooncake。
- **共享 Top-K 层仍提交 78 层 Indexer**：开启 `--enable-unified-cache-external-linker` 后，`_should_elide_dsa_index_k()` 返回 `False`，`DSATokenToKVPool` 默认 `skip_topk_layers` 全 `False`，因此 78 层全部提交 Indexer buffer。
- **同 Key 内 Slice 等长核对**（`sglang v0.5.23` + Mooncake Direct Linker + 无 draft）：

| 模型 | 同 Key 内是否等长 | 原因与源码依据 |
| :--- | :--- | :--- |
| **GLM-5.2** | **等长** | 普通 DSA pool，主 KV（`41,984 B`）与 Indexer（`8,448 B`）分属独立 key，各含 78 个等长 slice |
| **GLM-5.3** | **等长** | 同 GLM-5.2 走普通 DSA pool，Direct Linker 开启时共享 top-k 层亦保留等宽 Indexer 页 |
| **DeepSeek-V4.1-Flash** | **等长** | `C1 KV`、`C2 KV`、各自 `Indexer`（及拆分时的 `scale`、分页 SWA）均独立成 key，每个 key 仅打包同一 pool 的等宽页 |

- **配置约束**：SGLang `v0.5.23` 昇腾路径中 Indexer 存储 dtype 不可独立配置，与主 KV 共用同一 pool 的 `store_dtype`。

**ASU 计算工具计算（GLM-5.2 · `PP=1` · `block_size=64` · FP8 FlashMLA · 无 draft）**

| Namespace | 每个 slice 的有效长度 | 512 B 对齐后的步长 | Slice 数 | 对象大小 |
| :--- | :--- | :--- | :--- | :--- |
| `tenant-a_k_pp0` | `(512 + 64 × 2 + 4 × 4) × 64` = **41,984 B** | `41,984 B` | 78 | `78 × 41,984` = **3,274,752 B（3.12 MiB）** |
| `tenant-a_indexer_pp0` | `(128 + 4) × 64` = **8,448 B** | `8,704 B` | 78 | `77 × 8,704 + 8,448` = **678,656 B（0.65 MiB）** |

> 主 KV 每片 `41,984 B` 刚好为 512 B 倍数；Indexer 前 77 片每片后留 `256 B` 空隙使下一片起点对齐至 `8,704 B` 步长，**最后一个 slice 无需对齐 512 B**，只计原始 `8,448 B`。

## 3. KVClient 请求 512B 对齐适配

### 3.1 核心问题：动态累加依赖同 Key 内「低偏移先到」

当 KVClient 动态累加前面已到达 slice 的对齐长度来计算当前请求的 ASU offset 时，若前置低偏移分片未先到达，同一请求参数 `(dst_offset=512, length=512)` 无法区分实际应写到 `1024` 还是 `512`：

![为什么累加计算对齐 Offset 必须保证低 Offset 先到](assets/align_01_offset_order.svg)

各推理引擎的请求顺序与 Slice 特征如下：

| 推理引擎 | 同一 Key 内是否满足低偏移先到 | 同 Key 内 Slice 是否等长 |
| :--- | :--- | :--- |
| **vLLM-Ascend v0.30.0** | **满足**：同一 worker 按低 offset → 高 offset 调用，单接收线程 FIFO 取任务并同步调用 Mooncake | **不等长**：同一对象合并写入主 KV、Indexer K、Indexer Scale 等不同长度 slice |
| **SGLang Direct Linker** | **不满足**：多线程并发执行 LOAD / 传输，可能乱序 | **等长**（无 draft）：按 pool 拆分为独立 namespace，同 key 内各层 slice 长度一致 |

### 3.2 双引擎 Offset 换算策略

结合两类引擎各自的结构特征，采用**按 Namespace 区分策略**的方式同时覆盖不等长有序与等长乱序场景：

| 接入路径 | 适用特征 | ASU Offset 计算方式 |
| :--- | :--- | :--- |
| **vLLM-Ascend layerwise 完整写入** | 同 key 内 slice 不等长，单线程按低 → 高 offset 连续到达 | 维护每 key 游标，依次将前序每个 slice 对齐后的长度累加：`next_offset = cur_offset + align_up(len, 512)` |
| **SGLang Direct Linker**（无 draft） | 多线程并发可能乱序，但同 key 内所有 slice 等长 | 按最终 namespace 配置原始 slice 长度 `raw_len`，无状态直算：`asu_offset = (raw_offset / raw_len) × align_up(raw_len, 512)` |

### 3.3 KVClient 执行点与无锁游标设计

![KVClient 偏移换算执行点与无锁游标流水线](assets/align_03_workerloop_pipeline.svg)

每个 KVClient 实例仅由**唯一单线程**执行 `WorkerLoop()`。在该线程中、调用 `BuildTransportTasks(task)` 进行 DHT 路由拆批之前执行 `AlignOffsets(*task)`：

```cpp
auto status = AlignOffsets(*task);
if (status.ok()) {
    status = BuildTransportTasks(task);
}
```

该执行点同时满足三项设计需求：

1. **整批上下文完整**：进入 `AlignOffsets(*task)` 时，`ctx->entries` 已完成 key 与最终 namespace 解析，且同一批次尚未被 DHT 拆分到多个节点任务。
2. **游标表天然无锁**：累加游标表仅由 `WorkerLoop()` 单线程访问，不需要加锁，避免热路径锁竞争。
3. **自动清理游标**：对走串行累加策略的 key，校验原始 offset 连续推进并在到达对象末尾时立即删除游标条目，控制内存占用。

## 4. 边界条件与待验证项

- **异常游标回收**：vLLM-Ascend 逐层写入若中途失败或会话被撤销、未能推进到对象末尾，需在 `WorkerLoop()` 中为游标表增加超时清理或新请求重入（`raw_offset == 0` 时重置游标）机制，防止游标泄漏或污染后续重试。
- **SGLang 等长假设实测核验**：当前 GLM-5.2、GLM-5.3 与 DeepSeek-V4.1-Flash 在 SGLang Direct Linker 无 draft 路径下的等长结论基于 `v0.5.23` 源码推导，需在真实写请求中抓取 `sizes` 数组做端到端核对。
- **受限配置范围**：启用 draft 模型或显式配置非零 `layerwise_max_transfer_bytes` 会改变 slice 切分边界，上线前须确保离线计算工具配置与运行时实际拆分一致；vLLM-Ascend 下 DeepSeek-V4.1-Flash 需关闭 `use_layerwise`。
- **330 演进收口**：330 版本支持非 512 B `offset` 后，可按后端能力开关关闭 `AlignOffsets(*task)` 换算，离线计算工具同步切回无空隙总长口径。
