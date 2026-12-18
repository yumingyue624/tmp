---
tags:
  - KV-Cache
  - vLLM
aliases:
  - GQA
  - MLA
  - DSA
  - latent
  - DeepSeek Sparse Attention
description: KV Cache 的两个独立维度：KV 怎么存（GQA 存 K、V，MLA 存 latent），以及注意力是否稀疏（稀疏多存一份 Indexer K）；以及 DSA、latent 的含义。
created: 2026-11-30
---

> [!abstract] 一句话结论
> 看一个模型的 KV Cache，分两个独立维度：**KV 怎么存**（GQA 存 K 和 V，MLA 只存一条 **latent**），以及**注意力是否稀疏**（稀疏就多存一份 **Indexer K**）。**DSA** = MLA + Lightning Indexer。

## KV 怎么存

**GQA。** 每个 token 存一份 K 和一份 V，两者是不同的 tensor。

**MLA。** 每个 token 只存一条 **latent**。latent 是 K、V 的**压缩包**：KV cache 存压缩包，不存解压后的内容。算注意力时再由 `kv_b_proj` 从 latent 现场还原出每个头的 K、V，用完即丢。

以 GLM-5.2 为例，每个 token 的两种存法对比如下：

| 存法 | 元素个数 | bf16 字节数 |
| :--- | ---: | ---: |
| 每个头存完整 K 和 V | 64 × (192 + 64) + 64 × 256 = 32,768 | 65,536 |
| 只存 latent（512 + 64 维） | 576 | ==1,152== |

latent 小约 57 倍。

## 注意力是否稀疏

**不稀疏。** 每个 token 对全部历史 token 做注意力，没有 Indexer。

**稀疏。** 多一个 **Lightning Indexer**，先挑出每个 token 该关注的 2048 个历史 token（即 **Top-K**，K = 选出的个数），再只对这部分做注意力。Indexer 自己要存一份 **Indexer K**（每 token 一条），用来打分。

**DSA**（DeepSeek Sparse Attention）就是 DeepSeek 的稀疏注意力，由两部分组成：

- **MLA**：负责真正算注意力。
- **Lightning Indexer**：负责挑出 Top-K。

两个维度组合起来的例子：

| 模型 | KV 存法 | 稀疏 / Indexer |
| :--- | :---: | :---: |
| MiniMax M2.x | GQA | 无 |
| MiniMax M3 | GQA | 有 |
| DeepSeek V3 | MLA | 无 |
| DeepSeek V3.2、GLM-5.2 | MLA | 有（DSA） |

> [!info]- 源码依据
> - DSA = MLA + Lightning Indexer：`D:\workspace\unified-cache-management\docs\source\_static\calculator.js:573-574`，名称见 `:733`
> - latent 是压缩后的 KV，由 `kv_b_proj` 还原：`D:\workspace\vllm\vllm\model_executor\layers\attention\mla_attention.py:929`、`:587-588`、`:620`
> - GQA 公式里的 `2 ×`（K 和 V）：`calculator.js:726`；MLA 公式：`:720`
> - Indexer K 独立分配：`D:\workspace\vllm\vllm\model_executor\models\deepseek_v2.py:659`、`D:\workspace\vllm-ascend\vllm_ascend\core\kv_cache_interface.py:316-319`
> - Top-K 取 2048 个：`deepseek_v2.py:626`；GLM-5.2 的 `index_topk` 见其 `config.json`
> - MiniMax M3 是 GQA 加 Indexer：`D:\workspace\vllm-ascend\vllm_ascend\models\minimax_m3\minimax_m3.py:208-209`、`:359-366`
> - MiniMax M2 / M3 的 KV head 数：`D:\workspace\unified-cache-management\docs\source\_static\model-configs.js`（未下载官方 `config.json` 核对）
