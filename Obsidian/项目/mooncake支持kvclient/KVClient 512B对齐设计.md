
## 1. 背景与对齐约束

推理引擎通过 Mooncake Store 向 ASU 写入 KV Cache 时，部分组件（如 Indexer Scale `256 B`、SGLang Indexer 页 `8,448 B`）长度不是 512 B 的整数倍。当前版本下的对齐约束如下：

![KVClient 512 B 对齐约束与版本演进](assets/tbl_01_alignment_constraints.svg)

> [!important] 核心一致性约束
> 离线 ASU namespace 大小计算工具与运行时 KVClient 的 PUT / GET 偏移换算，全量提交及逐层分批提交时均需保持一致。

## 2. 推理引擎 HBM → ASU 布局分析

以 GLM-5.2为例，不同推理引擎的 HBM 排布与向 Mooncake 导出的 slice 结构存在差异，决定了ASU对象大小计算与在线 offset 换算策略。

### 2.1 vLLM-Ascend（v0.30.0）


![ASU 对象大小计算（vLLM-Ascend）](assets/tbl_02_vllm_asu_calc.svg)

> [!info] 说明
> 最后一个 slice 无需对齐 512 B。上表总计 **6,904,320 B（6.58 MiB）** 对应每片 `Indexer scale` 后均有后续 slice（如最后一层以已对齐的主 KV 结尾）；若最后一片恰好为 `Indexer scale`（`256 B`），尾部不补 `256 B` 空隙，对象大小为 **6,904,064 B**。

![GLM-5.2 HBM -> ASU 布局（vLLM-Ascend）](assets/glm52_vllm_hbm_to_asu.svg)

**布局与 Slice 拆分规则**

- **同对象合并写入**：主 KV、Indexer K、Indexer Scale 共用同一个 ASU 对象；Indexer K 与 Scale 在 HBM 中共用一块连续 allocation，但作为两个独立 tensor view 分别导出（先排所有 block 的 K，再排所有 block 的 Scale），写 `block 0` 时按 `主 KV → Indexer K → Indexer Scale` 顺序提交。
- **典型长度来源（128 token/block · 主 KV packed C8 · Indexer INT8）**：
  - 主 KV：每 token 为 `512 B` 量化 NoPE + `64 × 2 B` BF16 RoPE + `4 × 4 B` FP32 scale = `656 B`，整块 `656 × 128 = 83,968 B`（512 B 倍数）。
  - Indexer K：`128 × 1 B × 128 = 16,384 B`（512 B 倍数）。
  - Indexer Scale：`1 × 2 B (FP16) × 128 = 256 B`（非 512 B 倍数，其后需留 `256 B` 空隙使下一片起点对齐至 `100,864`）。
- **每层 Slice 数量变化条件**（由 `_infer_cache_group_metadata()` 决定 tensor 数、`_get_cache_transfer_segments()` 决定单 tensor 分段数）：

![vLLM-Ascend 带 Indexer 单层 Slice 数量变化条件](assets/tbl_03_vllm_slice_variants.svg)

**关键配置约束**

- **Block Size 校验**：SFA 仅支持 128 token 的 kernel block，逻辑 `block_size` 必须为 **128 的正整数倍**（传入 64 时 vLLM 启动报错 `No common block size for 64.`，计算工具须直接提示无效）：

  ```python
  class AscendSFABackend(AttentionBackend):
      @staticmethod
      def get_supported_kernel_block_sizes(kv_cache_spec=None) -> list[int]:
          return [128]
  ```

- **独立 Dtype 配置**：通过 `--kv-cache-dtype` 与 `--attention_config.indexer_kv_dtype` 分别控制主 KV 与 Indexer 的存储精度。
- **不支持模型路径**：DeepSeek-V4.1-Flash 因 CED 混合注意力结构限制，在 vLLM-Ascend 中不支持 layerwise（`use_layerwise` 须保持 `false`）。



### 2.2 SGLang Direct Linker（v0.5.23）

![ASU 对象大小计算（SGLang Direct Linker）](assets/tbl_05_sglang_asu_calc.svg)

