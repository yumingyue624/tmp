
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
- **全量模式（`use_layerwise=false`）与 DeepSeek-V4.1-Flash**：DeepSeek-V4.1-Flash 因 CED 混合注意力结构（含压缩 MLA、Indexer、`CircularBufferSpec` 压缩器状态环与 SWA 多组缓存），不走单组 `layerwise` 路径，在 vLLM-Ascend 中通过全量接口 `batch_put_from_multi_buffers` / `batch_get_into_multi_buffers` 按缓存组提交；其 key（`ChunkPoolKey`）固定携带 `@pp_rank:<r>@group:<g>`，经 `VllmKeyResolver` 解析为独立 namespace `<base_kvns>_group<g>_pp<r>`，每个对象内仍按有序 `sizes[]` 累加逻辑偏移写入 KVClient，与 `layerwise` 共用同一套偏移映射模型。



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

#### 投机推理（Draft）对 KV Cache 布局的影响

开启投机推理后，draft 层的 KV Cache 会以不同模式写入 Mooncake，既可能增加单 Key 内的总 slice 数，也可能在特定配置下打破「同 Key 内 slice 等长」假设：

- **Packed MTP 场景示例（以 GLM-5.2 为例）**

![SGLang Direct Linker 开启 Packed MTP Draft 的 Slice 组成变化](assets/tbl_08_sglang_packed_draft.svg)

> [!info] 说明
> - **默认配置（未单独指定 `--speculative-draft-kv-cache-dtype`）**：draft 与 target 共享相同的 `page_size`、模型维度、`kv_cache_dtype` 与 `use_fp4_indexer`，同 Key 内所有 slice **依然等长**（仅总 slice 数从 `78` 变为 `78 + draft 层数`）。
> - **异构 dtype 配置（显式指定不同的 `--speculative-draft-kv-cache-dtype`）**：例如 target 用 FP8（`656 B/token`）、draft 用 BF16（`1,152 B/token`）时，draft buffer 与 target buffer 拼在同一个 `_k_pp0` Key 中，**同 Key 内会出现不等长 slice**。

- **Draft 层 4 种表示模式与同 Key 不等长触发条件**

![SGLang Draft 层 4 种表示模式与同 Key 不等长触发条件](assets/tbl_10_sglang_draft_modes.svg)

- **重点模型 Direct Linker 版本支持与 Draft 模式**

![SGLang Direct Linker 重点模型支持矩阵与 Draft 模式核对](assets/tbl_09_sglang_model_support.svg)



## 3. KVClient 请求 512B 对齐适配

本节先分析逻辑偏移到 ASU 对齐偏移的映射问题与 KVClient 统一执行点，再分别给出**方案一（动态无锁游标 + 等长公式）**、**方案二（分段偏移映射表）**与**方案三（全量偏移映射表 · 模型配置驱动）**的对比与选型结论。

### 3.1 偏移换算问题分析与统一执行点

**逻辑偏移与对齐偏移的映射歧义**

Mooncake 范围读写接口会通过 `all_dst_offsets` 为每个 slice 指定其在目标对象 Key 内的逻辑偏移：

```cpp
std::vector<int> batch_put_from_multi_buffer_ranges(
    const std::vector<std::string> &keys,
    const std::vector<std::vector<void *>> &all_buffers,
    const std::vector<std::vector<size_t>> &all_sizes,
    const std::vector<std::vector<size_t>> &all_dst_offsets) override;
```

仅凭单次请求的原始偏移和长度，无法确定前面各片累计补齐了多少字节。以下用 GLM-5.2 的 INT8 主 KV 和 INT8 Indexer 做计算示例。两种情况下，当前请求均为 `(dst_offset = 201,216, length = 83,968)`，但目标起点相差 512 B。

| 逐层传输算例 | 当前请求 | 前置 Slice 的原始长度（B） | 累计补齐（B） | ASU 起点（B） |
|---|---|---|---:|---:|
| A · `block_size=128`，不限制单段长度 | L2 主 KV | L0 和 L1 各有 `83,968 + 16,384 + 256` | 512 | 201,728 |
| B · `block_size=256`，单段上限为 83,968 B | L1 主 KV 第一段 | L0 为 `83,968 + 83,968 + 32,768 + 512` | 0 | 201,216 |

算例 A 的两个 Indexer Scale 各需补齐 256 B。算例 B 按 KVClient 的 `layerwise_max_transfer_bytes` 规则将连续的 167,936 B 主 KV 等分成两段，所有前置 Slice 均已对齐。这里假设传输端采用相同的字节上限，仅用于说明偏移计算，与物理页是否连续无关。

**推理引擎请求顺序与 Slice 等长特征**

![各推理引擎同 Key 请求顺序与 Slice 等长特征对比](assets/tbl_06_engine_order_compare.svg)

**KVClient 统一执行点**

每个 KVClient 实例仅由**唯一单线程**执行 `WorkerLoop()`。两套方案均在该线程中、调用 `BuildTransportTasks(task)` 进行 DHT 路由拆批之前执行 `AlignOffsets(*task)`：

```cpp
auto status = AlignOffsets(*task);
if (status.ok()) {
    status = BuildTransportTasks(task);
}
```

该执行点满足以下设计要求：

- **整批上下文完整**：进入 `AlignOffsets(*task)` 时，`ctx->entries` 已完成 Key 与最终 namespace（`gnsid`）解析，且同一批次尚未被 DHT 拆散到多个节点任务。
- **单点可控**：偏移换算集中于统一入口，可按配置开关灵活启用或关闭透传。

---

### 3.2 方案一：动态无锁游标 + 等长公式（双策略）

结合两类引擎各自的结构特征，采用**按 Namespace 区分策略**的方式同时覆盖不等长有序（vLLM-Ascend）与等长乱序（SGLang）场景：

![双引擎 ASU Offset 换算策略](assets/tbl_07_offset_strategies.svg)

**WorkerLoop 执行流水线与无锁游标**

![KVClient 偏移换算执行点与无锁游标流水线](assets/align_03_workerloop_pipeline.svg)

依托 `WorkerLoop()` 单线程执行特性，串行累加路径具备两项关键性质：

1. **游标表天然无锁**：累加游标表仅由 `WorkerLoop()` 单线程访问，不需要加锁，避免热路径锁竞争。
2. **自动清理游标**：对走串行累加策略的 Key，校验原始 offset 连续推进并在到达对象末尾时立即删除游标条目，控制内存占用。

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

---

### 3.3 方案二：分段偏移映射表

**核心思路**

离线 ASU 对象大小计算工具在计算每个 `namespace` 对象总大小时，已经展开了完整的有序 slice 长度列表 `[s_0, s_1, ..., s_{N-1}]`。可复用该结果，**仅导出其中非 512 B 对齐 slice 结束处的原始偏移 `rawEnds[K]` 与累计补齐字节数 `cumPads[K + 1]`（首位补 `0` 哨兵）** 作为该 `namespace` 的只读分段偏移映射表，由 KVClient 启动时按 `gnsid` 加载。

- **空间紧凑（GLM-5.2 实例）**：GLM-5.2 整个 78 层 120 个 slice 中，**只有 21 片 `Indexer scale`（`256 B`）需要补齐**，整张分段偏移映射表仅 `21 × 8 + 22 × 8 = 344 B`（常驻 L1 Cache）：
  ```text
  rawEnds = [100608, 201216, 301824, ..., 6647040]          // K = 21
  cumPads = [0, 256, 512, 768, ..., 5376]                   // K + 1 = 22（cumPads[0]=0 消除边界分支）
  ```
- **批内栈上 `hint` 区间快路径（均摊 O(1)，乱序 O(log K)）**：由于整块写入时 slice 严格顺序推进，而逐层批量提交时同一层的 3 个 slice（`主 KV` / `Indexer K` / `Indexer Scale`）全部落在同一个 `[rawEnds[k - 1], rawEnds[k])` 区间内，在 `AlignOffsets(*task)` 栈上维护一个临时局部索引 `size_t hint = 0`（随函数结束销毁，零跨批持久状态），即可按三级路径完成换算：
  1. **快路径 1（`O(1)`，2 次比较）**：`rawOffset` 仍落在当前 `hint` 区间 → 直接返回 `rawOffset + cumPads[hint]`；
  2. **快路径 2（`O(1)`，顺推 1 步）**：顺序推进刚好跨过 1 个补齐点 → `++hint` 后返回 `rawOffset + cumPads[hint]`；
  3. **兜底路径（`O(log K)`）**：乱序或跨层跳转时回退 `std::upper_bound` 二分定位并更新 `hint`（GLM-5.2 最多 5 次比较，`< 15 ns`）。

- **统一覆盖 SGLang**：SGLang 等长场景（如 `tenant-a_indexer_pp0`）既可直接复用同一张映射表，也可在配置中用 `uniformRawLen = 8448` 折叠为单整数步长直算，避免展开 77 项映射。

