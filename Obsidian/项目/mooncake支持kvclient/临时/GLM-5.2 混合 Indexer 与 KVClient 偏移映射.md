# GLM-5.2 混合 Indexer 与 KVClient 偏移映射

2026-12-21 核对。基线为 vLLM-Ascend v0.30.0 正式版，以下只统计主模型 78 层中的 21 个活跃 Indexer，层号从 0 开始，不计 MTP。

**本机 GLM-5.2-w4a8c8 的权重文件合计 376.99 GiB。** 引擎指定 INT8 Indexer 后，实测 16 层为 INT8，另 5 层为 BF16。当前 KVClient 用一个全局类型生成全部 Indexer 的 Slice，无法表达这份混合布局。官方推荐的 W8A8C8 也有相同风险。

## 1. 权重大小

在开发机的 `/data/model/GLM-5.2-w4a8c8` 只读统计文件大小。按 `quant_model_weights.safetensors.index.json` 的 weight_map 去重，得到的文件集合与目录中全部 safetensors 一致。

| 统计范围 | 文件数 | 字节 | 十进制 GB | 二进制 GiB |
|---|---:|---:|---:|---:|
| 权重文件 | 96 | 404,794,116,064 | 404.79 | 376.99 |
| 完整目录，含配置和 tokenizer 等 | 111 | 405,008,294,575 | 405.01 | 377.19 |

这里按文件长度求和。TP8 日志中单卡加载权重约 46.88 GiB，部署还需要 KV Cache、通信和计算工作区。不能把目录大小除以 8 当作每卡最低显存要求。

## 2. 其他量化版本是否也混用 Indexer 类型