> [!info] 说明
> - **后端布局差异（FlashMLA vs TRTLLM）**：上表按 **FlashMLA**（scaled-FP8）计算，主 KV 每 token 含 `16 B` FP32 scale，合计 `512 + 128 + 16 = 656 B`（单 slice `41,984 B`）；若后端为 **TRTLLM**，主 KV 存储不带 scale 的纯 FP8 布局，每 token 为 `512 + 128 = 640 B`（64 tokens/page 下单 slice 为 `40,960 B`，78 层对象大小为 `3,194,880 B` / `3.05 MiB`）。
> - **Indexer 存储格式**：`DSATokenToKVPool` 中 Indexer 格式独立于主 KV `dtype`——默认固定为 **FP8 E4M3 K + FP32 scale**（每 token `128 + 4 = 132 B`，单 slice `8,448 B`）；仅在 SM100 GPU 显式开启 `--enable-fp4-indexer` 时切换为 **FP4 E2M1 K + UE8M0 scale**（每 token `64 + 4 = 68 B`，单 slice `4,352 B`，对齐步长 `4,608 B`）。
> - **512 B 对齐规则**：主 KV 每片（FlashMLA `41,984 B` / TRTLLM `40,960 B`）均刚好为 512 B 倍数；Indexer 前 77 片每片后留 `256 B` 空隙使下一片起点对齐至 `8,704 B` 步长，**最后一个 slice 无需对齐 512 B**，只计原始 `8,448 B`。

![GLM-5.2 HBM -> ASU 布局（SGLang Direct Linker）](assets/glm52_sglang_hbm_to_asu.svg)

**布局与同 Key 等长特征**

- **按 Pool 拆分独立 Namespace**：主 KV 与 Indexer 分别写入独立 namespace（`tenant-a_k_pp0`、`tenant-a_indexer_pp0`）。Indexer 在 HBM 中按 `[K 0 | Scale 0][K 1 | Scale 1]...` 页内交错排布，Direct Linker 按整页取数（`rows_are_pages=True`），每层作为 **1 个 `8,448 B` slice** 传给 Mooncake。
- **共享 Top-K 层仍提交 78 层 Indexer**：开启 `--enable-unified-cache-external-linker` 后，`_should_elide_dsa_index_k()` 返回 `False`，`DSATokenToKVPool` 默认 `skip_topk_layers` 全 `False`，因此 78 层全部提交 Indexer buffer。
- **同 Key 内 Slice 等长核对**（`sglang v0.5.23` + Mooncake Direct Linker + 无 draft）：

![SGLang Direct Linker 同 Key 内 Slice 等长核对](assets/tbl_04_sglang_equal_length.svg)



## 3. KVClient 请求 512B 对齐适配

### 3.1 核心问题：动态累加依赖同 Key 内「低偏移先到」

Mooncake 范围读写接口会通过 `all_dst_offsets` 为每个 slice 指定其在目标对象 Key 内的逻辑偏移：

```cpp
std::vector<int> batch_put_from_multi_buffer_ranges(
    const std::vector<std::string> &keys,
    const std::vector<std::vector<void *>> &all_buffers,
    const std::vector<std::vector<size_t>> &all_sizes,
    const std::vector<std::vector<size_t>> &all_dst_offsets) override;
```

当 KVClient 动态累加前序已到达 slice 的对齐长度来换算当前请求的 ASU offset 时，若前置低偏移分片未先到达，仅凭单次请求入参无法反推前面经过了多少次 512 B 补齐。以 **GLM-5.2 + vLLM-Ascend** 的两种真实配置为例，以下两种场景收到**完全相同的单次入参 `(dst_offset = 201,216, length = 83,968)`**，实际应写入的 ASU 起点却相差 `512 B`：

- **情况 A（`block_size = 128`，Layer 2 主 KV）**：前置 `Layer 0`（full）+ `Layer 1`（full）共 6 个 slice，原始累计长度 `2 × (83,968 + 16,384 + 256) = 201,216 B`；其中 2 片 `256 B` Indexer Scale 各补 `256 B` 空隙，实际 ASU 起点为 **`201,728`**。
- **情况 B（`block_size = 256` 且主 KV 页间有 stride 拆 2 段，Layer 1 主 KV 段 0）**：前置 `Layer 0`（full）为 `83,968 + 83,968 + 32,768 + 512 = 201,216 B`，4 个 slice 全部天然 512 B 对齐（`0 B` 空隙），实际 ASU 起点为 **`201,216`**。