![分段偏移映射表：批内栈上 hint 区间快路径流程](assets/align_04_static_offset_hint.svg)

**数据结构与查表逻辑**

```cpp
struct NamespaceAlignPlan {
    std::vector<uint64_t> rawEnds;   // K 个非对齐 slice 的 raw 结束偏移（严格递增）
    std::vector<uint64_t> cumPads;   // K + 1 项，cumPads[0] = 0 哨兵消除 k == 0 分支
    uint64_t uniformRawLen{0};       // 可选：等长场景折叠直算（非 0 时优先走公式）
    uint64_t uniformAlignedLen{0};   // align_up(uniformRawLen, 512)
};

// 启动时按 gnsid 加载一次，运行期完全只读、天然无锁
std::unordered_map<uint32_t, NamespaceAlignPlan> alignPlans_;

inline uint64_t ResolveAsuOffset(const NamespaceAlignPlan &plan,
                                 uint64_t rawOffset,
                                 size_t &hint) {
    if (plan.uniformRawLen != 0) {
        return (rawOffset / plan.uniformRawLen) * plan.uniformAlignedLen;
    }
    const size_t kNum = plan.rawEnds.size();
    if (kNum == 0) {
        return rawOffset;
    }
    // 快路径 1：仍落在当前 hint 区间（覆盖同层全部 3 个 slice 与全部 shared 层）
    if ((hint == 0 || plan.rawEnds[hint - 1] <= rawOffset) &&
        (hint == kNum || rawOffset < plan.rawEnds[hint])) {
        return rawOffset + plan.cumPads[hint];
    }
    // 快路径 2：顺序推进刚好跨过 1 个补齐点
    if (hint < kNum && plan.rawEnds[hint] <= rawOffset &&
        (hint + 1 == kNum || rawOffset < plan.rawEnds[hint + 1])) {
        ++hint;
        return rawOffset + plan.cumPads[hint];
    }
    // 兜底：乱序或跨层跳转时回退二分，并更新 hint
    hint = static_cast<size_t>(
        std::upper_bound(plan.rawEnds.begin(), plan.rawEnds.end(), rawOffset) -
        plan.rawEnds.begin());
    return rawOffset + plan.cumPads[hint];
}
```

**优缺点分析**

- **优点**：完全无状态、无锁、顺序与同层批量场景均摊 `O(1)`，天然抗多线程乱序并支持任意单层 Range GET；vLLM-Ascend 与 SGLang（含异构 packed draft、PP>1 不均衡切层）一套逻辑统一；与离线 ASU 计算工具同源，避免离线与在线映射不一致；无需补齐或后端支持非 512 B `offset` 时，置空映射表即可直通。
- **缺点**：直接展示多对大整数偏移的配置文件人工可读性一般，需要依赖离线 ASU 计算工具自动生成并下发配置。

---

### 3.4 方案三：全量偏移映射表（模型配置驱动）

**核心思路**

在方案二的基础上进一步消除底层偏移表的人工配置负担，并实现离线建表与在线换算的二进制同源：

- **用户侧只配高层语义模型参数**：在现有 KVClient 配置文件（`kv_semantics/kv_test/kv_test_aicpu.conf`）中补充 `model.*` 配置项（`model.name`、`model.block_size`、`model.kv_dtype`、`model.pp_size` 等），**不感知底层偏移表，也无需传入外部模型路径**；支持哪些模型由 `kv_semantics` 仓内自带的精简规格表 `config/model-configs.json` 严格白名单控制。
- **核心算法沉淀为独立共享库 `libkv_layout.so`**：同时驱动服务启动前的离线脚本 `cal_ns_sizes.sh`（仅输出 `ns:value_size` 供 ASU DM 平台建表）与服务初始化阶段 `KvClientImpl::Init()`（计算并注入全量 `rawOffset -> {asuOffset, expectedLength}` 哈希表）。
- **运行期严格 `O(1)` 查表 + 长度一致校验**：记录对象全部 slice 的偏移映射，天然无状态、无锁、抗多线程乱序；首版对所有模型 namespace 统一执行 `rawOffset` 命中与 `length == expectedLength` 严格校验（全对齐 namespace 标记 `isIdentity = true` 仅省去 `offset` 改写，仍保留边界校验）。

---

### 3.5 三方案对比与选型结论

![KVClient 512 B 对齐适配三方案对比](assets/tbl_11_plan_comparison.svg)

> [!important] 最终选型结论
> **最终决定采用方案三（全量偏移映射表 · 模型配置驱动）**。该方案对用户配置最友好，由同一 `libkv_layout.so` 保证 DM 建表值与在线偏移映射 100% 二进制同源，运行期完全无状态、严格 `O(1)` 查表并自带越界防护，且可通过三层解耦支持多模型与多配置扩展。具体架构与工程落地方案见第 4 章。

---

## 4. 方案三详细架构设计（跨模型通用布局与偏移映射）

### 4.1 整体架构与三层解耦流水线

为避免后续接入更多模型与部署组合时为每个 `(model, config)` 组合堆砌特判代码，将 `libkv_layout.so` 内部拆分为 **3 层正交的流水线**：**显式模型规格与能力校验 → 按 `(engine, arch)` 分发的布局展开 → 模型与引擎无关的偏移映射引擎**。同一份共享库同时支撑离线 `cal_ns_sizes.sh` 与服务热路径 `AlignWithOffsetMap()`。

![方案三总体架构：三层通用布局计算库与全量 O(1) 偏移映射](assets/align_05_model_config_layout.svg)

```text
[层 1: 显式规格与能力]  内置 config/model-configs.json（arch + engines 能力） ──►  校验引擎/正交模式支持并输出生效几何参数
                                                                                    │
[层 2: (engine, arch) 展开]  按 (InferenceEngine, arch) 分发复用 C++ 展开函数  ──►  NamespaceSlicePlan（{namespaceName, sliceLengths[]}）
                                                                                    │
[层 3: 偏移映射引擎]  BuildOffsetMap（uint64 累加 + 全量校验）                 ──►  NamespaceOffsetMap（{valueSizeBytes, isIdentity, offsetMap}）
```

---

### 4.2 跨模型与跨配置通用计算设计

#### 1）层 1：仓内单一精简规格表 `model-configs.json`（显式 `arch` + 正交 `engines` 能力声明）

HF `config.json` 只描述模型权重几何维度，无法独立决定 Mooncake 的 buffer 顺序、活跃层与 key 归属，且整份文件包含大量与 KV Cache 无关的冗余字段。参考 UCM 现有计算器（`docs/source/_static/model-configs.js`）仅摘录核心几何字段的做法，以及 `kv_semantics/metrics/config/kv_metrics.yaml` 的单文件随包打包方式，本方案在 `kv_semantics` 仓内仅维护**唯一一份精简规格文件 `kv_semantics/config/model-configs.json`**：

1. **顶层 `arch` + 几何维度 + 正交 `engines` 能力矩阵**：每个模型条目显式声明自身 KV 缓存架构族 **`arch`**（如 `"dsa"`、`"dsv4"`）与核心几何字段（源自官方 `config.json`），并在 `"engines"` 下按引擎独立声明正交能力开关与引擎特例参数：
   - 引擎条目是否存在即表示该模型是否支持该推理引擎（`vllm_ascend` 存在即天然支持全量 bulk 写，不再冗余声明 `supports_bulk`）；
   - `vllm_ascend` 通过 `"supports_layerwise"` 独立控制是否支持逐层写，并可附带精确的引擎级活跃 Indexer 层号数组 `"indexer_layer_indices"`（严格对应官方 `config.json` 中 `indexer_types[i] != "shared"` 的真实层号，而非仅写总数）；
   - `sglang` 通过 `"supports_layerwise"` 与 `"supports_direct_linker"` 正交声明逐层与直连能力（不把多个正交维度拼成一个复合 key）。
   - 未声明支持的引擎或被关闭的能力组合在初始化阶段直接报 `UNSUPPORTED`，无需在展开代码里散落 `if` 特判。
2. **固定路径访问 + 严格白名单**：`config/model-configs.json` 随 `COMPONENT ucm` 打包安装；`libkv_layout.so` 通过 `dladdr` 定位自身目录，**固定只读取** `$ORIGIN/../config/model-configs.json`，不向用户开放外部模型配置路径。第一版白名单仅收录 **`glm-5.2`**、**`glm-5.3`** 与 **`deepseek-v4.1-flash`** 三个模型，未命中白名单直接拒绝执行。
3. **同架构新模型零代码扩展**：后续新增复用已有 `(engine, arch)` 展开逻辑的模型（如 `glm-5.2` → `glm-5.3`），只需在 `model-configs.json` 中追加一条数据条目，不改任何 C++ 展开函数。

`kv_semantics/config/model-configs.json` 结构示例（第一版 3 模型，正交表达 `arch`、`engines` 能力与压缩比）：

