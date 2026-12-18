# KVClient 为什么无需新增三个 KV 传输布局配置项

在当前支持的模型和引擎版本下，KVClient 可以根据模型的缓存分配方式确定主 KV 和 Indexer 的 Slice 边界。**无需新增两个按物理页拆分的开关，也无需新增一个 Bulk 合并开关。** 这三个候选项描述的是引擎根据实际张量做出的传输决策，用户在启动推理引擎时没有对应的参数可填。

## 引擎如何决定内存布局

[GLM-5.2](https://huggingface.co/zai-org/GLM-5.2/raw/main/config.json) 和 [GLM-5.3](https://huggingface.co/zai-org/GLM-5.3/raw/main/config.json) 的模型配置包含 `index_topk=2048`，没有 `index_kpool` 和 `compress_ratios`。vLLM-Ascend v0.30.0 的 [enable_sfa()](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/utils.py#L1934-L1944) 因此启用稀疏注意力（SFA）。[V1](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L4872-L4897) 和 [V2](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/v2/attn_utils.py#L942-L972) 都将 SFA 排除在共享 MLA 存储的分配路径之外。[PoolWorker](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L988-L1051) 随后检查张量的步长、存储地址和传输模式，决定如何分段。PoolWorker 能处理多种布局，具体模型只会使用其中一部分。

以每个逻辑块包含两个物理页为例，普通 SFA 的 BF16 主 KV 分别存放在两个缓冲区中。

    NoPE 缓冲区    [NoPE 0][NoPE 1]
    RoPE 缓冲区    [RoPE 0][RoPE 1]

如果某个模型使用共享存储，按页排列成 `[NoPE 0][RoPE 0][NoPE 1][RoPE 1]`，单独读取两个 NoPE 页时就需要跳过中间的 RoPE 数据。PoolWorker 为这类布局提供了分段和合并逻辑。判断 KVClient 是否需要实现对应分支，关键是目标模型能否产生这种布局。

## 逐项判断

| 候选配置项                               | 触发条件                                   | GLM-5.2 / GLM-5.3 普通 SFA 路径为何无需配置                                                                                                                                                                 |
| ----------------------------------- | -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `model.vllm.main_kv_stride_split`   | 一个逻辑块跨多个物理页，且同一主 KV 张量的相邻页之间有间隔        | [主 KV 分配](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L5389-L5416)为 BF16/FP16 的 NoPE 和 RoPE 分别分配连续空间，打包量化格式使用单个主张量。增大 `block_size` 本身不会产生页间空隙。 |
| `model.vllm.indexer_stride_split`   | Indexer 张量因页间空隙需要逐页传输                  | [Indexer 视图构造](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/worker/model_runner_v1.py#L5638-L5681)分别使用 K 和可选 Scale 的独立缓冲区。每个张量内部连续，无需再按物理页拆分。                             |
| `model.vllm.bulk_coalesced_main_kv` | Bulk 模式下把共享存储、页内地址相邻的 NoPE 和 RoPE 合并传输 | 两个独立张量不满足共享存储条件，打包格式本身只有一个主张量。仅设置 `model.use_layerwise=false` 不会触发合并。                                                                                                                             |

## 同一逻辑块的 Slice 长度

BF16、`block_size=256` 且不限制单段长度时，NoPE 占 `256 × 512 × 2 = 262,144 B`，RoPE 占 `256 × 64 × 2 = 32,768 B`。逐层和 Bulk 模式均产生两个主 KV Slice，长度依次为 `[262144, 32768]`。逐层传输仍可按 `model.vllm.layerwise_max_transfer_bytes` 限制单段长度，这与页间空隙是两种独立的分段原因。

## 其他模型及适用范围

GLM-5.3-Flash 使用[独立的 NoPE 与压缩 KPool 视图](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/models/glm5next/cache_views.py)，没有待合并的 RoPE 分量。DeepSeek-V4.1-Flash 按[压缩缓存分组](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/models/deepseek_v41/cache_config.py)计算。SGLang 使用独立的布局展开逻辑。三者均不依赖上述字段。升级引擎或引入新模型时，需重新核对缓存分配和实际传输分段，再决定是否需要新的布局规则。