下表区分引擎请求的缓存类型与最终逐层选择。后三个版本来自 [vLLM-Ascend v0.30.0 GLM 部署指南](https://docs.vllm.ai/projects/ascend/en/v0.30.0/tutorials/models/GLM5.2.html)，链接直接指向本次核对的公开量化描述文件。公开仓库 master 内容可能更新。

| GLM-5.2 版本 | 引擎请求的 Indexer 类型 | 21 个主模型 Indexer 的预期分布 | 证据 |
|---|---|---|---|
| 本机 W4A8C8 | INT8 | **混合**，16 个 INT8、5 个 BF16 | TP8 实测 Slice 和本地量化描述 |
| 本机 W4A8C8 | BF16 | **统一**，21 个 BF16 | TP8 实测，整块卸载与冷读通过 |
| [W8A8C8](https://modelscope.cn/models/Eco-Tech/GLM-5.2-w8a8c8/resolve/master/quant_model_description.json) | INT8 | **预计混合**，16 个 INT8、5 个 BF16 | 公开配置与正式版筛选逻辑，未实跑 |
| [W8A8C8-MXFP8](https://modelscope.cn/models/Eco-Tech/GLM-5.2-W8A8C8-mxfp8/resolve/master/quant_model_description.json) | FP8 | **预计统一**，21 个均进入 C8 路径，按示例使用 FP8 | 同上，未验证设备最终 dtype |
| [W4A4C8-MXFP4](https://modelscope.cn/models/Eco-Tech/GLM-5.2-w4a4c8-mxfp4/resolve/master/quant_model_description.json) | FP8 | **预计统一**，21 个均进入 C8 路径，按示例使用 FP8 | 同上，未验证设备最终 dtype |

[智谱官方 GLM-5.2-FP8](https://huggingface.co/zai-org/GLM-5.2-FP8/blob/main/config.json) 是另一份权重。仅凭权重 FP8 不能推导出 Ascend 上 Indexer 缓存逐层类型，本次未确认。

### 为什么指定 INT8 后，还有 5 层用 BF16？

在本机 W4A8C8 上，启动参数 `--attention-config '{"indexer_kv_dtype":"int8"}'` 允许引擎对 Indexer 使用 INT8。**具体哪些层用 INT8，还要看权重附带的量化描述。** vLLM-Ascend 从 `quant_model_description.json` 中筛出允许量化的层，这份层号集合就是这里说的“量化白名单”。

以本机的 21 个活跃 Indexer 为例，引擎分两步判断。

1. **是否启用过滤？** 只要量化描述中有一个字段名以 `.indexer.quant_type` 或 `.indexer.wq_b.weight` 结尾，引擎就对所有活跃 Indexer 启用逐层过滤。如果两类字段都没有，请求 INT8 时，21 层都走 INT8 路径。
2. **哪些层进入白名单？** 开启过滤后，某层只要有上述任一字段的值为 `INT8_DYNAMIC` 或 `W8A8_MXFP8`，就进入白名单。本机有 16 层命中，使用 INT8。第 0、1、2、70、74 层未命中，保留 BF16。

**vLLM-Ascend v0.30.0 没有单独开关逐层过滤的启动参数。** 指定 `int8` 仍会执行上述判断。指定 `bf16` 则关闭 Indexer 的 C8 路径，21 层统一使用 BF16，主 KV 仍可使用 C8。两端配置见第 5 节。

源码见 [v0.30.0 启用条件与匹配值](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/ascend_config.py#L929-L942) 和 [逐层筛选实现](https://github.com/vllm-project/vllm-ascend/blob/v0.30.0/vllm_ascend/ascend_config.py#L1192-L1259)。

### 为什么两个 MX 版本预计都能让 21 层进入 C8 路径？

W8A8C8 有 16 个 INT8_DYNAMIC，其 wq_b.weight 的 W8A8 不满足上述匹配条件。两个 MX 版本虽然也只有 16 个 FP8_DYNAMIC 标记，但 wq_b.weight 有 22 个 W8A8_MXFP8，覆盖主模型的 21 个活跃层以及额外层 78。因此只数 quant_type 会误判。筛选命中仅说明进入对应路径，实际类型还受硬件和引擎实现影响。

## 3. 本机实测原始布局

Ascend 910B3，TP8，block_size=128，主 KV 为 C8，未开启 MTP。每层都有一个 83,968 B 的主 KV Slice。其余 Slice 分布如下。

| 层号 | 层数 | 每层 Indexer K | 每层 Scale |
|---|---:|---:|---:|
| 0、1、2、70、74 | 5 | BF16，128 × 128 × 2 = 32,768 B | 无 |
| 6、10、14、18、22、26、30、34、38、42、46、50、54、58、62、66 | 16 | INT8，128 × 128 = 16,384 B | 128 × 2 = 256 B |
| 其余层 | 57 | 无 | 无 |

每个活跃 Indexer 都导出一个 K Slice。INT8 还要单独导出一个 Scale Slice，供反量化使用。因此，混合布局共 **78 个主 KV + 21 个 Indexer K + 16 个 Scale = 115 个 Slice**。

下面按传给 Mooncake 的顺序列出部分层，每个方括号表示一个 Slice，单位为 B。

```text
Layer 0      [83968] [32768]
Layer 1      [83968] [32768]
Layer 2      [83968] [32768]
Layer 3–5    [83968]                 每层一个
Layer 6      [83968] [16384] [256]
...
Layer 70     [83968] [32768]
```

每个 INT8 Scale 后面还有下一层，所以下一个 Slice 的起点需要补 256 B。16 处共补 4,096 B，末尾无需额外对齐。

| 每个 Block 的布局 | Slice 数 | 逻辑长度 B | 512 B 对齐后的物理长度 B |
|---|---:|---:|---:|
| 全 INT8 Indexer | 120 | 6,898,944 | 6,904,320 |
| 实际混合 Indexer | 115 | 6,979,584 | 6,983,680 |
| 全 BF16 Indexer | 99 | 7,237,632 | 7,237,632 |

混合行的物理长度为按实际 Slice 推算的目标容量，该配置未成功落盘。全 INT8 行通过参考 KV 重新打包验证。全 BF16 行通过原生引擎实测。

## 4. KVClient 为什么拒绝写入

[#1980 的 ExpandVllmDsa](https://github.com/ModelEngine-Group/unified-cache-management/blob/5211bd80b1d56439c7bddbf8a77acf7429557c0c/kv_semantics/src/common/layout/model_layout.cc#L153-L190) 在遍历层之前，按 cfg.indexerKvDtype 算一次 K 和 Scale 的长度。遍历时只判断 hasIndexer。实际需要同时确定该层的 Indexer 类型。

| 引擎设置 | KVClient 设置 | 首次不匹配的位置与结果 |
|---|---|---|
| INT8 | INT8 | 第 0 层，实际 32,768 B，预期 16,384 B |
| INT8 | BF16 | 第 6 层，实际 16,384 B，预期 32,768 B |
| BF16 | BF16 | 99 个 Slice 全部匹配 |

前两轮能生成文本，但 FakeBackend 没有落盘。按照记录的 115 个 Slice 顺序回放，#1980、#29、#30 均复现相同错误。跳过长度校验也无法纠正后续偏移、固定对象容量及 Query 逻辑长度。正确的混合布局应为 Query 返回 6,979,584 B，ASU 固定对象容量为 6,983,680 B。

## 5. 已验证的临时配置与改进方向

本机这份权重可以保留主 KV 的 C8，在引擎和 KVClient 两端同时将 Indexer 设为 BF16。切换布局后使用新的缓存目录或命名空间。

```bash
--kv-cache-dtype int8 --attention_config.indexer_kv_dtype bf16
```

```ini
client.enable_offset_mapping=true
model.name=glm-5.2
model.block_size=128
model.kv_cache_dtype=c8
model.indexer_kv_dtype=bf16
model.use_layerwise=false
```

以上仅列相关参数。#1980 整块模式写入两个对象，每个 7,237,632 B。重启引擎和 Mooncake Master 后，326 Token 输入命中 256 Token，生成的 8 个 Token 与首次一致。独立 HBM 回读逐字节一致。分层模式另有相同输入重读后续输出变化的问题，原因未定，不能归因于混合 Indexer。

若保留混合量化，建议初始化时按引擎实际的逐层类型生成 Slice 计划，让运行时映射和离线工具共用同一份布局。不要把 16 个层号固化在 GLM-5.2 的模型规格里。验收时同时比对每层 Slice 顺序、Query 长度、物理文件及冷启动回读。

本地证据见 [真机报告](file:///D:/workspace/tmp/real1221/report.md) 和 [日志包](file:///D:/workspace/tmp/real1221/kvclient-real1221.zip)。其中 ascend-5/trace-12271.jsonl 为混合布局，trace-23130.jsonl 为统一 BF16，ascend-3/ordered.log 为三版按序回放记录。
