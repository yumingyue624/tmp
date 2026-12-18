---
tags:
  - KV-Cache
  - 稀疏注意力
  - Prefill
aliases:
  - HiSparse
  - DSA Top-K
  - Prefill 执行顺序
  - forward step
  - req_to_token
  - token_to_kv_pool
description: 梳理 DSA、HiSparse 与 forward step 的核心定义，解释动态选择 Top-K 的双维度原因，以及 Prefill 为何采用 Chunked Prefill 而非整段一次性逐层计算。
created: 2026-12-10
---

> [!abstract] 一句话结论
> 1. **分工**：**DSA** 是算法层机制（决定只算哪 Top-K 个 token），**HiSparse** 是系统层存储优化（用 GPU+CPU 分层缓存承接 Top-K 访存），**forward step** 是推理引擎的最小执行节拍。
> 2. **Top-K 每轮都变**：不是历史 token 变了，而是发起查询的 **Query 变了**——在 **Decode Step** 和 **Layer** 两个维度都会重新选 Top-K。
> 3. **Prefill 计算顺序**：**宏观按 Chunk**（单块走完全部层再换下一块），**Chunk 内部逐层走**（块内全部 token 走完第 $l$ 层再走第 $l+1$ 层）。

关联笔记：[[GQA、MLA 与 DSA]]、[[Chunked Prefill 与 max-num-batched-tokens]]

---

## 一、核心术语与命名含义

### 1. DSA 与 HiSparse

| 名称 | 全称 | 所在层面 | 核心含义 |
| :--- | :--- | :---: | :--- |
| **DSA** | **D**eepSeek **S**parse **A**ttention | 模型算法层 | DeepSeek 提出的稀疏注意力（MLA + Lightning Indexer），通过打分只对 Top-K 历史 token 算注意力，降低长上下文计算复杂度。 |
| **HiSparse** | **Hi**erarchical **Sparse** | 推理系统层 | SGLang 提出的分层稀疏 KV 管理方案：**Hi（分层存储）**将 KV 拆为 GPU HBM 热缓存 + CPU 内存全量存储；**Sparse（面向稀疏）**按 Indexer 选出的 Top-K 查 GPU 缓存，未命中时从 CPU 按需搬运。 |

### 2. forward step

**定义**：推理引擎的**最小执行节拍**——调度器打包当前一批待处理 token，送入 GPU 完整执行一遍所有模型层（Layer 0 → Layer L），更新 KV Cache 并产出本轮结果。

- **命名由来**：推理阶段无需反向传播，只需做前向计算（**forward**）；引擎通过调度循环逐步推进生成与预填充，每次循环即一步（**step**）。
- **适用阶段**：**并非 Decode 专属，Prefill 与 Decode 均有，且常混合在同一次 step 中执行**：
  - **普通 Prefill**：整段 Prompt 跑 1 次 forward step。
  - **Chunked Prefill**：长 Prompt 切为 $m$ 个 Chunk，需跑 $m$ 次 forward step。
  - **Decode**：每生成 1 个新 token 跑 1 次 forward step。
  - **混合批处理（常态）**：vLLM / SGLang 开启 Continuous Batching + Chunked Prefill 后，同一次 forward step 可将多个请求的 Decode token 与某个请求的 Prefill Chunk 拼成同一批次，一起过一遍模型。

---

## 二、为什么 DSA / HiSparse 每一轮选出的 Top-K 不同？

以 HiSparse 为例，Top-K 可以直接理解为：**==“第 $l$ 层、位置 $t$ 的 query，要读哪些位置的 KV”==**。

语境中的“每一轮”通常指 **Decode 的每一步（位置 $t$ / Step）**；实际执行时，**位置 $t$（Step）× 第 $l$ 层（Layer）** 两个维度都会独立触发一次 Top-K 选择：

| 维度 | 为什么 Top-K 会变 | 直观理解 |
| :--- | :--- | :--- |
| **Step 维度**<br>（Decode 每一步） | 发起检索的主角变了：每生成一个新 token，当前 Query $q_t$ 换了，Indexer 与历史 Key 打分的排序自然不同。 | 第 $t$ 步问“武器是什么”，命中前文装备段；第 $t+1$ 步问“去了哪里”，命中前文地点段。 |
| **Layer 维度**<br>（模型每一层） | ① 各层有独立的权重和 Indexer，关注粒度不同；<br>② 隐状态经每层 Attention+FFN 持续更新，形成**多跳检索**。 | 浅层看局部语法，深层看远距离逻辑；第 $l$ 层查出“作者是 A”，第 $l+1$ 层带着 A 再去查“A 的出生地”。 |