```json
{
  "glm-5.2": {
    "arch": "dsa",
    "num_hidden_layers": 78,
    "num_nextn_predict_layers": 1,
    "kv_lora_rank": 512,
    "qk_rope_head_dim": 64,
    "index_head_dim": 128,
    "engines": {
      "vllm_ascend": {
        "supports_layerwise": true,
        "indexer_layer_indices": [0, 1, 2, 6, 10, 14, 18, 22, 26, 30, 34, 38, 42, 46, 50, 54, 58, 62, 66, 70, 74]
      },
      "sglang": {
        "supports_layerwise": false,
        "supports_direct_linker": true
      }
    }
  },
  "glm-5.3": {
    "arch": "dsa",
    "num_hidden_layers": 78,
    "num_nextn_predict_layers": 1,
    "kv_lora_rank": 512,
    "qk_rope_head_dim": 64,
    "index_head_dim": 128,
    "engines": {
      "vllm_ascend": {
        "supports_layerwise": true,
        "indexer_layer_indices": [0, 1, 2, 6, 10, 14, 18, 22, 26, 30, 34, 38, 42, 46, 50, 54, 58, 62, 66, 70, 74]
      },
      "sglang": {
        "supports_layerwise": false,
        "supports_direct_linker": true
      }
    }
  },
  "deepseek-v4.1-flash": {
    "arch": "dsv4",
    "num_hidden_layers": 40,
    "num_nextn_predict_layers": 3,
    "head_dim": 512,
    "qk_rope_head_dim": 64,
    "index_head_dim": 128,
    "sliding_window": 128,
    "compress_ratios": [0, 0, "2 (x18, L2..19)", "1 (x20, L20..39)"],
    "kv_source_layer_ids": [2, 8, 14, 20],
    "candidate_source_layer_id": 20,
    "engines": {
      "vllm_ascend": {
        "supports_layerwise": false
      },
      "sglang": {
        "supports_layerwise": false,
        "supports_direct_linker": true
      }
    }
  }
}
```

#### 2）层 2：按 `(engine, arch)` 分发复用的展开函数（`NamespaceSlicePlan`）

层 2 不为每个模型和参数组合写独立 packer，也不在 JSON 中维护冗余的回调函数名字符串，而是通过 `(InferenceEngine, spec.arch)` 直接分发到对应的普通 C++ 展开函数，并将**本 rank 的 buffer 形状、PP 层范围、传输开关（`use_layerwise` / `use_direct_linker`）与 draft 布局**作为显式输入，统一输出 `NamespaceSlicePlan`：

```cpp
struct NamespaceSlicePlan {
    std::string namespaceName;               // 复用 FormatNamespaceName 生成最终 namespace
    std::vector<std::uint64_t> sliceLengths; // 该 namespace 内有序 slice 的原始字节长度（uint64 防中间溢出）
};
```

- **复用展开函数清单（按 `(engine, arch)` 分发）**：
  - `ExpandVllmDsa`（`vllm_ascend + dsa`，GLM-5.2 / GLM-5.3 共用）：按 `indexer_layer_indices` 真实层号展开各层主 KV（C8/`int8` 单片 `656 B/tok`、`turboquant_4bit_nc` `386 B/tok`、BF16/FP16 分别传输 `k_nope` 和 `k_pe`）与活跃 Indexer K/Scale（`int8` FP16 2B / `fp8` FP32 4B / `mxfp4` UE8M0 4B），末 stage 追加可选 `mtp_layers`（自带活跃 Indexer）；并按 `vllm-ascend v0.30.0` 命名规则生成最终 namespace（`layerwise` PP=1 为 `<base_kvns>`，PP>1 为 `<base_kvns>_pp<r>`，`bulk` 为 `<base_kvns>_group0_pp<r>`）。
  - `ExpandSglangDsa`（`sglang + dsa`，GLM-5.2 / GLM-5.3 共用）：严格校验 CUDA DSA 物理页 `block_size=64`（`v0.5.23 memory_pool.py:5371`），按 SGLang `get_pp_indices`（余数后置）切分 PP，主 KV 与 Indexer 分 key（`_k_pp<r>` / `_indexer_pp<r>`），packed draft 追加到末 stage 各自 key；主 KV 支持 FlashMLA（`656 B/tok`）、TRTLLM/`prims_ts`/`tilelang`（原始 FP8 `576 B/tok`）与 BF16，Indexer 严格对齐 `IndexKeyCache` 仅接受 FP8（`132 B/tok`，拒绝 `fp4`）。
  - `ExpandVllmDsv4`（`vllm_ascend + dsv4`，DeepSeek-V4.1-Flash）：依据 `vllm-ascend v0.30.0` 约束，层 1 保持 `supports_layerwise=false` 且仅开放 `pp_size=1` 全量 bulk 路径（`<base>_group<g>_pp0`）。按 `v0.30.0` `cache_config.py` 与 `pool_worker.py` 字典序展开：`group0` 仅含 `kv_source_layer_ids=[2,8,14,20]`，行数按 `block_size / compress_ratio` 分除且按 `[idx_K, idx_scale, (A5 L20 k_cache_folded), long_kv]` 排序；跳过 `prefix_cacheable=False` 的 `group1`（`CircularBufferSpec`）；展开全部 40 层的 10 个目标 SWA 组（`group2..group11`）及可选 DSpark 3 层 draft SWA 组（`group12`）。
  - `ExpandSglangDsv4`（`sglang + dsv4`，DeepSeek-V4.1-Flash）：严格校验 CUDA paged SWA `block_size=256`（`v0.5.23 kv_cache_configurator.py:2069`）与 `pp_size=1`，按 `sglang v0.5.23` `PoolName` 精确产出 `<base>_deepseek_v4_c1_pp0`（1 层 `[20]`）、`<base>_deepseek_v4_c1_indexer_pp0`（1 层，强制 FP4 `68 B/slot`）、`<base>_deepseek_v4_c2_pp0`（3 层 `[2,8,14]`，槽数 `block_size/2`）、`<base>_deepseek_v4_c2_indexer_pp0`（3 层）与可选 `<base>_swa_pp0`（40 目标层 + 可选 3 层 packed DSpark，`model.sglang.swa_bounded_replay=true` 时省略）；要求显式指定运行时 `KVLayout`（`v4`/`v41`/`v41_new`/`v41_fp8`/`v41_fp8_new`/`v41_fp4`/`v41_fp4_new`/`uniform_fp8`，拒绝语义不唯一的裸 `fp8 + flashmla`）。
  - 后续扩展 GQA 架构（如 `arch: "gqa"` 的 Qwen3-235B）：显式处理 `num_kv_heads < tp_size` 时的 KV head 复制规则——单 rank 有效头数 `effectiveKvHeads = (kvHeads >= tp) ? (kvHeads / tp) : 1`（并校验 `kvHeads % tp == 0 || tp % kvHeads == 0`），避免简单整除归零。
- **严格准入**：首版只接受已确认并验证过的 `(model, engine, 能力开关, draft_mode, dtype)` 组合，缺少对应引擎能力或展开函数时在初始化阶段直接报错，不作静默猜测。

#### 3）层 3：统一偏移映射引擎 `BuildOffsetMap`（`uint64_t` 累加 + 全量校验）

层 3 与具体模型和引擎完全解耦，接收任意 `NamespaceSlicePlan` 列表。为防止 `uint32_t` 累加溢出导致映射表错位或重复 key，所有中间偏移、对齐步长与总字节数均以 **`std::uint64_t`** 计算，并在建表阶段完成全部合法性校验后再窄化为协议偏移类型 `std::uint32_t`（对应 `KVBuffer::offset`）：

