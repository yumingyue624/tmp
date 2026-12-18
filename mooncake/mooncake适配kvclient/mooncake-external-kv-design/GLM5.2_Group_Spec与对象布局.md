![GLM-5.2 缓存、Spec、group 与对象布局](GLM5.2_Group_Spec与对象布局.png)

### 相同配置下，哪些情况不同key大小不同

![](C:\Users\y00845019\AppData\Roaming\marktext\images\2026-11-13-17-07-19-image.png)



**层决定有哪些缓存，Spec 描述每份缓存的布局，group 决定哪些缓存共享 block 编号；Mooncake 的导出方式决定一个存储对象包含哪些 page。** `block_size` 表示一个 block 覆盖的 token 数，`page_size_bytes` 表示对应缓存实际占用的字节数，两者不能混用。

GLM-5.2 主模型共 78 层，每层都有主 MLA 缓存，其中 21 个 full 层另有独立 index K，其余 57 个 shared 层复用前面层的 Top-K 结果。主 MLA 使用 `AscendMLAAttentionSpec`，indexer 使用 `AscendSFAIndexerCacheSpec`。两者保留各自的 dtype、宽度、scale 等布局描述；在 block_size、DCP 分片和 token 槽位需求兼容时，可以作为不同成员进入同一个 `UniformTypeKVCacheSpecs`，无需合并成同一种 Spec。group 的一个物理 block ID 寻址各成员各自区域中的对应 page，不代表这些 page 在 HBM 中相邻。

**同一个 group 内，成员 page 可以不等长，但成员集合和配置固定后，group 总字节数固定：`G = Σ spec.page_size_bytes`。** 若 GLM-5.2 全部主模型缓存在同一 group，且各 MLA、indexer 分别采用统一布局，则 `G = 78 × P_MLA + 21 × P_indexer`。例如，仅取一个 MLA 和一个 indexer：MLA 为 `128 × 576 × 2 = 147456 B`；假设 indexer 的数据宽度为 132 字节、另外还有每 token 1 字节 scale，则为 `128 × (132 + 1) = 17024 B`，两成员合计 `164480 B = 160.625 KiB`。该数值不是 GLM-5.2 全模型对象大小；如果 132 字节已经包含 scale，则不能重复计入。

对最新 AscendStoreConnector 的 Mooncake block-key 路径，**layerwise 和非 layerwise 区别在于传输时机，不在于必须生成不同的完整对象布局**：layerwise 在 Start 中预留对象，各层计算完成后按 offset 写入，最后 End 提交；非 layerwise 收集对应 group 的多 buffer 后提交。固定相同导出范围时，两者都可汇集该 group 一个完整 block 的成员数据，不要求先将 HBM 数据复制到连续内存。

DeepSeek-V4.1 的专用布局另外包含主 KV/index/folded、压缩器 state、SWA 和可选 draft SWA 分组；这些不是 GLM-5.2 的组成。不同 group 可以有各自的 block table 和回收/前缀缓存行为，但一个 group 内不一定只有一种具体 Spec 类。也不能把所有 group 都视为可持久化对象：例如私有 circular state、启用 bounded replay 的 SWA 需要按其缓存策略筛选。

**group 不等于 ASU namespace。** 只有实际导出大小相同的对象才能共用要求定长的 namespace。不同 group、不同 PP 分片、量化方式或 MTP/draft 导出范围仍可能产生不同大小；实际大小还需核对 connector 的 buffer 长度、padding 和预留范围。

依据：核查 vLLM-Ascend `d476b009`、vLLM `1786f260`；图示采用 [PagedAttention](https://arxiv.org/abs/2309.06180) 的逻辑 block、block table、物理 page 分层表达，不复刻论文原图。

- [UniformTypeKVCacheSpecs：成员大小求和](https://github.com/vllm-project/vllm/blob/1786f260e3d68fa4d5a97191ddbffd7179edc96a/vllm/v1/kv_cache_interface.py#L1336)
- [GLM-5.2 shared 层跳过 indexer 创建](https://github.com/vllm-project/vllm-ascend/blob/d476b009777343b1b5e4a3550e4a34f43108ed8e/vllm_ascend/patch/worker/patch_deepseek_v2.py#L48)
- [Mooncake block-key 与 session/range 调用](https://github.com/vllm-project/vllm-ascend/blob/d476b009777343b1b5e4a3550e4a34f43108ed8e/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/backend/mooncake_backend.py#L309)
- [DeepSeek-V4.1 专用分组](https://github.com/vllm-project/vllm-ascend/blob/d476b009777343b1b5e4a3550e4a34f43108ed8e/vllm_ascend/models/deepseek_v41/cache_config.py#L154)