![为什么动态累加 Offset 必须保证低偏移先到（GLM-5.2 + vLLM-Ascend 实例）](assets/align_01_offset_order.svg)

各推理引擎的请求顺序与 Slice 特征如下：

![各推理引擎同 Key 请求顺序与 Slice 等长特征对比](assets/tbl_06_engine_order_compare.svg)

### 3.2 双引擎 Offset 换算策略

结合两类引擎各自的结构特征，采用**按 Namespace 区分策略**的方式同时覆盖不等长有序与等长乱序场景：

![双引擎 ASU Offset 换算策略](assets/tbl_07_offset_strategies.svg)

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

**游标数据结构**

```cpp
enum class IoDirection : uint8_t { Read, Write };

struct CursorKey {
    uint32_t gnsid;         // 最终 ASU namespace ID
    BinaryKey key;          // 对象二进制 Key
    IoDirection direction;  // 读写方向隔离，避免同 Key 读/写游标互相干扰
};

struct OffsetCursor {
    uint64_t rawEnd{0};     // 已推进到的原始逻辑结束偏移（用于校验连续性）
    uint64_t asuEnd{0};     // 对应已推进到的 512 B 对齐后 ASU 结束偏移
};

// 仅在 WorkerLoop() 单线程内访问，天然无锁
std::unordered_map<CursorKey, OffsetCursor, CursorKeyHash> offsetCursors_;
```

**展平批次上的连续段扫描**

Mooncake 原始接口按 Key 分组传入分片（`keys[i]` 对应 `all_buffers[i]`、`all_sizes[i]`、`all_dst_offsets[i]`），但在 KVClient 适配层会被展平为一维 entry 序列，同一 Key 的各 slice 在展平后依然相邻：

```text
[ Key A · slice 0, Key A · slice 1, Key A · slice 2, Key B · slice 0, Key B · slice 1, ... ]
  └─────────────── 同 Key 连续段（查表 1 次）──────────────┘  └─────── 下一 Key 连续段 ───────┘
```

利用这一连续性，`AlignOffsets()` 直接按同 Key 相邻段线性扫描，避免对每个 slice 重复查哈希表：

1. **段首取游标**：进入某个 Key 的连续段时，按 `(gnsid, key, direction)` 仅查询一次 `offsetCursors_`（若首片 `raw_offset == 0`，则初始化游标 `{0, 0}`）。
2. **段内顺序推进**：遍历段内每个 slice，校验原始偏移连续（`raw_offset == cursor.rawEnd`）后将目标偏移改写为 `cursor.asuEnd`，并原地推进局部游标（`rawEnd += len`、`asuEnd += align_up(len, 512)`）。
3. **段尾写回或删除**：离开该连续段时，若已推进到对象末尾则直接从 `offsetCursors_` 删除该条目；否则将更新后的 `OffsetCursor` 写回，供后续分批请求继续累加。

## 4. 边界条件与待验证项

- **异常游标回收**：vLLM-Ascend 逐层写入若中途失败或会话被撤销、未能推进到对象末尾，需在 `WorkerLoop()` 中为游标表增加超时清理或新请求重入（`raw_offset == 0` 时重置游标）机制，防止游标泄漏或污染后续重试。
- **SGLang 等长假设实测核验**：当前 GLM-5.2、GLM-5.3 与 DeepSeek-V4.1-Flash 在 SGLang Direct Linker 无 draft 路径下的等长结论基于 `v0.5.23` 源码推导，需在真实写请求中抓取 `sizes` 数组做端到端核对。
- **受限配置范围**：启用 draft 模型或显式配置非零 `layerwise_max_transfer_bytes` 会改变 slice 切分边界，须确保离线计算工具配置与运行时实际拆分一致；vLLM-Ascend 下 DeepSeek-V4.1-Flash 需关闭 `use_layerwise`。