```cpp
Status BuildOffsetMaps(const std::vector<NamespaceSlicePlan>& plans,
                       std::uint32_t alignment,
                       std::unordered_map<std::uint32_t, NamespaceOffsetMap>& outByGnsid)
{
    constexpr std::uint64_t kMaxProtocolOffset = std::numeric_limits<std::uint32_t>::max();
    constexpr std::uint64_t kMaxProtocolSliceLength = 0xFFFFFFULL; // Batch LOAD/STORE 24-bit length limit
    outByGnsid.clear();

    for (const auto& plan : plans) {
        if (plan.namespaceName.empty() || plan.sliceLengths.empty()) {
            return Status::Error(StatusCode::INVALID_ARGUMENT, "empty namespace or slice plan");
        }
        NamespaceOffsetMap out;
        out.namespaceName = plan.namespaceName;
        out.gnsid = HashNamespace(plan.namespaceName);

        // 1. 校验 gnsid 哈希冲突与重复 namespace 布局冲突
        if (const auto it = outByGnsid.find(out.gnsid); it != outByGnsid.end()) {
            return Status::Error(StatusCode::INVALID_ARGUMENT,
                                 "gnsid collision or duplicate namespace: " + plan.namespaceName +
                                     " vs " + it->second.namespaceName);
        }

        std::uint64_t rawOff = 0;
        std::uint64_t asuOff = 0;
        out.offsetMap.reserve(plan.sliceLengths.size());

        for (std::size_t i = 0; i < plan.sliceLengths.size(); ++i) {
            const std::uint64_t len = plan.sliceLengths[i];
            // 2. 校验零长 slice、24-bit 协议单片上限（0xFFFFFF）与 32-bit 偏移上限
            if (len == 0 || len > kMaxProtocolSliceLength ||
                rawOff > kMaxProtocolOffset || asuOff > kMaxProtocolOffset) {
                return Status::Error(StatusCode::INVALID_ARGUMENT,
                                     "invalid slice length or offset overflow in " + plan.namespaceName);
            }
            const bool inserted =
                out.offsetMap
                    .emplace(static_cast<std::uint32_t>(rawOff),
                             OffsetMapEntry{static_cast<std::uint32_t>(asuOff),
                                            static_cast<std::uint32_t>(len)})
                    .second;
            if (!inserted) {
                return Status::Error(StatusCode::INTERNAL_ERROR, "duplicate raw offset in " + plan.namespaceName);
            }

            const bool isLast = (i + 1 == plan.sliceLengths.size());
            const std::uint64_t step = (isLast || alignment == 0) ? len : AlignUp64(len, alignment);
            if (rawOff > std::numeric_limits<std::uint64_t>::max() - len ||
                asuOff > std::numeric_limits<std::uint64_t>::max() - step) {
                return Status::Error(StatusCode::INVALID_ARGUMENT, "uint64 accumulation overflow");
            }
            rawOff += len;
            asuOff += step;
        }

        if (asuOff > kMaxProtocolOffset) {
            return Status::Error(StatusCode::INVALID_ARGUMENT,
                                 "total value_size exceeds protocol limit in " + plan.namespaceName);
        }
        out.rawTotalBytes = static_cast<std::size_t>(rawOff);
        out.valueSizeBytes = static_cast<std::size_t>(asuOff);
        // 首版即便 isIdentity == true 也保留 offsetMap，供热路径统一校验 rawOffset 与 expectedLength
        out.isIdentity = (asuOff == rawOff);
        outByGnsid.emplace(out.gnsid, std::move(out));
    }
    return Status::OK();
}
```

#### 4）端到端计算示例（以 GLM-5.2 为例）

1. **层 1 解析**：用户仅填 `model.name=glm-5.2`（配合 `inference.engine` 与 `model.vllm.use_layerwise` / `model.sglang.use_direct_linker`），`libkv_layout.so` 固定读取内置 `config/model-configs.json`，直接取出 `arch="dsa"`、`num_hidden_layers=78`、`kv_lora_rank=512`、`qk_rope_head_dim=64`、`index_head_dim=128` 与 `engines` 能力声明（`vllm_ascend`: `supports_layerwise=true`, `indexer_layer_indices=[0,1,2,6,10,...,74]`；`sglang`: `supports_layerwise=false`, `supports_direct_linker=true`），校验通过后按 `(engine, arch)` 分发至 `ExpandVllmDsa` 或 `ExpandSglangDsa`。
2. **层 2 展开**：
   - **vLLM-Ascend**（`block_size=128`, `kv_dtype=c8`, `indexer_dtype=int8`, `pp_size=1`）：
     主 KV `(512×1 + 64×2 + 4×4) × 128 = 83,968 B`，Indexer K `128×1 × 128 = 16,384 B`，Indexer Scale `1×2 × 128 = 256 B`。展开为 1 个 `NamespaceSlicePlan`：`tenant-a`，共 120 片 `[83968, 16384, 256, 83968, 16384, 256, ..., 83968]`。
   - **SGLang Direct Linker**（`block_size=64`, `kv_dtype=fp8_e4m3`, `indexer_dtype=fp8_e4m3`, `attn_backend=flashmla`, `pp_size=1`）：
     主 KV `656 × 64 = 41,984 B`，Indexer `(128 + 4) × 64 = 8,448 B`。按 Pool 展开为 2 个 `NamespaceSlicePlan`：`tenant-a_k_pp0`（78 × `41,984 B`）与 `tenant-a_indexer_pp0`（78 × `8,448 B`）。
3. **层 3 建表**：
   - **vLLM-Ascend（`tenant-a`）**：`L0` 映射 `0→0`、`83968→83968`、`100352→100352` 后补 256 B 到 `100864`；`L1` 映射 `100608→100864`、`184576→184832`、`200960→201216` 后补齐到 `201728`；直至第 120 片 `6814976→6820352`，最终 **`valueSizeBytes = 6,904,320`**，全量 120 项哈希表约 `4~5 KiB` 常驻 L1/L2 Cache。
   - **SGLang**：`tenant-a_k_pp0` 算出 **`valueSizeBytes = 3,274,752`**、`isIdentity = true`（保留 78 项映射表做边界校验，热路径仅省去 `offset` 改写）；`tenant-a_indexer_pp0` 映射 `0→0`、`8448→8704`、…、`650496→670208`，末片不补齐得 **`valueSizeBytes = 678,656`**。

---

### 4.3 工程目录规划与 `libkv_layout.so` 独立打包

```text
kv_semantics/
├── config/
│   └── model-configs.json                        # 唯一内置精简规格表（第一版收录 glm-5.2 / glm-5.3 / deepseek-v4.1-flash）
├── include/kv_types.h                          # KvClientConfig 新增 KvModelConfig
├── src/
│   ├── CMakeLists.txt                          # 编译独立 libkv_layout.so 与 kv_ns_size_tool 并打包 config/model-configs.json
│   ├── layout/                                 # 独立布局与 512B 对齐模块（330 取消限制时集中演进/摘除，不污染 common/utils）
│   │   ├── namespace_utils.h / .cc             # 下沉 HashNamespace + FormatNamespaceName（与 KeyResolver 共用）
│   │   ├── model_spec_loader.h / .cc           # 层 1：固定路径读取 config/model-configs.json + 白名单与正交能力校验
│   │   ├── kv_offset_map.h / .cc               # 层 2/3 + InitModelOffsetMaps + OffsetMapAligner（全部 512B 对齐收口于此）
│   │   └── tools/kv_ns_size_cli.cc             # 轻量 CLI 入口（仅输出 ns:value_size）
│   └── client/
│       ├── key_resolver.cc                     # 复用 namespace_utils，保证与离线输出命名 100% 一致
│       ├── utils/config_utils.cc               # 解析 model.* 配置项（沿用既有 key=value 格式）
│       ├── kv_client_impl.cc                   # Init() 调用 InitModelOffsetMaps() 并将偏移表移交 taskManager_
│       └── task/task_manager.h / .cc           # AlignOffsets() 经 OffsetMapAligner 完成 O(1) 查表（仅数行胶水调用）
├── tests/layout/kv_offset_map_test.cc          # 独立目录单元测试
└── scripts/cal_ns_sizes.sh                     # 面向用户的 Shell 工具脚本
```

- **命名与独立 `.so` 打包要点**：与仓库内 `libkv_client.so`、`libkv_transport.so`、`libkv_metrics.so`、`libkv_agent.so` 保持统一的 `libkv_<module>.so` 规范，命名为 **`libkv_layout.so`**（CMake 目标 `kv_layout`）。源码独立收口在 `src/layout/`（不侵入 `common/utils/`，无需 `CMakeLists.txt` 反向排除），独立编译 `libkv_layout.so`（仅依赖 C++17 标准库与 header-only `xxhash`，内置轻量子集 JSON 提取，零 CANN / CUDA / `hcomm` / `umc` 依赖）；`kv_transport` 与 `kv_client` 链接 `PUBLIC kv_layout`，`kv_ns_size_tool` 仅链接 `kv_layout` 且设置 `INSTALL_RPATH "$ORIGIN"`，连同 `cal_ns_sizes.sh` 与 `config/model-configs.json` 一并打入 `COMPONENT ucm`（参考 `kv_metrics.yaml` 的安装打包方式）。

---

### 4.4 配置项与离线脚本输出（`cal_ns_sizes.sh`）

