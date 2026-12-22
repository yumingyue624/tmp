> [!important] 核心结论
> 在调度器、Prefix Caching（block hash）、Mooncake 和 ASU 眼里，**1 个逻辑 Block（等价于 SGLang 的 1 个 Page）永远对应 1 个 Key**。
>
> **Kernel Block** 只是底层注意力算子计算时的内部物理小块；当 `block_size > kernel_block_size` 时，1 个逻辑 Block 在底层由连续的 `scale = block_size / kernel_block_size` 个 Kernel Block 组成。

## 1. 两层概念对照

| 视角 | 概念 | 负责什么 | GLM-5.3-Flash 950DT 示例 |
|---|---|---|---|
| **逻辑层（对外）** | **Block**（vLLM） / **Page**（SGLang） | 显存调度、前缀缓存算 `block_hash`、Mooncake / KVClient / ASU 的 **1 个 Key（对象）** | `1` 个 Block = `1152` tokens |
| **算子层（对内）** | **Kernel Block** | 仅用于喂给底层 NPU/GPU 注意力算子（算子写死了固定步长，调算子时把 `block_id = b` 展开为 `scale*b .. scale*b + scale - 1`） | `9` 个 Kernel Block，每个 `128` tokens（`scale = 9`） |

## 2. 为什么逻辑 Block 会比 Kernel Block 大？

典型原因是**混合架构的物理块复用**（如 GLM-5.3-Flash）：
- 底层昇腾 SFA 算子固定只支持 `kernel_block_size = 128`；
- 全注意力主 KV 和 KDA 线性层共用同一批物理大块，1 份 KDA 状态（`573,440 B`）比 128 token 的主 KV（`67,584 B`）大得多；
- 因此调度器自动把 1 个逻辑 Block 拉大到 `1152` tokens（`9 × 128`），保证 1 块主 KV（`608,256 B`）能覆盖 1 份 KDA 状态。

> SGLang 也有类似机制：DeepSeek-V4.1-Flash 对外逻辑 `1 Page = 256` tokens（1 个 Mooncake Key），但底层 DeepGEMM Indexer 算子只认 `128`（SM100）或 `64`（SM90）token 的物理小页，内部按 2 或 4 个小页组织。

## 3. 对 KVClient / ASU 传输切片的影响

`pool_worker` 在写这 **1 个 Key** 时，按这 `scale` 个 Kernel Block 在 HBM 中是否地址连续决定是否合并：
- **地址连续（`stride == 单小块大小`）→ 合并为 1 整片 Slice**：例如主 KV 9 个 `67,584 B` 小块首尾紧挨，直接发 **1 片 `608,256 B`**（BF16 Indexer 同理）。
- **地址不连续（页内交错有间隔）→ 按 Kernel Block 拆片**：例如 FP8 Indexer 每页按 `[4,096 B K | 128 B Scale | 896 B 余量]` 交错排布，K0 与 K1 不连续，被迫拆成 **9 片 `4,096 B` K + 9 片 `128 B` Scale**（每片 Scale 需补 384 B 对齐 512 B）。
  - **为什么 FP8 Indexer 不能像主 KV 一样把 9 块 K 连续拼在一起？** 因为 NPU 算子按常数步长寻址（`addr = base + i × stride[0]`）。FP8 Indexer 把 K 和 Scale 拆成了两个张量，如果一个 block 内先放 9 块 K 再放 9 块 Scale，会导致组内 `K0→K1` 跳 `4,096 B`、跨 block `K8→K9` 跳 `13,312 B`，无法用统一常数 `stride[0]` 表达；因此只能把 `[K | Scale | 余量]` 交错塞进每个 Kernel Block，保持全局恒定 `stride[0] = 5,120 B`。主 KV（C8 packed）把 scale 打包在单张量内且无块尾余量，所以可以连续合并为 1 整片。
