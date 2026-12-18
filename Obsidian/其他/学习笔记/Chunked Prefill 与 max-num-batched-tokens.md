---
tags:
  - vLLM
  - KV-Cache
aliases:
  - Chunked Prefill
  - 分块预填充
description: vLLM 分块预填充（chunked prefill）的原理、相关启动参数，以及它对 KV Cache 卸载（UCM dump）的影响。
created: 2026-11-28
---

> [!abstract] 一句话结论
> **Chunked prefill**（分块预填充）把一条长 prompt 切成多段，每个调度步只算一段。每步的 token 上限由 `--max-num-batched-tokens` 给出。对 KV Cache 卸载来说，它决定 **chunk 数**，进而决定 chunk-wise WA 和 mamba 状态的 **dump 次数**。

## 原理

**为什么切块。** Prefill 吃算力，decode 吃带宽。如果一条长 prompt 一次算完，同一批次里正在 decode 的请求就得等它算完。vLLM V1 默认开启 chunked prefill，调度顺序是：

1. 先给所有 decode 请求分配 token。
2. 剩余预算再分给 prefill。
3. prefill 放不下就自动切块，没算完的部分留到下一步。

```mermaid
flowchart LR
    P["prompt<br/>4096 token"] --> S1["调度步 1<br/>prefill 0–2047"]
    S1 --> S2["调度步 2<br/>prefill 2048–4095"]
    S2 --> S3["调度步 3 起<br/>decode，每次 1 token"]
```

**每步算多少。** 由调度器决定：

```python
num_new_tokens = request.num_tokens - num_computed_tokens   # 还没算的 token
if 0 < long_prefill_token_threshold < num_new_tokens:
    num_new_tokens = long_prefill_token_threshold           # 长请求每步最多算这么多
num_new_tokens = min(num_new_tokens, token_budget)          # 不超过本步剩余预算
```

`token_budget` 的初值是 `max_num_scheduled_tokens`，通常等于 `max_num_batched_tokens`。所以一条请求的 chunk 数 = ceil(token 数 ÷ 每步实际分到的 token 数)。KV Cache 计算器为了能事先估算，直接把 `max_num_batched_tokens` 当作每步的 prefill 量。

## 相关参数

与切块相关的启动参数如下：

| 参数 | 默认值 | 作用 |
| :--- | :--- | :--- |
| `--max-num-batched-tokens` | 显存 ≥ 70 GiB 且非 A100：LLM 类 16384，API 服务 8192。其它：8192，2048 | 单次迭代最多处理的 token 数，decode 和 prefill 共用 |
| `--enable-chunked-prefill` | 模型支持时默认开启 | 是否允许把 prefill 切块 |
| `--max-num-partial-prefills` | 1 | 最多多少条序列同时处于「prefill 算了一半」的状态 |
| `--max-long-partial-prefills` | 1 | 上一项里长 prompt 最多占几条。调小可让短 prompt 插队 |
| `--long-prefill-token-threshold` | 0。仅当 `--max-num-partial-prefills > 1` 时取 `max_model_len × 4%` | 超过这个 token 数算「长 prompt」，同时是它每步的上限 |

> [!warning] 两个硬约束
> - `block_size` 必须 ≤ `max_num_batched_tokens`。
> - 关闭 chunked prefill 时，`max_num_batched_tokens` 必须 ≥ `max_model_len`，否则超出部分长度的请求会被拒绝。

`--max-num-batched-tokens` 调大调小各有代价，逐项对比如下：

| | 调小，例如 2048 | 调大，例如 16384 |
| --- | :---: | :---: |
| ITL（token 间延迟） | ==更好== | 变差 |
| TTFT（首 token 延迟） | 变差 | ==更好== |
| 吞吐 | 较低 | ==更高== |
| KV Cache 卸载次数 | 更多 | ==更少== |
| WA 峰值占用的显存块 | ==更少== | 更多 |

后两项来自 KV Cache 计算器的公式，见下一节。

## 对 KV Cache 卸载的影响

计算器里的 **Chunk Prefill Size** 对应 `--max-num-batched-tokens`。输入后会先向下对齐到 hash_block_size 的整数倍（CUDA 上是 256），例如 1000 → 768。受它影响的结果如下：

| 计算器结果 | 是否受影响 | 原因 |
| :--- | :---: | :--- |
| HBM 占用（prefill 后） | 否 | 计算时不使用 chunk |
| UCM Dump：block-wise WA | 否 | 每个 hash block 写一次 |
| UCM Dump：chunk-wise WA | 是 | WA 只在 chunk 结尾写一次 |
| Max Tokens | 是 | WA 峰值按一个 chunk 的量算 |
| 线性注意力模型的 mamba 状态 | 是 | 每个 chunk 结尾存一次状态 |

以 DeepSeek V4 Flash、4096 token、batch 1、vLLM、block size 256、MTP 开启、42 GiB 为例，三种取值的结果如下：

| Chunk Prefill Size | chunks | chunk-wise WA dump | WA 峰值（块） | Max Tokens |
| ---: | ---: | ---: | ---: | ---: |
| 1024 | 4 | 30.89 MiB | 416 | 11,412,224 |
| 2048 | 2 | 22.98 MiB | 832 | 11,305,728 |
| 4096 | 1 | 19.02 MiB | 1664 | 11,092,736 |

FA 在三种情况下都是写 16 次，不受影响。更完整的输入说明见 [[KV Cache 大小计算工具设计]]。

> [!tip]- 怎么选
> 想少写外存就调大 chunk；想给 FA 多留显存（支持更长序列）就调小 chunk。两者方向相反，按瓶颈在哪一侧来定。

> [!info]- 源码依据
> - 调度切块逻辑：`D:\workspace\vllm\vllm\v1\core\sched\scheduler.py:673-688`，`token_budget` 初值见 `:367`
> - 参数定义与默认值：`D:\workspace\vllm\vllm\config\scheduler.py:49-90`、`:244-246`
> - 硬约束校验：`D:\workspace\vllm\vllm\config\vllm.py:1874-1881`、`vllm\config\scheduler.py:259-269`
> - `max_num_batched_tokens` 默认值：`D:\workspace\vllm\vllm\engine\arg_utils.py:2208-2227`
> - 官方说明（ITL / TTFT / 吞吐）：`D:\workspace\vllm\docs\configuration\optimization.md:41-63`
> - 计算器：`D:\workspace\unified-cache-management\docs\source\_static\calculator.js:1591-1597`（chunk-wise WA）、`:1795-1810`（WA 峰值）、`:1112-1114`（mamba 状态）