```cpp
struct VllmModelOptions {
    bool useLayerwise{true};                    // 与 vLLM-Ascend 同名：true=逐层 layerwise（默认），false=全量 bulk
    std::string hardwareProfile{"a2_a3"};       // 仅 DSV4.1 生效："a2_a3"（默认）或 "a5"
    std::uint32_t mtpLayers{0};                 // 投机推理 MTP/DSpark 层数（默认 0，GLM=1、DSV4.1=3）
    std::uint64_t layerwiseMaxTransferBytes{0}; // 单段字节上限（默认 0=不拆段，仅 layerwise 生效）
};

struct SglangModelOptions {
    bool useDirectLinker{true};                 // 与 SGLang 外部 linker 开关对应（默认 true，首版仅支持 Direct Linker 路径）
    std::string attnBackend{"flashmla"};        // 默认 "flashmla"（656 B/tok）；TRTLLM/prims_ts/tilelang 为 576 B/tok
    std::string draftMode{"none"};              // 默认 "none"；packed MTP 设 "packed_mtp"
    std::uint32_t draftLayers{0};               // 默认 0；GLM-5.2/5.3 开启 1 层 MTP 填 1，DSV4.1 DSpark 填 3
    std::string draftKvDtype;                   // 默认空（跟随 kvDtype）；异构如 "bf16" 时填写
    bool swaBoundedReplay{false};               // sglang v0.5.23 DSV4.1 开启 --enable-encoder-swa-bounded-replay 时设 true
};

struct KvModelConfig {
    // 公共配置（双引擎通用）
    std::string name;                         // 白名单模型名："glm-5.2" / "glm-5.3" / "deepseek-v4.1-flash"
    std::string baseKvns;                     // 基础 namespace（即 Mooncake tenant_id，如 "tenant-a"）
    std::uint32_t blockSize{0};               // vLLM-Ascend DSA 为 128 的倍数；SGLang CUDA DSA 严格 64、DSV4.1 严格 256
    std::string kvDtype;                      // vLLM-Ascend 支持 c8/int8/bf16/turboquant_4bit_nc；SGLang GLM 支持 fp8_e4m3/bf16，DSV4.1 须显式填 v4/v41/v41_new/v41_fp8/v41_fp8_new/v41_fp4/v41_fp4_new/uniform_fp8
    std::string indexerDtype;                 // 留空按引擎与主KV默认：vLLM-Ascend 量化主KV默认 int8、BF16/FP16 默认跟随主KV；SGLang GLM 仅支持 fp8_e4m3，DSV4.1 仅支持 fp4
    std::uint32_t ppSize{1};                  // PP 并行数（默认 1）
    std::vector<std::uint32_t> ppLayerCounts; // PP>1 自定义各 stage 层数；留空时 vLLM 从倒数第二段往前补余数（如 19,20,20,19），SGLang 余数后置（如 19,19,20,20）
    std::uint32_t tpSize{1};                  // TP 并行数（默认 1；受 TP 分片/复制影响的布局使用）

    // 引擎专属配置（按 inference.engine 独立隔离，误配非当前引擎前缀时报错）
    VllmModelOptions vllm;
    SglangModelOptions sglang;

    bool Enabled() const noexcept { return !name.empty(); }
};
```

> [!info] 配置隔离与启用判定说明
> - **公共与引擎专属前缀分离**：双引擎共用 `model.*`（含 `model.indexer_dtype`，留空时按引擎取默认精度），vLLM-Ascend 专属项归入 `model.vllm.*`（沿用引擎原生 `use_layerwise` 布尔开关），SGLang 专属项归入 `model.sglang.*`（沿用 `use_direct_linker` 布尔开关），不把不同概念混为一个字段；若 `inference.engine` 与所填专属前缀冲突，加载阶段直接报错拦截。
> - **启用判定**：以 `!name.empty()` 判定是否启用模型驱动偏移映射（未配置任何 `model.*` 时保持关闭，兼容常规 `kv-test`）；若配置了其它 `model.*` 项却遗漏 `model.name`，`LoadFromFile` / `Init` 阶段直接报错拒绝。

配置文件示例（直接合入现有 `kv_semantics/kv_test/kv_test_aicpu.conf`，同一文件内按「**公共模型配置 / vLLM-Ascend 专属区 / SGLang 专属区**」分区组织，用户启动服务时只需按当前 `inference.engine` 关注对应分区即可）：

```ini
# === 既有 KVClient 基础与传输配置（kv_test_aicpu.conf 原有内容）===
client.client_id=kv-test-aicpu-client-0
wait_timeout_ms=30000
view.config_path=./kv_semantics/kv_test/kv_view_aicpu.conf
client.offset_alignment=512
inference.engine=vllm_ascend                     # 可选：vllm_ascend / sglang / generic
# 若 SGLang 开启预热对象读写且关闭 Mooncake 内存池，按需补充预热 namespace：
# client.namespace_value_sizes=default:4096

transport.asu_ids=1
transport.provider_type=AICPU
transport.aicpu_hcomm_protocol=ubg
transport.device_id=0
asu_info.1=local.comm_id=eid:ffeeddccbbaa99887766554433221100,port=19001

# =====================================================================
# 公共模型配置（model.*，vLLM-Ascend 与 SGLang 通用）
# =====================================================================
model.name=glm-5.2                               # 白名单：glm-5.2 / glm-5.3 / deepseek-v4.1-flash
model.base_kvns=tenant-a                         # 基础 namespace（即 Mooncake tenant_id）
model.block_size=128                             # vLLM-Ascend DSA 为 128 的倍数；SGLang CUDA DSA 严格 64、DSV4.1 严格 256
model.kv_dtype=c8                                # vLLM-Ascend 支持 c8/int8/bf16/turboquant_4bit_nc；SGLang GLM 支持 fp8_e4m3/bf16，DSV4.1 须显式填 v4/v41/v41_new/v41_fp8/v41_fp8_new/v41_fp4/v41_fp4_new/uniform_fp8
# model.indexer_dtype=                           # 留空按引擎与主KV默认：vLLM-Ascend 量化主KV默认 int8、BF16/FP16 跟随主KV；SGLang GLM 仅支持 fp8_e4m3，DSV4.1 仅支持 fp4
# model.pp_size=1                                # 默认 1（单 stage）
# model.pp_layer_counts=                         # 默认空：PP>1 时 vLLM 从倒数第二段往前补余数（如 19,20,20,19）、SGLang 余数后置（如 19,19,20,20）；自定义时显式填写
# model.tp_size=1                                # 默认 1（MLA/DSA 不受 TP 影响；GQA 按实际 TP 填写如 8）

# =====================================================================
# vLLM-Ascend 专属配置（仅 inference.engine=vllm_ascend 时生效）
# =====================================================================
# model.vllm.use_layerwise=true                  # 默认 true（逐层）；全量模式（含 DSV4.1）填 false
# model.vllm.hardware_profile=a2_a3              # 仅 DSV4.1 生效，默认 a2_a3（A5 填 a5）
# model.vllm.mtp_layers=0                        # 默认 0（投机推理层数：GLM-5.2/5.3 填 1，DSV4.1 DSpark 填 3）
# model.vllm.layerwise_max_transfer_bytes=0      # 默认 0（不按字节上限拆段，仅 layerwise 生效）

# =====================================================================
# SGLang 专属配置（仅 inference.engine=sglang 时生效）
# =====================================================================
# model.sglang.use_direct_linker=true            # 默认 true（首版仅支持 Direct Linker 路径）
# model.sglang.attn_backend=flashmla             # 默认 flashmla（656 B/tok）；TRTLLM/prims_ts/tilelang 为 576 B/tok
# model.sglang.draft_mode=none                   # 默认 none（关闭投机推理）；packed MTP 填 packed_mtp
# model.sglang.draft_layers=0                    # 默认 0；GLM-5.2/5.3 填 1，DSV4.1 DSpark 填 3
# model.sglang.draft_kv_dtype=                   # 默认空（跟随 model.kv_dtype）；异构如 bf16 时显式填写
# model.sglang.swa_bounded_replay=false          # 默认 false（DSV4.1 开启 --enable-encoder-swa-bounded-replay 时填 true）
```

离线脚本调用与输出（统一读取 `kv_test_aicpu.conf`，`stdout` 仅输出 `ns:value_size`，诊断与报错输出至 `stderr`）：

```bash
# 当 kv_test_aicpu.conf 配置为 GLM-5.2 + vLLM-Ascend（model.vllm.use_layerwise=true）
$ ./cal_ns_sizes.sh --config ./kv_semantics/kv_test/kv_test_aicpu.conf
tenant-a:6904320

# 当 kv_test_aicpu.conf 切换 model.vllm.use_layerwise=false（全量，ChunkPoolKey 携带 @group:0@pp_rank:0）
$ ./cal_ns_sizes.sh --config ./kv_semantics/kv_test/kv_test_aicpu.conf
tenant-a_group0_pp0:6904320

# 当 kv_test_aicpu.conf 配置为 GLM-5.2 + SGLang（model.sglang.use_direct_linker=true）
$ ./cal_ns_sizes.sh --config ./kv_semantics/kv_test/kv_test_aicpu.conf
tenant-a_k_pp0:3274752
tenant-a_indexer_pp0:678656
tenant-a:4096
```

---

### 4.5 服务初始化与热路径 O(1) 偏移转换