### HiSparse 的设计动机

- **痛点（省了算力，没省显存）**：DSA 每步只算 Top-K 个 token，但因每轮选中的位置动态变化，传统引擎仍须把**全量历史 KV 常驻 GPU HBM** 随时待命，长上下文下极易触达显存容量上限、限制并发。
- **依据（时间局部性）**：相邻 Decode 步选出的 Top-K 虽有变化，但**重合度很高**。
- **方案**：GPU 只为每个请求维护固定容量的热缓存（LRU 淘汰），每步每层仅把少量 ==Cache Miss token== 从 CPU 内存按需搬入——输出完全无损，单请求 HBM 占用从 $O(L_{\text{seq}})$ 降至常数级。

### 为什么 HiSparse 只用于 Decode，不在 Prefill 开启？

1. **Top-K 取并集近似全量，小缓存失效**：Decode 每次只有 1 个 Query，工作集就是 Top-K；Prefill 一次有几千个 Query token，各自选出的 Top-K **取并集**几乎覆盖全部历史 KV，固定大小的 GPU Buffer 根本兜不住，会疯狂换入换出。
2. **PCIe 带宽扛不住**：Prefill 是高吞吐计算，若每层都要经 PCIe（比 HBM 慢几十倍）把接近全量的历史 KV 从 CPU 拉回 GPU，通信会直接拖垮 TTFT。
3. **显存容量墙不在 Prefill**：P 节点跑 1~2 条长请求就能吃满算力，算完立刻释放显存（PD 分离下直接 RDMA 写进 D 节点的 CPU 内存），无需长期囤大量并发 KV；真正缺显存并发的是长驻留的 D 节点。

> [!note] 部署方式（SGLang）
> - **PD 分离（推荐）**：仅 D 节点加 `--enable-hisparse`（P 节点不开），P 算完通过 RDMA **Direct-to-Host** 直接写入 D 的 CPU 内存，D 端无全量 KV 显存峰值。
> - **PD 混布（单机可用）**：单实例直接开（需禁 `--enable-mixed-chunk`），本机 Prefill 完后通过异步 Staging DMA 备份到 CPU 再切入 Decode，但 Prefill 期间仍有全量 KV 显存峰值。

---

## 三、Prefill 是全部 token 走完一层再走下一层，还是按 Block 来？

### 1. 基本规则：必须逐层走（Layer-by-Layer）

在同一批次（或同一个 Chunk）内，一定是**全部 token 走完 Layer $l$，再一起走 Layer $l+1$**。

- **设计原因（层间数据依赖）**：第 $l+1$ 层做 Attention 时，靠后的 token 需要用到**前面所有 token 在第 $l+1$ 层的 K/V**，而这些 K/V 又必须由它们第 $l$ 层的输出算出来。因此不可能让后面的 token 脱离前面的 token 单独跑完全部层。

### 2. 现代引擎的做法：Chunked Prefill（按 Chunk 走完全部层）

现代引擎（如 vLLM、SGLang）面对长 Prompt（例如 100k tokens）时，**不会**把 100k tokens 一次性塞进一层算，而是切成多个大块（如每块 4k tokens），逐块跑完全部层：

```mermaid
flowchart LR
    C1["Chunk 1 (1~4k)"] --> L1["Layer 0 → ... → Layer L<br/>写入 Chunk 1 全层 KV"]
    L1 --> C2["Chunk 2 (4k+1~8k)"]
    C2 --> L2["Layer 0 → ... → Layer L<br/>每层复用 Chunk 1 同层 KV"]
```

- **为什么不能把整段 100k Prompt 一次性塞进一层？**
  1. **防止激活值打爆显存（OOM）**：一次性让 100k tokens 过一层，单层前向产生的中间激活值（Activation）极大，极易直接 OOM。
  2. **防止阻塞 Decode 请求**：超长 Prefill 独占算力，会把同一批次里正在生成的其他 Decode 请求长时间卡住，导致 ITL（token 间延迟）飙升。
- **为什么可以切 Chunk 而不影响精度？**
  - 依赖 Decoder-only 的 ==Causal Mask（因果掩码）==：前面的 token 永远看不到后面的 token。因此前一个 Chunk 可以完全独立地走完全部层并落盘 KV Cache，后一个 Chunk 逐层计算时直接复用前面同层的 KV 即可。

### 3. 区分三个容易混淆的“Block”

看代码或论文时，“按 block 计算”通常指以下三种不同层面的机制，避免混为一谈：

