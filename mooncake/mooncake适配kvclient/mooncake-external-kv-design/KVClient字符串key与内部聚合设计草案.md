# KVClient 字符串 key 与内部聚合设计草案

状态：设计草案，解析与聚合尚未实现。

## 1. 接口边界

KVClient 对外使用 `std::string` 表达 key，在客户端提交入口完成解析、聚合和哈希。路由与传输使用转换后的 8 字节二进制字符串。

| 模块 | 职责 |
|---|---|
| Mooncake | 传入 key、调用方 offset 和已注册 buffer，提交后通过 Wait 获取结果 |
| KVClient 客户端 | 根据配置转换 key、累加 layer 偏移，再提交内部任务 |
| 路由与协议 | 使用最终对象 key；协议仍传输 8 字节 |

`ResolveKey` 仅作为 KVClient 内部实现，不作为 SDK 公共接口。`std::string` 持有 key 内容，避免异步任务引用失效的字符串。

## 2. 提交流程

```text
Store / BatchStore / Load / BatchLoad / Query / Delete
                         ↓
                  读取 key 输入模式
            ┌────────────┴────────────┐
       二进制模式                 逻辑 key 模式
       保留 8 字节              按引擎配置处理
                                  ├─ vLLM-Ascend：提取 layer
                                  └─ SGLang / 通用：保留完整 key
                                        ↓
                              哈希为 8 字节对象 key
                                        ↓
                            Store/Load 累加 layer 偏移
            └────────────┬────────────┘
                         ↓
                   任务管理 → 路由 → 传输
```

转换放在两个公共 `SubmitAsync` 入口：一个处理 buffer 条目，一个处理 Query/Delete 的 key 列表。单次请求只转换一次，重试复用转换结果。

SDK 修改自己持有的请求副本，不改调用方原始 key、offset 或 payload；buffer 地址和注册句柄继续沿用。

## 3. key 与 offset

| 操作 | 对象 key | offset |
|---|---|---|
| Store / Load，包括批量、范围请求 | 解析后生成的 8 字节 key | 原始 offset + layer 偏移 |
| Query / Delete | 相同的 8 字节 key | 不使用 |

vLLM-Ascend 按已支持的 `LayerPoolKey` 格式识别末尾 `@chunk_hash@layer`，只去掉 layer，保留其余字段。非 layerwise key 不增加层偏移。

```text
对象 key = hash(去掉 layer 后的逻辑 key)
层偏移   = layer × aggregation.layer_slot_bytes
实际 offset = 调用方 offset + 层偏移
```

例如 `model@其他字段@hash@3`，每层预留 524288 字节，调用方 offset 为 1024：

```text
实际 offset = 3 × 524288 + 1024 = 1573888
```

同一逻辑 key 的多个 Slice 按调用方顺序和原始 offset 放置，不排序，也不依据 Slice 数量推算层号。转换必须先于路由，使不同 layer 落到同一对象及相同路由。

## 4. 配置与兼容

| 输入模式 | 行为 |
|---|---|
| 二进制模式，默认 | 现有调用者继续传入 8 字节 key，不重复哈希 |
| 逻辑 key 模式，显式启用 | 接收原始字符串，按配置解析并生成 8 字节 key |

输入模式由配置决定，不能根据字符串长度推断。逻辑 key 也可能恰好长 8 字节。

引擎与聚合参数使用 SDK 配置：

```ini
inference.engine=vllm_ascend
aggregation.layer_count=28
aggregation.layer_slot_bytes=524288
```

SGLang 使用 `inference.engine=sglang`，不解析 layer；逻辑 key 模式下仍计算对象哈希。逻辑 key 使用 `std::hash<std::string_view>`，结果转成 uint64 后按小端序保存为 8 字节；参与访问同一存储的客户端需要使用一致的哈希实现。

Mooncake 使用已有 `TenantId::MakeScopedKey` 表达命名空间：`tenant + '\0' + 原始 key`。SDK 去掉 layer 时保留 tenant 前缀及其他字段，再对整体哈希。二进制模式的既有 key 不追加该前缀。

## 5. 约束与待确认项

- 层号和配置校验失败返回错误，不能作为 Query 未命中处理。
- offset 使用较宽整数完成乘法、加法，并检查是否超出协议的 uint32 表达范围，再转换为协议字段。
- key 转换错误沿用 SDK 的任务与条目错误通道，保留批量输入与结果的对应关系。
- 聚合后 Query 命中只表明对象存在，不能据此推断所有 layer 都已写完；整组数据的就绪语义需要另行明确。
- 二进制/逻辑输入模式的配置项名称，以及它与引擎配置的校验关系，待确定。

## 6. 实现与验证范围

主要实现集中在 `KvClientImpl` 的两个提交入口及私有 key 转换函数。Mooncake 删除主动解析和 base offset 累加，直接传入 scoped key 与原始 offset。底层路由算法、协议布局、FAKE 文件格式保持不变。

验证覆盖：默认二进制 key 兼容；vLLM 分层聚合与非分层 key；SGLang 完整 key；tenant 隔离；多 Slice、范围读写的 offset 对称性；非法层号、整数溢出和批量结果对应关系。