```cpp
struct OffsetMapEntry {
    std::uint32_t asuOffset{0};      // 512 B 对齐后的 ASU 偏移起点
    std::uint32_t expectedLength{0}; // 该 slice 的预期原始字节长度（热路径精确校验）
};

struct NamespaceOffsetMap {
    std::string namespaceName;       // 最终 namespace 名（复用 FormatNamespaceName）
    std::uint32_t gnsid{0};          // HashNamespace(namespaceName)
    std::size_t rawTotalBytes{0};    // 未对齐原始总字节数
    std::size_t valueSizeBytes{0};   // 对齐后 ASU 对象总大小（最后一个 slice 不补 512 B）
    bool isIdentity{false};          // 所有 slice 天然对齐时为 true（仅省去 offset 改写，仍保留表做校验）
    // 全量记录该对象全部 slice：rawOffset -> {asuOffset, expectedLength}，O(1) 查找
    std::unordered_map<std::uint32_t, OffsetMapEntry> offsetMap;
};
```

1. **初始化阶段（`KvClientImpl::Init`）**：若 `config.modelConfig.Enabled()` 为 `true`，仅需一行调用 `InitModelOffsetMaps(config, valueSizesByGnsid_, offsetMaps)`（内部统一完成三层建表、与 `client.namespace_value_sizes` 同名一致校验及 SGLang `baseKvns:4096` 预热透传注册），随后通过 `taskManager_.ConfigureOffsets(config, valueSizesByGnsid_, std::move(offsetMaps))` 将映射表移交 `ClientTaskManager` 持有（`KvClientImpl` 无需额外成员变量）。
2. **热路径转换（`OffsetMapAligner::AlignEntry`）**：`ClientTaskManager::AlignOffsets()` 仅通过数行胶水调用 `src/layout/kv_offset_map.cc` 内的 `OffsetMapAligner`：
   - **统一严格校验**：首版约定 Mooncake 均按完整 slice 提交，无论 `isIdentity` 为 `true` 或 `false`，统一查 `offsetMap` 校验 `rawOffset` 命中且 **`length == expectedLength`**；`isIdentity == true` 仅省去 `entry.offset` 改写，确保直通与非直通 namespace 校验口径完全一致（若未来存在部分 slice 读接口，再按接口约定单独放宽）。
   - **非模型预热 namespace 透传**：若 `entry.key.gnsid` 未命中 `offsetMaps_`，但命中了手动配置的 `client.namespace_value_sizes` 且为单对象首片（`entry.offset == 0 && length <= valueSize`），允许原样透传，避免拦截 SGLang `default:4096` 等预热读写。

```cpp
Status ClientTaskManager::AlignWithOffsetMap(std::vector<ResolvedKVBuffer>& entries) const
{
    std::uint32_t lastGnsid = 0;
    const NamespaceOffsetMap* activeMap = nullptr;
    std::size_t passthroughLimit = 0;

    for (auto& entry : entries) {
        // 批内缓存当前 gnsid，同 namespace 连续 entry 免查外层哈希表
        if (entry.key.gnsid != lastGnsid || (activeMap == nullptr && passthroughLimit == 0)) {
            lastGnsid = entry.key.gnsid;
            activeMap = nullptr;
            passthroughLimit = 0;
            if (const auto nsIt = offsetMaps_->find(lastGnsid); nsIt != offsetMaps_->end()) {
                activeMap = &nsIt->second;
            } else if (valueSizes_ != nullptr) {
                if (const auto szIt = valueSizes_->find(lastGnsid); szIt != valueSizes_->end()) {
                    passthroughLimit = szIt->second; // 如 SGLang 手动配置的预热对象 default:4096
                }
            }
        }

        const auto length = entry.buffer.region.size;
        if (activeMap == nullptr) {
            if (passthroughLimit > 0 && entry.offset == 0 && length > 0 && length <= passthroughLimit) {
                continue;
            }
            return Status::Error(StatusCode::INVALID_ARGUMENT,
                                 "offset map not configured for gnsid=" + std::to_string(lastGnsid));
        }

        // O(1) 全量查表 + 统一精确长度校验（含 isIdentity namespace）
        const auto offIt = activeMap->offsetMap.find(entry.offset);
        if (offIt == activeMap->offsetMap.end()) {
            return Status::Error(StatusCode::INVALID_ARGUMENT,
                                 "raw offset not found in offset map: offset=" +
                                     std::to_string(entry.offset));
        }
        if (length != offIt->second.expectedLength) {
            return Status::Error(StatusCode::INVALID_ARGUMENT,
                                 "slice length mismatch with offset map");
        }
        if (!activeMap->isIdentity) {
            entry.offset = offIt->second.asuOffset;
        }
    }
    return Status::OK();
}
```

---

### 4.6 分阶段实施与端到端校验路线

1. **阶段 1（GLM-5.2 双路径闭环）**：跑通 `libkv_layout.so`、`cal_ns_sizes.sh`、`KvClientImpl::Init()` 与 `AlignWithOffsetMap()`，覆盖 GLM-5.2 的 vLLM-Ascend 与 SGLang Direct Linker 两条已分析路径。
2. **阶段 2（GLM-5.3 规格复用验证）**：仅在 `config/model-configs.json` 中增加 GLM-5.3 的一条精简规格数据，验证不新增展开函数即可跑通。
3. **阶段 3（DeepSeek-V4.1-Flash 双引擎展开验证）**：同时覆盖两条已核对路径——SGLang Direct Linker（`ExpandSglangDsv4`，按真实 `PoolName` 展开 `deepseek_v4_c1`/`c2`、强制 FP4 Indexer 与 40 层 SWA/DSpark）与 vLLM-Ascend 全量模式（`ExpandVllmDsv4`，精确展开 `group0` 字典序 slice、跳过非 cacheable `group1`、展开 10 个 SWA 组并区分 `a2_a3` / `a5` 及 L20 `k_cache_folded`），同时保持层 1 `supports_layerwise=false` 拦截 vLLM-Ascend 逐层模式。
4. **端到端验收标准**：`value_size` 一致仅能证明对象总长正确，无法确认中间每片偏移无误。每个已支持组合均须在真实推理引擎中抓取 Mooncake 请求序列的 **`(最终 namespace, dst_offset, length)`** 三元组，与 `BuildOffsetMaps()` 产出逐片比对，确保 100% 命中且 `length == expectedLength`。

## 5. 边界条件与待验证项

- **异常游标回收（仅方案一）**：vLLM-Ascend 逐层写入若中途失败或会话被撤销、未能推进到对象末尾，需在 `WorkerLoop()` 中为游标表增加超时清理或新请求重入（`raw_offset == 0` 时重置游标）机制，防止游标泄漏或污染后续重试。
- **SGLang 等长假设实测核验**：当前 GLM-5.2、GLM-5.3 与 DeepSeek-V4.1-Flash 在 SGLang Direct Linker 无 draft 路径下的等长结论基于 `v0.5.23` 源码推导，需在真实写请求中抓取 `sizes` 数组做端到端核对。
- **受限配置范围**：启用 draft 模型（`model.vllm.mtp_layers` / `model.sglang.draft_mode`）或显式配置非零 `model.vllm.layerwise_max_transfer_bytes` 会改变 slice 切分边界，须确保配置与运行时实际拆分一致；`vllm-ascend v0.30.0` 下 DeepSeek-V4.1-Flash 须配置 `model.vllm.use_layerwise=false`、`model.pp_size=1` 并按实际 NPU 档位设置 `model.vllm.hardware_profile`（`a2_a3` / `a5`）；`sglang v0.5.23` 下若启用 `--enable-encoder-swa-bounded-replay` 须同步设置 `model.sglang.swa_bounded_replay=true`。

---

## 6. 分批合入与演进规划

模型驱动的 512 B 偏移映射方案涵盖规格加载、核心映射引擎、客户端热路径集成、多架构展开器及离线工具链，整体代码增量约 **4.4k 行**。为降低评审复杂度并保证主干持续可编译、可发布，合入过程拆分为 **5 个内聚、规模受控（单批 ≤ 1,000 行）的递进 PR**，并在每一阶段强制执行「零现有功能影响」原则。

### 6.1 渐进合入与零影响保障原则

> [!important] 核心原则：任意单批合入后主干行为零回归
> 每一个 PR 必须是独立可编译、独立过单测的完整内聚单元，且合入后对未开启 `model.*` 配置的现有 KVClient / Mooncake / `kv-test` 链路不产生任何行为变更或性能回退。

具体通过以下四项工程约束落地：

1. **目录与编译物理隔离（PR 1 ~ PR 2）**：基础设施与映射引擎全部收口在 `kv_semantics/src/layout/` 独立共享库 `kv_layout` 下，前两批完全不修改 `src/client/` 的任何源码，从物理层面确保零运行时侵入。
2. **显式开关与默认关闭（PR 3 起）**：客户端接入后，模型驱动偏移映射严格以 `model.name` 非空（`KvModelConfig::Enabled()`）作为唯一启用条件。未配置 `model.name` 时，`KvClientImpl::Init()` 跳过 `InitModelOffsetMaps()`，`ClientTaskManager::AlignOffsets()` 保持既有逻辑（原 512 B 对齐或透传路径完全不变），已有生产配置与测试集无需任何改造。
3. **白名单与实现同步演进**：`config/model-configs.json` 中的模型条目及其专属配置字段（`KvModelConfig` / `VllmModelOptions` / `SglangModelOptions`）随对应架构展开器 PR 同步合入，不提前暴露未实现的模型白名单，也不引入无消费者消费的冗余配置字段。
4. **单向依赖与单测门禁**：5 个 PR 严格按「基础设施 → 核心映射引擎 → 客户端接入 + 首个模型族 → 扩展模型族 → 新架构 + 工具链/文档闭环」的单向依赖顺序合入；每个 PR 均须通过 `-Wall -Werror` 编译、既有全量单测以及本批新增单测。