| 概念 | 所在层面 | 实际含义 | 设计目的 |
| :--- | :--- | :--- | :--- |
| **Chunked Prefill 的 Chunk** | 调度层 | 把长 Prompt 按 token 切成大块（如 4k），逐块走完全部层，块内逐层走。 | 控激活显存峰值 + 防阻塞 Decode。 |
| **FlashAttention 的 Tile/Block** | 单层算子内部 | 在**单层** Attention Kernel 内，把 Q/K/V 切成小块送进 SRAM 循环计算；本层汇总完才进下一层。 | 避免在 HBM 物化 $N \times N$ 注意力矩阵，减少访存。 |
| **PagedAttention 的 KV Block** | 显存管理层 | KV Cache 的物理分页单位（如 16/64 tokens 一页），**不是**计算调度单位。 | 像操作系统分页一样消除显存碎片。 |

---

## 四、SGLang 的两级 KV 管理与 Layer-First 布局

SGLang 用**两级结构**管理 HBM 中的 KV Cache（空闲槽位的分配与回收由 `TokenToKVPoolAllocator` 负责）：

| 组件 | 角色 | 真实数据结构 | 存的是什么 |
| :--- | :--- | :--- | :--- |
| **`req_to_token`** | 索引表（页表） | 2D `int32` Tensor：`[max_reqs + 1, max_context_len]` | 只存**整数槽位号** `slot_id`（例如 `req_to_token[3, 10] = 5082`），不含任何 KV 浮点数。 |
| **`token_to_kv_pool`** | HBM 物理显存池 | Python `list[layer_num]`，每层一个 3D HBM Tensor：`(total_slots, head_num, head_dim)` | 真正占 HBM 大头的 **KV 浮点数数据**（MLA 存 `kv_buffer`，GQA 存 `k_buffer` + `v_buffer`）。 |

- **寻址链路**：`请求 r 第 pos 个 token` ──查 `req_to_token`──▶ 拿到槽位号 `5082` ──按层去 `token_to_kv_pool` 取值 `kv_buffer[l][5082]`──▶ 取出该 token 第 $l$ 层的真实 KV 向量。
- **为什么拆成两级**：① 启动时一次性预分配 HBM 大池，消除动态申请碎片；② 所有层共用同一个 `slot_id`，`req_to_token` 只需存一份；③ 多请求共享前缀（RadixAttention）时，只需在 `req_to_token` 里指向相同的 `slot_id`，物理 KV 零拷贝复用。

### 为什么用 `kv_buffer[layer][token]`，而不是 `kv_buffer[token][layer]`？

1. **核心原因：逐层算 Attention 时，要连续读“同一层的多个 token”，而非“同一个 token 的所有层”**
   - **`kv_buffer[layer][token]`（Layer-First，实际做法）**：
     ```text
     Layer 0: [tok 0][tok 1][tok 2]...[tok 5082][tok 5083]...   <-- 同一层连续存放！
     Layer 1: [tok 0][tok 1][tok 2]...[tok 5082][tok 5083]...
     ```
     同一层、同一 Page 内的 token 在 HBM 物理地址紧挨着，GPU 访存可合并读写（Coalesced Access）吃满 HBM 带宽；FlashAttention / FlashMLA / PagedAttention 也都要求传入单层连续张量 `[num_pages, page_size, head_num, head_dim]`，算第 $l$ 层时直接传 `kv_buffer[l]` 即可。
   - **若反过来用 `kv_buffer[token][layer]`（Token-First）**：
     ```text
     tok 5082: [L0][L1][L2]...[L60] | tok 5083: [L0][L1][L2]...[L60]
                ▲                                ▲
                └────── 中间硬生生隔着 60 层没用的数据 ──────┘
     ```
     算第 0 层时，读完 `tok 5082` 的 L0 必须跳过后面 60 层才能读到 `tok 5083` 的 L0——同 Page 内的 token 物理上被打散，严重破坏硬件预取与缓存命中，主流 Attention Kernel 也不支持这种大跨度（Stride）布局。
2. **适配混合架构**：按层拆成独立 Tensor 列表后，不同层可拥有不同形状或类型（如混合架构里的 Dense / DSA / 线性注意力 / 滑动窗口层）。
3. **取舍说明**：`[token][layer]` 仅在“把一整批 token 的全层 KV 一次性卸载到 CPU/远端存储”时更利于单次大 IO；但在 GPU HBM 内，**每步每层的 Attention 计算是绝对热路径**，因此推理引擎统一采用 ==Layer-First==。
