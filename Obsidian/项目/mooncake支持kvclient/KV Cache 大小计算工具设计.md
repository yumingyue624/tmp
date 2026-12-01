> [!abstract] 目标
> 在网页上选择模型、填写参数并点击计算，生成 ASU 所需的 `最终 namespace → value_size_bytes`。ASU 计算入口包含 vLLM-Ascend 和 SGLang 两种推理引擎。首先验证 vLLM-Ascend v0.30.0 的 GLM-5.2 Mooncake layerwise 布局。

现有 UCM KV Cache Calculator 用于估算 HBM 占用、UCM dump 容量和可容纳的最大 token 数，其输入同时包含对象布局参数和容量参数。ASU 配置所需的大小由单个对象的实际 slice 布局及 KVClient 打包规则决定。

### 页面输入与适用性

> [!tip] ASU 单对象计算可省去的输入
> 请求 **token 总数**、**batch size** 和**单卡显存预算**用于容量估算。**Chunk Prefill Size** 在当前 GLM-5.2 layerwise 场景也无需传入。

下表覆盖 Standard 和 Hybrid 两个标签页。

| 页面输入                                  | 所在位置                             | 用于 ASU 大小计算的方式                                                                             |
| ------------------------------------- | -------------------------------- | ------------------------------------------------------------------------------------------ |
| Model Type（Standard / Hybrid）         | 公共                               | 界面选项。由模型和页面所选参数推导 cache 布局。                                                                |
| Model Source（Preset / Custom）         | Standard                         | 界面选项。用于选择模型配置的读取方式。                                                                        |
| Select Model                          | Standard，预设模式                    | 用于确定模型及其预设参数。                                                                              |
| Model URL                             | Standard，自定义模式                   | 用于读取指定模型配置。与预设选择是两种模型输入方式。                                                                 |
| Select Hybrid Model                   | Hybrid                           | 用于确定混合模型及其预设参数。                                                                            |
| Data Type                             | Standard                         | 页面分别选择主 KV 和 indexer 的 dtype，以确定 packed KV、indexer K 和 scale 的 slice 长度。                   |
| Number of Tokens                      | Standard / Hybrid                | 容量参数。请求的 token 总数用于计算对象数量。完整对象覆盖的 token 数由有效 block size 决定。                                |
| Batch Size                            | Standard / Hybrid                | 容量参数。改变请求数量和总对象数。                                                                          |
| Tensor Parallelism (TP)               | Standard / Hybrid                | 按引擎和模型布局决定是否显示 TP。普通 GLM-5.2 MLA/SFA 对象大小无需按 TP 换算。对象大小受 TP 分片影响时，由用户在页面填写。                |
| vLLM Block Size                       | Standard；Hybrid 仅 DeepSeek V4 显示 | 在页面填写用于推理的 block size。它决定单个对象覆盖的 token 数和物理页划分。                                            |
| Single-GPU Memory for KV Cache (GiB)  | Standard / Hybrid                | 容量参数。供 Calculate Max Tokens 根据显存预算反推可容纳的块数。                                                |
| Deployment Method（vLLM / vLLM-Ascend） | Hybrid                           | 现有 Hybrid 页可选 vLLM 和 vLLM-Ascend。ASU 计算入口提供 vLLM-Ascend 和 SGLang，决定使用哪套对象布局及 namespace 规则。 |
| Chunk Prefill Size                    | Hybrid                           | 现有页面用它计算 chunk 数和部分 dump 次数。当前 GLM-5.2 layerwise 的完整对象大小计算无需该参数。                           |
| MTP                                   | Hybrid，仅支持该选项的模型显示               | 当新增 cache 进入外存写入布局时才影响对象大小。支持该布局后，在页面提供对应选项。                                               |

### 工具输入和输出

```mermaid
flowchart TD
    A["推理引擎、模型和网页表单参数"] --> B["按 PP stage 和 KV group 或 pool 生成有序 slice"]
    B --> C["按 KVClient 规则拆分并对齐到 512 B"]
    C --> D["计算最大 offset + length"]
    E["基础 namespace 和 key 解析规则"] --> F["ASU namespace → value_size_bytes"]
    D --> F
```

- **输入**由用户在网页上填写。先选择推理引擎和模型，再填写基础 namespace 及该布局需要的参数。GLM-5.2 的 vLLM-Ascend 表单提供 PP 大小及各 stage 的层数、block size、主 KV dtype 和 indexer dtype。基础 namespace 填写计划用于 Mooncake 的 `tenant_id`。计算只依赖所选模型、表单值和内置布局规则。
- **计算**在用户点击计算后执行。vLLM-Ascend Mooncake layerwise 按 PP stage 和实际 KV group 展开，SGLang Mooncake direct linker 按 PP stage 和实际 pool 展开。两条路径分别按 connector 的布局生成有序 slice，再应用与 KVClient 一致的单笔拆分和 512 B offset/length 对齐规则。整个对象的最大 `offset + length` 即为固定 `value_size_bytes`。
- **输出**为 `最终 namespace 字符串 → value_size_bytes`。按 KVClient 实际解析规则命名。vLLM-Ascend 根据 key 中是否有 group 和 PP 字段生成后缀，SGLang direct linker 使用 pool 和 PP 后缀。

> [!warning] ASU 配置校验
> 同一个最终 namespace 对应不同对象布局时，工具应报告冲突。离线计算和运行时 PUT、GET 必须使用同一套 offset 映射，逐层分批提交时也一样。

> [!info]- 源码依据
> - UCM 页面输入见 `docs/source/_static/kv_cache_calculator.html`。
> - 现有标准模型和混合模型计算见 `docs/source/_static/calculator.js` 中的 `performCalculation`、`calculateLinearHybrid` 及最大 token 数计算入口。
> - GLM-5.2 页面预设见 `docs/source/_static/model-configs.js`。