```text
[前置基础：client.offset_alignment & inference.engine]
  │
  ▼
PR 1：模型规格加载与命名空间基础设施（~960 行，零运行时侵入）
  │
  ▼
PR 2：OffsetMap 核心引擎与配置解析（~950 行，零运行时侵入）
  │
  ▼
PR 3：KVClient 热路径接入 + DSA 模型族 GLM-5.2/5.3（~870 行，model.name 显式开启）
  │
  ▼
PR 4：DeepSeek-V4.1-Flash 混合压缩架构 dsv4（~620 行，纯增量新 arch）
  │
  ▼
PR 5：GLM-5.3-Flash 混合 KDA+DSA 架构 + CLI 工具链与部署文档闭环（~830 行）
```

---

### 6.2 五阶段 PR 划分清单

| 批次 | 主题与内聚目标 | 预估规模 | 核心改动范围 | 零影响保障与验收门禁 |
|---|---|---:|---|---|
| **PR 1** | **模型规格加载与命名空间基础设施** | **~960 行** | `include/kv_types.h`（基础配置结构）、`src/layout/model_spec_loader.{h,cc}`（内置 JSON 解析、顶层 `arch` 与 `engines` 正交能力校验、固定路径定位）、`src/layout/namespace_utils.{h,cc}`（`HashNamespace` / `FormatNamespaceName`）、`src/CMakeLists.txt`（新增 `kv_layout` 最小目标）、Loader/Namespace 单测 | 不修改 `src/client/`，零运行时影响；`libkv_layout.so` 零 CANN/CUDA/HCOMM 依赖独立编过；白名单校验、能力矩阵拦截、非法字段拒绝单测全通过 |
| **PR 2** | **OffsetMap 核心映射引擎与配置解析** | **~950 行** | `src/layout/kv_offset_map.h`、`src/layout/kv_offset_map.cc` 核心部分（`BuildOffsetMaps`、`uint64_t` 累加防溢出、24-bit 协议单片上限与 32-bit 偏移校验、`gnsid` 冲突校验、`OffsetMapAligner` 热路径 O(1) 查表与预热透传、`TryParseModelConfigKey` / `ValidateParsedModelConfig` / `ParseNamespaceValueSizes` / `InitModelOffsetMaps` 调度框架）、核心/配置/热路径单测 | 仍不修改 `src/client/`，零运行时影响；通过构造 `NamespaceSlicePlan` 覆盖乱序查表、严格 `length == expectedLength` 校验、`isIdentity` 边界校验、24-bit 上限拦截、引擎前缀隔离与预热 `4096` 透传 |
| **PR 3** | **KVClient 热路径接入与 DSA 模型族（GLM-5.2 / GLM-5.3）** | **~870 行** | `src/client/{kv_client_impl.cc,task/task_manager.{h,cc},utils/config_utils.cc,key_resolver.{h,cc}}`（~80 行薄接入，复用 `namespace_utils` 并兼容 SGLang Direct Linker Pool Key）、DSA 展开器（`ExpandVllmDsa` + `ExpandSglangDsa`）、`config/model-configs.json`（合入 `glm-5.2` / `glm-5.3`）、DSA 双引擎与 `SglangKeyResolver` 单测 | 仅 `model.name` 非空时激活映射表，未配置时走旧路径且既有全量单测零回归；客户端接线同时提供首个完整可用模型族，覆盖 vLLM-Ascend（layerwise / bulk / C8 / BF16 / TQ4 / MTP / PP）与 SGLang（CUDA 64-token 页 / FlashMLA / TRTLLM / FP8 Indexer / packed MTP） |
| **PR 4** | **DeepSeek-V4.1-Flash 混合压缩架构（`dsv4`）** | **~620 行** | `kv_types.h` 与配置解析补充 DSV4 选项（`hardware_profile`、`swa_bounded_replay`）、`config/model-configs.json` 追加 `deepseek-v4.1-flash`、`ExpandVllmDsv4`（bulk `pp_size=1`、`group0` 字典序展开、跳过 `group1`、10 组 SWA + 可选 DSpark、`a2_a3`/`a5` 区分）与 `ExpandSglangDsv4`（CUDA 256-token 页、`c1`/`c2`/`indexer`/`swa` 池、显式 `KVLayout × attn_backend` 矩阵校验）、DSV4.1 单测 | 纯增量扩展 `arch = "dsv4"` 分支，不触碰 DSA 路径与非模型路径；合法组合精确对齐，非法组合（如 `trtllm + v41_fp4`、裸 `fp8 + flashmla`、vLLM `use_layerwise=true`）在初始化阶段拦截 |
| **PR 5** | **GLM-5.3-Flash 混合 KDA+DSA 架构与工具链/文档闭环** | **~830 行** | **架构扩展（~540 行）**：`kv_types.h` 与配置解析补充 `mamba_cache_dtype`、`num_speculative_tokens`，`config/model-configs.json` 追加 `glm-5.3-flash`，新增 `ExpandVllmHybridKdaDsa`（`group0` DSA + 跳过 `group1` + `group2..4` KDA、FP32 `conv_state`、MTP 物理层与 `num_speculative_tokens` 卷积宽度解耦、A5 `fp8` 守卫、拒绝 `fp8_e4m3` 与 `turboquant_4bit_nc`）及单测；<br>**工具链与文档（~290 行）**：`src/layout/tools/kv_ns_size_cli.cc`（与 `InitModelOffsetMaps` 复用合并与冲突校验）、`scripts/cal_ns_sizes.sh`、`kv_test/kv_test_aicpu.conf` 示例、`src/CMakeLists.txt`（CLI 与 `libkv_layout.so` / `model-configs.json` 安装规则）、中英文 `mooncake-deployment.md` | 新架构仅作用于 `arch = "hybrid_kda_dsa"`；CLI、脚本、安装规则与文档不改动服务运行态逻辑；验证全部 4 模型下 `cal_ns_sizes.sh` 与 `InitModelOffsetMaps` 结果完全一致，跨机打包清单覆盖全部新增动态库与规格文件 |

---

### 6.3 模块解耦与每批合并检查项

1. **展开器按架构拆分为独立编译单元**：在 `kv_semantics/src/layout/` 下可将不同架构的展开器按独立源文件组织（如 `expand_dsa.cc`、`expand_dsv4.cc`、`expand_hybrid_kda.cc`），均编入同一个 `kv_layout` 共享库并由 `kv_offset_map.cc` 统一按 `(InferenceEngine, arch)` 分发。这样 PR 3、PR 4、PR 5 及后续新架构扩展基本以新增文件为主，避免多批次在同一大型源文件上产生合并冲突。
2. **每批通用合入门禁**：
   - **构建校验**：GCC `-Wall -Werror` 零告警编译通过，确认不引入额外系统库或硬件 SDK 耦合；
   - **兼容回归**：既有全量单元测试（`kv.test`）100% 通过，且默认无 `model.*` 配置下运行路径无变化；
   - **端到端核对（PR 3 ~ PR 5）**：涉及模型展开的批次，需结合对应引擎的真实布局或实机 `vllm-ascend -> Mooncake ExternalStoreBackend=kvclient -> KVClient -> FakeBackend` 链路核对 `(namespace, rawOffset, length)` 逐片命中与冷重启读回，确保离线计算、运行时映射与实机传输三端一致。




---

## 7. KVClient 512B 对齐与 SWA 合并调用关系

以下按 [PR #1980](https://github.com/ModelEngine-Group/unified-cache-management/pull/1980) 和 [PR #2026](https://github.com/ModelEngine-Group/unified-cache-management/pull/2026) 的代码整理。**初始化时计算布局并建表，在线请求按表转换偏移，离线工具复用同一套布局和容量计算。** 调用树中同级函数从上到下执行，标有模型或引擎名称的分支按配置选择。

### 7.1 初始化：从配置文件到三张表

入口在 `src/client/kv_client_impl.cc`，初始化流程在 `src/common/layout/kv_offset_map.cc`。本章文件路径均相对于 `kv_semantics/`。

```text
KvClientImpl::Init()                          初始化客户端
├── InitModelLayout()                         初始化模型布局和查询长度
│   ├── BuildModelConfigFromAttrs()           将 model.* 解析为 KvModelConfig
│   │   ├── ParseModelConfigField()           解析单个配置项并转换类型
│   │   └── ValidateModelConfig()             检查必填项和基础参数
│   ├── ResolveModelSpec()                    查找内置模型规格并校验配置
│   ├── BuildSwaNamespaceRemaps()             记录 SWA 源组在共享对象中的位置
│   ├── ComputeKvOffsetMaps()                 为各物理 Namespace 生成偏移表
│   │   ├── ComputeModelLayout()             展开有序的 Slice 长度列表
│   │   └── BuildOffsetMaps()                将逻辑偏移与物理偏移配对
│   │       ├── HashNamespace()              将 Namespace 名称转换为 gnsid
│   │       └── ComputeNamespaceSize()       计算物理容量和各 Slice 的起点
│   └── 填充 valueSizesByGnsid_               记录各 Namespace 和源组的逻辑长度
└── CreateDefaultKeyResolver()                按推理引擎创建 Key 解析器
```

上图展示 `client.enable_offset_mapping=true` 的路径。关闭时，`InitModelLayout()` 使用 `client.namespace_value_sizes` 中手工配置的容量，跳过模型解析、SWA 合并和对齐建表，读写沿用调用方传入的偏移。

| 初始化产物 | 查找条件 | 运行时用途 |
|---|---|---|
| `namespaceRemapper_` | 源组 gnsid | 找到目标 gnsid、组内数据在目标对象中的逻辑起点和源组长度 |
| `offsetMaps_` | 目标 gnsid + 逻辑偏移 | 找到 `asuOffset` 和 `expectedLength`，用于读写校验和偏移转换 |
| `valueSizesByGnsid_` | 重映射前的 gnsid | 向 Query 调用方返回对应的逻辑长度 |

### 7.2 ResolveModelSpec()：确定模型规格和支持范围

文件为 `src/common/layout/model_spec.cc`。`KvModelConfig` 描述本次部署的参数，例如 Block Size、缓存类型、PP 和 MTP 层数。`ModelGeometrySpec` 描述模型固有的层数、维度、源层分布和引擎能力。`ResolveModelSpec()` 根据模型名取出后者，检查前者能否与其配合使用。

```text
ResolveModelSpec(engine, modelConfig, outSpec)
├── GetModelSpec()                            按模型名选取内置规格
│   ├── BuildGlmDsaSpec()                     GLM-5.2 / 5.3 的 DSA 维度和 Indexer 层
│   ├── BuildGlmFlashSpec()                   GLM-5.3-Flash 的 KDA、DSA 和层分布
│   └── BuildDeepseekV41FlashSpec()           DeepSeek 的 KV 源层、压缩比和候选源层
├── ValidateEngineSupport()                   检查 Layerwise、Direct Linker 和 dtype 要求
├── ValidatePipeline()                        检查 PP 支持范围、分段数和总层数
└── ValidateModelOptions()                    检查 MTP 层数，再按引擎校验
    ├── ValidateVllmOptions()                 校验设备、Block 对齐及模型缓存选项
    └── ValidateSglangOptions()               校验缓存类型、布局及注意力后端
```

例如，vLLM-Ascend 的 DeepSeek-V4.1-Flash 配置若开启 `use_layerwise`，会在 `ValidateEngineSupport()` 返回不支持。全部校验通过后，`outSpec` 指向内置规格，供 SWA 映射和模型布局计算共同使用。

### 7.3 布局计算：从模型规格到 512B 物理偏移

#### 按引擎和模型展开 Slice

文件为 `src/common/layout/model_layout.cc`。`ComputeModelLayout()` 输出一组 `NamespaceSlicePlan`，每项包含 `namespaceName` 和按实际传输顺序排列的 `sliceLengths`。

```text
ComputeModelLayout()
├── ExpandVllmLayout()                        分派 vLLM-Ascend 布局
│   ├── ExpandVllmDsa()                       GLM-5.2 / 5.3 主 KV 与混合精度 Indexer
│   ├── ExpandVllmHybridKdaDsa()              GLM-5.3-Flash 的 DSA、KDA 和 Indexer
│   └── ExpandVllmDsv4()                      DeepSeek 的 Long KV、Indexer 和合并后 SWA
└── ExpandSglangLayout()                      分派 SGLang 布局并追加共享预热对象
    ├── ExpandSglangDsa()                     展开 GLM-5.2 / 5.3 的缓存池
    └── ExpandSglangDsv4()                    按压缩比展开 DeepSeek 的 KV、Indexer 和 SWA 池
        └── ComputeSglangDsv4PageBytes()      按后端、布局和槽位数计算页大小
```

#### 把逻辑偏移映射到物理偏移

`ComputeNamespaceSize()` 校验 Slice 长度和协议上限，将每个 Slice 的起点对齐到 512B，最后一片尾部不补齐。`BuildOffsetMaps()` 同时累加原始长度，将每个原始起点映射到 `OffsetMapEntry{asuOffset, expectedLength}`。

| Slice | 长度（B） | 原始起点（B） | ASU 起点（B） |
|---|---:|---:|---:|
| Main KV | 83,968 | 0 | 0 |
| Indexer K | 16,384 | 83,968 | 83,968 |
| Indexer Scale | 256 | 100,352 | 100,352 |
| 下一层 Main KV | 83,968 | 100,608 | 100,864 |

上例中，Scale 后需要补 256B。若对象仅含这四片，Query 返回的逻辑长度 `logicalSizeBytes` 为 184,576 B，ASU 需要的物理容量 `valueSizeBytes` 为 184,832 B。

### 7.4 在线请求：先合并 SWA，再转换偏移

#### Store / Load

```text
StoreAsync() / LoadAsync()
└── KvClientImpl::SubmitAsync(vector<KVBuffer>)
    ├── KeyResolver::Resolve()                解析引擎 Key，得到源 gnsid 和 Block Key
    │   └── ParseEngineKey()                  按引擎规则拆解字符串 Key
    ├── NamespaceRemapper::RemapGnsidAndOffset()
    │                                         校验源组边界，切换 gnsid 并加上组起点
    ├── OffsetMapAligner::AlignEntry()        校验 Slice 起点和长度，替换为 ASU 偏移
    └── taskManager_.Submit()                 登记任务，随后入队
        ↓
    KvClientImpl::WorkerLoop()                取出任务并交给后续路由和传输流程
        ↓
    ASU
```

以 vLLM-Ascend、DeepSeek-V4.1-Flash、A2、Block Size 128、无 MTP 为例。`BuildSwaNamespaceRemaps()` 将 Group 2～11 映射到同一个 `tenant-a_swa_pp0` 对象。每组 4 层，每层 131,072 B，因此 Group 3 从第二段开始。

```text
输入                   tenant-a_group3_pp0，组内 offset = 0
RemapGnsidAndOffset()  tenant-a_swa_pp0，逻辑 offset = 0 + 524288
AlignEntry()           tenant-a_swa_pp0，物理 offset = 524288
```

这里的 SWA Slice 已满足 512B 对齐，所以最后一步只校验，偏移值保持不变。没有源组映射时，`RemapGnsidAndOffset()` 保留原 gnsid 和偏移。

#### Query / Delete

```text
QueryAsync() / DeleteAsync()
└── KvClientImpl::SubmitAsync(vector<CacheKey>)
    ├── KeyResolver::Resolve()                解析源 gnsid 和 Block Key
    ├── valueSizesByGnsid_.find()             仅 Query，先取源组逻辑长度
    ├── NamespaceRemapper::RemapGnsids()      将源组切换到共享对象的 gnsid
    └── taskManager_.Submit()                 登记任务，随后入队
```

Query 和 Delete 都不传 Slice 偏移，因此跳过 `AlignEntry()`。上例中 Query 查询共享对象的存在性，向 Group 3 返回的长度是 **524,288 B**，整个 SWA 对象的物理容量是 **5,242,880 B**。

### 7.5 离线工具：计算 ASU Namespace 容量

入口为 `tools/kv_ns_size_cli.cc`。执行 `kv_ns_size_tool --config kv_test_aicpu.conf` 时，工具直接复用布局和容量计算函数，无需初始化客户端或连接 ASU。

```text
main()
├── LoadToolConfig()                          读取 inference.engine 和 model.*
├── CollectNamespaceSizes()                   按布局顺序收集各 Namespace 的物理容量
│   ├── BuildModelConfigFromAttrs()           解析部署配置
│   ├── ResolveModelSpec()                    获取并校验内置模型规格
│   ├── ComputeModelLayout()                  生成物理 Namespace 的 Slice 列表
│   ├── HashNamespace()                       检查重复名称及 gnsid 冲突
│   └── ComputeNamespaceSize()                只取物理容量，省去逐片偏移表
└── 输出 namespace:value_size                 每行一个 Namespace，单位为字节
```

`ExpandVllmDsv4()` 已经生成合并后的 SWA 布局，因此 CLI 直接输出 `tenant-a_swa_pp0` 的总容量。只有在线请求需要把源 Group 定位到共享对象内的具体位置。
