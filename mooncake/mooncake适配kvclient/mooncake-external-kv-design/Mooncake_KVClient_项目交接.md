# Mooncake 接入 KVClient：项目交接

更新时间：2026-11-12。本文用于给后续 session 同步项目背景和继续设计的入口，不代表所有组件已经完成集成或端到端验证。分支、提交和未提交改动为本次读取的快照，开始工作前必须重新检查。

## 1. 项目目标与职责

将 KVClient 接入 Mooncake Store 的对象访问路径，在原生存储之外提供外部存储能力。采用 **Store 调用完整 KVClient SDK** 的方案。

```text
vLLM-Ascend / SGLang
        ↓ connector
Mooncake RealClient → C++ Client → Mooncake 原生存储 / Master
                            └→ ExternalStoreBackend
                                  └→ KvClientBackend
                                        ↓ KVClient SDK
                          ASU / 其它 provider（FAKE 用文件模拟）
```

- Mooncake 的通用接口叫 `ExternalStoreBackend`，具体实现叫 `KvClientBackend`。设计应允许未来接入其它存储，例如 DPU，不能把 KVClient 特有的 SDK 类型直接扩散到通用流程。
- KVClient 位于 `unified-cache-management/kv_semantics`，也是 UCM ASU Store 等上层的公共 SDK。项目背景还包括 OceanDisk，但本次交接没有核实其具体接入实现。
- 主要负责 Put、Remove、范围写，以及 SDK 的 key 类型、聚合和 namespace 处理。
- 读、查询、内存注册/解注册由另一位开发者负责。为了接口兼容或保证 key/offset 一致，可以做必要适配；不要顺带重构其实现或补无关功能。
- 多 buffer 通过描述符传递，不汇聚、复制 payload；内存需提前注册，不在每次 Put 前临时注册。

## 2. 仓库、PR 和工作区

| 用途 | 路径 / PR | 本次确认的状态 |
|---|---|---|
| UCM 当前实现工作区 | `D:\workspace\ucm-protocol-namespace` | 本地分支 `fix/kvclient-protocol-namespace`，HEAD `f3e601f5`，干净 |
| UCM 上游 PR | https://github.com/ModelEngine-Group/unified-cache-management/pull/1641 | fork 源分支 `feat/kvclient-typed-keys-namespaces`；本次读取远程同为 `f3e601f5` |
| Mooncake 当前实现工作区 | `D:\workspace\Mooncake` | HEAD `bfdb55d6`，**存在未提交修改**，见第 8 节 |
| Mooncake 个人仓 PR7 | https://github.com/yumingyue624/Mooncake/pull/7 | 源分支 `feat/kvclient-writes-minimal-base`，HEAD `bfdb55d6` |
| Mooncake 目标仓 PR4 | https://github.com/nrj868/Mooncake/pull/4 | 源分支 `feat/kvclient-two-commits-rebased`，HEAD `6b7596fb` |
| PR4 独立工作区 | `D:\workspace\mooncake-pr4-pr7-sync` | 用于同步 PR7；两条 PR 历史不同，之前已确认提交树一致 |
| 设计与交接目录 | 本文所在目录 | 有旧设计文档、接口表和 E2E 交接文件；以当前代码与最新决策为准 |

注意：`D:\workspace\unified-cache-management` 主工作区和 `ucm-typed-key-upstream` 等旧工作区不是当前 PR1641 的实现位置，且可能有其它工作。不要切错目录、覆盖 stash，或清理其它 session 的修改。

当前 Windows 执行账户为 `CHINA\y00845019`，工作区原属另一个账户。此前 HTTPS GitHub 登录已经恢复；优先复用现有凭据，不打印 token。遇到 Git dubious ownership 时，只信任实际需要的指定工作区。

## 3. 当前 KVClient 公共接口

### 3.1 CacheKey：显式区分已编码 key 和引擎 key

```cpp
CacheKey::FromBytes(BinaryKey key);
CacheKey::FromEngineKey(std::string key);
```

- `BinaryKey` 是 8 字节 `std::array<std::byte, 8>`，直接使用，不再解析或哈希。
- `CacheKey` 是封装类，内部保存 `variant<BinaryKey, std::string>`。默认构造为全零 BinaryKey。
- 只读访问接口为 `TryGetBinaryKey()`、`TryGetEngineKey()`；没有额外的 `IsEncoded()`。
- `==`、`!=` 保留，测试和 mock 的哈希容器会使用；不同表示类型即使字节相同，也不相等。
- 字符串由对象持有，不能替换成会在异步任务执行前失效的 `string_view`。
- UCM ASU Store 持有已编码 key，通过 `FromBytes` 接入；Mooncake 应将 connector 原始字符串通过 `FromEngineKey` 接入。

### 3.2 IoOptions

```cpp
struct IoOptions {
    std::string kvns;
    std::function<Status()> prerequisite;
};
```

`QueryAsync`、`LoadAsync`、`StoreAsync`、`DeleteAsync` 统一接收 `const IoOptions& options = {}`。原来的独立 namespace 参数和 Store 的独立 prerequisite 参数已合入 options。

`kvns` 是命名空间字符串，不叫 `namespaceId`，也不能直接叫 C++ 关键字 `namespace`。整数 GNSID 与它分开保存。

回调在 Client worker 分发 IO 前执行，错误会使任务失败，异常转为内部错误。UCM ASU Store 的事件同步回调已适配到 options。后续修改需以当前 SDK 签名为准，不能复用旧版本调用方式。

### 3.3 对象 key 与 namespace 的哈希

| 输入 | 算法 | 输出与用途 |
|---|---|---|
| 引擎字符串的对象身份 | `XXH64`，seed `5381` | 8 字节对象 key，以小端序编码 |
| `IoOptions.kvns` | `XXH32`，seed `5381` | `uint32_t GNSID`，保存在任务元数据中 |
| BinaryKey | 不哈希 | 原样使用 |

宏名是 `HASH_SEED_VALUE`，位于内部 `client/key_resolver.h`。两个 `.cc` 分别在包含 `xxhash.h` 前定义 `XXH_INLINE_ALL`，以头文件方式提供实现。复用仓库现有 xxHash 头文件，没有新增下载依赖。

字符串对象 key 已从 `std::hash` 切换为 XXH64，旧算法写入的缓存身份会变化。测试里某些生成已编码测试 key 的 helper 仍使用 std::hash，不要误认为生产字符串解析仍用该算法。

## 4. Namespace / GNSID / localNSID：尚未接通视图

底层要求 namespace 字符串预先注册到 DME；SDK 和 ASU 对同一字符串必须使用相同 XXH32 算法和 seed `5381`。

```text
当前：kvns 字符串 → XXH32 → GNSID → ClientTask / TransportTask 元数据

后续视图模块（由另一位开发者实现）：
ASU IP + GNSID → 查询视图 → localNSID → 协议 kv_ns_id
```

- **当前不把 GNSID 直接填入协议。** `kv_ns_id` 仍沿用基线的 `transport.kv_ns_id` 配置行为。
- 不把 namespace 拼入对象 key 哈希；没有 namespace 名称到整数的配置 map。
- 未实现 DME 注册、视图访问、GNSID 到 localNSID 映射，也未实现 M900 跨存储池定位。
- M900 是 ASU 盘、存储池和控制节点组成的集群；这里仅记录项目背景，不能声称已有完整控制面。
- ASU 示例使用 `strlen`，当前 SDK 使用字符串 `size()`。含内嵌 NUL 的名称会有差异；此前只讨论过，**尚未增加拒绝内嵌 NUL 的检查**。

## 5. Key resolver 与当前聚合规则

关键文件：

```text
kv_semantics/src/client/key_resolver.h
kv_semantics/src/client/key_resolver.cc
kv_semantics/src/client/kv_client_impl.cc
kv_semantics/src/client/utils/config_utils.cc
kv_semantics/include/kv_types.h
kv_semantics/include/kv_client.h
```

`KeyResolver` 是内部抽象接口，默认实现为 `DefaultKeyResolver`，vLLM 专属函数叫 `ResolveVllmLayerKey`。默认实现同时处理 BinaryKey、普通字符串和 vLLM layerwise key，不要把整个类改名为 vLLM 聚合器。

目前 `Init` 直接创建默认 resolver。**没有对外注入参数，没有 customKeyResolver 状态，没有插件注册表。** `CreateKvClient()` 保持无参，`KvClientImpl` 构造函数保持原来的 transport/view/provider 三个参数。未来需要自定义实现时再扩展接入方式。

### 5.1 配置

```ini
inference.engine=vllm_ascend
aggregation.layer_count=28
aggregation.layer_slot_bytes=524288
```

| 配置 | 默认与当前行为 |
|---|---|
| `inference.engine` | 默认 `generic`；识别大小写敏感的 `vllm_ascend`、`sglang`、`generic`；其它值 WARN 后按 generic 处理 |
| `aggregation.layer_count` | 默认 0；解析 layerwise key 时要求大于 0，层号须小于它 |
| `aggregation.layer_slot_bytes` | 默认 0；解析 layerwise key 时要求大于 0，且为 512 字节的整数倍 |

SGLang/generic 不做层聚合；非零的层配置会被忽略并告警。初始化成功后只打印 `engine`、`layer_count`、`layer_slot_bytes`，**不打印是否正在聚合**，因为是否聚合取决于实际 key。

### 5.2 Key 与 offset

当前只聚合 vLLM-Ascend key 的末尾层号，保留其它所有字段。典型规则：

```text
输入：model@其它字段@chunk_hash@3
身份：model@其它字段@chunk_hash
key： XXH64(身份, 5381)
baseOffset = 3 × layer_slot_bytes
最终 offset = baseOffset + 原始 entry.offset
```

解析器用末尾两个 `@` 字段识别候选后缀：前一个字段需非空且不含 `:`，最后字段严格解析为无符号十进制层号。它不是支持任意未来格式的万能解析器；格式变更需要重新确认。

- 普通/非 layerwise key：完整字符串哈希，baseOffset 为 0，不猜测多个 Slice 属于哪一层。
- SGLang：不额外拆层，不解析其 key 格式，完整字符串哈希。
- TP、PP、PCP、DCP、group、cache_role、cache_family 等其它字段都保留，不再按早期多维公式聚合。
- 不再采用“tenant + model_name + chunk_hash”作为所有场景下唯一对象身份的旧方案。
- 多个 Slice 按输入顺序累计 offset，**不按大小排序**；显式范围操作使用调用方传入的对象内 offset。

### 5.3 当前边界保护

`ResolvedKey` 返回 `BinaryKey key`、`baseOffset` 和可选的 `layerSlotBytes`。最后一项只在 layerwise 时设置，包含第 0 层，不能用 `baseOffset != 0` 判断是不是分层。

Client 的读写共用提交路径在加 baseOffset 前检查：

```text
原始 offset ≤ layerSlotBytes
length ≤ layerSlotBytes − 原始 offset
```

用减法避免加法溢出；防止读入或覆盖下一层。之后仍检查最终 offset 是否可由 uint32 表示。配置还限制 `layer_count × layer_slot_bytes ≤ 2^32`。两项检查的目的不同，不能因为有层边界检查就删除数值范围检查。

对齐及层大小校验只在真正解析 layerwise key 时触发，不能拿单层大小限制非 layerwise 整体对象。数据不补齐、不复制。

**尚未落实的一项讨论**：用户希望非对齐层大小返回“当前不支持这种布局”，而非“用户参数应修改”的语气，曾讨论改为 `UNSUPPORTED` 并附实际值；当前代码仍返回 `INVALID_ARGUMENT` 和 `must be a multiple of 512`。不要把讨论当成已实现。

## 6. Mooncake 写入和删除

主要代码入口：

```text
mooncake-store/include/storage/external/external_store_backend.h
mooncake-store/src/storage/external/kvclient_backend.h
mooncake-store/src/storage/external/kvclient_backend.cpp
mooncake-store/src/client_external_store.cpp
mooncake-store/src/client_service.cpp
mooncake-store/src/real_client.cpp
```

### 6.1 Put / BatchPut

```text
原有本地准备与校验
→ backend 提交外部异步写
→ 原生 PutStart / 分配、传输、提交
→ Wait 外部结果
→ 按输入 key 合并结果
```

- 单个 Put 的外部提交在 `PutStart` 紧前面，checksum 失败直接返回。
- BatchPut 在配置检查通过后、`StartBatchPut` 紧前面提交外部任务，避免外部成功把无效配置“洗成成功”。
- 逐 key 至少一侧完整成功即可返回成功；两侧都失败时保留原生错误。原生内部仍按其 ReplicaWriteMode 决定本侧是否成功，不擅自改变副本提交/撤销规则。
- 一个 key 可有多个 Slice，可能来自 K/V、多个层或传输切片。它们不等于一个 Slice 就是一层。
- `AppendStoreEntries` 将地址映射到已注册 MRHandle，并累计对象 offset；显式 ranges 使用目标外存 offset，不是 HBM offset。
- Put / ranges 转换为 uint32 offset 前检查 offset 和 length 的数值范围；不再在 Mooncake 适配层执行 512B 对齐或协议最大长度拆分。
- `FindRegisteredMemory` 仅在查注册列表时持共享锁，复制注册信息后释放；不要重新增加跨整个 Put/Remove 的串行锁。

### 6.2 Remove / BatchRemove

```text
原有分支/热缓存处理
→ 外部异步删除
→ 原生 Master 删除
→ Wait 外部任务并记录错误
→ 返回原生删除结果
```

`force` 控制原生租约检查。按已确认方案，外部在 force=true/false 时均执行删除；外部结果不改写原生返回值。不要改成“原生删除成功后才提交外部”。

早期讨论过聚合后仅固定 rank 发删除请求，但当前保留 rank 等身份字段，且未实现 TP0 过滤；不要依据旧讨论自行跳过删除。

### 6.3 SDK 任务与结果

外部通用流程使用 `ExternalStoreTaskGuard` 管理已受理任务，具体 SDK taskId 留在 backend 内。SDK 当前 Store 有异步回调/前置回调能力，同时仍有 TaskId/Wait，不能将“有回调”误认为无需等待任务结束。

`WaitForKeyResults` 将 SDK 多个条目归并到原始 key：同一 key 任一条目失败则该侧失败。只有总体状态是 `OK` 或 `PARTIAL_FAILED`，且条目数量匹配时才采用逐条状态；总体 TIMEOUT 时不能相信逐项成功。

已知待处理：总体 OK 但条目数量不匹配时，当前回退整体状态可能误报成功。读/Exists 路径也曾发现直接采用非空 entryStatus、忽略总体失败的问题，由对应负责人协同处理，不能认为已自动修复。

### 6.4 内存注册、Dummy 与生命周期

真实存储调用、KVClient 注册和使用 MRHandle 应在持有 SDK 的 RealClient 进程内衔接。Dummy 方式需要先通过 IPC 将推理进程的设备内存导入 RealClient，不能拿另一进程的原始 HBM 地址直接查本地注册表。一个 RealClient 可能管理多个设备、多个注册区间；MRHandle 对应注册区间，不代表整个 NPU 的所有 HBM 共用一个句柄。

当前 Put 通过已注册区间查找并复制 RegisteredMemory，再填源地址、长度、句柄和对象 offset。注册/解注册及 IPC 导入由另一位开发者负责；不要重新写一套注册机制。

调用方源 buffer 必须保持有效，直到外部任务真正结束访问。仅收到 TIMEOUT 不等于 DMA 已停止；此前讨论过 ASU 的 maxErrorCount 和断链收敛，但应以实际 SDK 的 Wait、取消/断链和资源回收契约验证，不能把本地模拟测试当成真实设备的安全证明。

## 7. 两侧 SDK 接口尚需同步

**Mooncake PR7/PR4 尚未适配当前 PR1641 的最终 API，不能直接声称组合后可编译。** 本次读取仍有：

```cpp
kv_client_->StoreAsync(entries, task, tenant_id.value());
kv_client_->QueryAsync(sdk_keys, task, tenant_id.value());
kv_client_->Init(config_path);
```

后续必要适配应为：字符串 key 经 `CacheKey::FromEngineKey` 构造，tenant 通过 `IoOptions.kvns` 传入；初始化需使用配置对象接口。初始化配置与环境变量读取由另一位开发者负责，之前明确要求不要自行重写其初始化方案。

Mooncake 的 tenant 本质是字符串，默认 `"default"`，不是整数。配置入口最终希望由 Mooncake 环境变量指向 KVClient 配置文件，不再向 vLLM 启动参数扩散 aggregation 选项；具体配置加载责任需与另一分支实现核实。

## 8. Session 范围写的提交风险与本地未提交修改

远程 PR7/PR4 当前范围写：外部范围写 + 原生范围写 + Wait，随后按 key 合并结果。`batch_put_session_end` 不读取每段原生传输结果，直接调用 `BatchPutEnd(..., MEMORY)`，Master 将副本标记为 COMPLETE。

风险：原生失败、外部成功被合并为范围写成功，上层继续 End，就可能把不完整原生副本发布出去。不同段分别只有不同一侧成功，也不能推出任一侧对象完整。

讨论过的方案尚未最终完成：Session 分别保存原生和外部的累计成功情况；只有原生所有段成功才允许发布 memory，End 最终再按同一侧的完整成功合并。还需核实上层遇到范围写失败是否仍调用 End，否则外部成功可能没有机会体现。

**本地另有未提交修改，未确认来源，不要覆盖：**

```text
mooncake-store/include/client_service.h
mooncake-store/src/client_external_store.cpp
mooncake-store/src/real_client.cpp
```

这份本地差异将 `CompleteExternalRangePut` 改成只接收 task submission、Wait 并记录外部错误，不修改原生传输结果。它与远程行为不同，属于保守的范围写返回策略，并没有实现完整的双侧 Session 状态机。必须先与当前并行开发者确认，再决定保留、提交或替换。

End/Revoke 不应直接等同于外部对象 Remove：同一外部对象可能包含其它层的数据。对象完整性、部分写可见性与撤销粒度仍需对照 SDK/provider 实际语义设计。

## 9. 下一阶段重点：SWA 与不同大小的 KV

当前用户反馈：模型的 SWA KV 大小与其它 KV 不同，可能需要调整聚合设计。**尚未确定目标模型、实际 tensor 尺寸、分组方式和最终方案。** 不要将“模型含 SWA”直接等同于“每个物理层块一定更小”，需沿真实 connector 和 KVCacheSpec 核实。

### 9.1 固定层槽位的限制

当前只有一个全局 `layer_slot_bytes=S`，偏移为 `layer × S`。解析器不知道每层真实大小，也不知道各层的 attention 类型和所属 cache group。

- 各层长度不同并不必然错误：只要槽位足够、起点一致、长度对齐且读写遵循同一布局，就可能使用固定槽位；代价是空隙和容量浪费。
- 不能简单把当前 Slice 长度当成 S。多 buffer、范围写和读目标容量会导致读写推导不一致。
- 同一 key 保留 `group` 等字段，不同组可能已经分成不同对象。必须先确认 FA/SWA 是否共享对象，不能先假定要合到一起。
- 源 HBM 地址/布局与外部对象布局是不同层次。既不能靠地址猜层号，也不能把 HBM 中相邻的数据默认当成同一外部聚合对象。
- 非 layerwise 的多个 Slice 仍是按原始顺序连续放置，不能重新按层推算或按大小排序。

### 9.2 先收集这些事实

| 需要确认 | 为什么需要 |
|---|---|
| 目标模型、block_size、dtype、TP/PP、FA/SWA 层分布 | 确定真实尺寸、层号作用域与并发写入者 |
| 实际 connector 名称、代码版本和完整 key 样本 | 确认最后字段、group、cache_role/family 等身份信息 |
| 每个 key 的 buffer 数、实际传输长度和原始 offset | 区分单层/全层、K/V、多 tensor 与 range 写 |
| KV cache group 与全局/局部层号的映射 | 判断组内是否同尺寸，层号是否稀疏，避免错误的 layer_count |
| Load 的长度来源、range 语义与可见性 | 写入正确不等于能按正确大小读取完整对象 |
| 所有节点如何获取同一布局及其版本 | 同一 key 必须映射到同一偏移，否则不同进程会覆盖彼此 |

本地代码入口：`D:\workspace\vllm-ascend\vllm_ascend\distributed\kv_transfer\kv_pool\ascend_store\ascend_store_connector.py`；同时有 `D:\workspace\vllm` 和 `D:\workspace\sglang`。不要把 p2p MooncakeLayerwiseConnector 与 Store connector 混为同一条存储路径。

### 9.3 可讨论的方向（均未决策）

| 方向 | 价值 | 必须解决 |
|---|---|---|
| 统一固定槽位覆盖最大层 | 改动小，保留 layer×S | 空隙、对象上限、是否允许预留与实际长度不同 |
| 按 cache group / attention 类型分别配置布局 | 不同尺寸分开，减少浪费 | 当前 key 的 group 是否足够；组内层号映射与槽位数量 |
| 每层长度表，前缀和计算层起点 | 支持异构层且更紧凑 | 读写共享完整布局、对齐规则、PP/组内层号和布局版本 |
| 多层按字节预算组成多个聚合对象 | 控制对象大小 | 聚合对象身份、局部层索引、完整性与删除粒度 |

过去 ASU 对象大小讨论过约 1.5M～32M，但用户明确说数值未定，暂不写成代码硬限制；进入新设计前需向 SDK/ASU 负责人确认真实能力。

不要直接采用按到达顺序累计分配对象 offset 的方案：多进程、多节点、独立读请求的到达顺序不同，不能保证定位一致。

## 10. 验证证据与限制

- 最近本地验证：128 项客户端/集成测试、182 项协议测试、10 项 FAKE 测试通过。这些集合存在重叠，不要相加成独立测试总数。
- 使用本地 C++17 harness、模拟 provider/runtime 进行验证，不等同于完整 Linux 构建或真实 NPU E2E。
- `7fa6b1bd` 修复过 ASU Store 测试仍使用 std::visit 访问已封装 CacheKey 的编译遗漏，以及一个 clang-format 空行；此前 128 项测试没有覆盖完整 ASU Store 测试目标。
- 上游 develop 的最近确认基线为 `f71b0122`，PR 已 rebase 过。当前门禁状态必须按最新 SHA 查询，不继承旧任务的通过/失败结论。
- 测试脚本在 `D:\workspace\.codex-checks\ucm-protocol-namespace`，包括 `validate.py`、`validate_protocol_fake.py`。脚本含本地绝对路径/替代环境，不能原样当成公共仓库标准构建命令。
- 主机换账户后，本地 Python 模块曾需要设置 `PYTHONUTF8=1`，并复用旧账户的工具路径。不要以默认 GBK 读写中文文件。

### 历史 E2E 陷阱

曾有一版未配置 layout 时所有 Slice 都写 offset=0，导致 56×256KB 最后只剩一个 256KB 文件，返回值仍成功；已改为累计 offset。历史测试还曾使用旧 tarball 或 SeedClient 直接写 SDK，未真正经过 PR 的 Mooncake 写路径。

新 E2E 必须验证：实际加载的 SDK/扩展来自指定 commit、确实经过 Mooncake→backend→SDK 写路径、文件长度符合预期、每个 Slice 内容/哈希一致、独立新进程回读一致。HTTP 200、Put 返回成功、甚至文件存在，都不能证明外部写入完整。FAKE 短读可能零填充，尤其要做内容验证。

已有较早的专项交接文档为同目录 `PR4_VLLM_ASCEND_FAKE_BACKEND_E2E_HANDOFF.md`；其旧 SHA、配置与旧 API 需重新核实，不能覆盖本文中的后续决策。

## 11. 后续工作约束与建议顺序

1. 先查看当前 Git 状态和远程 PR，保护 Mooncake 三个未提交文件；不要 reset/checkout 覆盖他人的工作。
2. 收集目标模型的真实 SWA/FA key、group、层号和 buffer 长度，再讨论布局；先给用户展示方案，不擅自确定新配置格式。
3. 同步 Mooncake 与最终 SDK API；初始化、注册/解注册和读查询部分只做必要修改并与负责者对齐。
4. 完成 Session 发布条件与总体/逐项结果语义，再执行真实端到端验证。
5. 新问题先单独 commit，用户检视后再按要求 squash；改写远程历史使用精确 force-with-lease，避免覆盖并行更新。

编码遵循：对 Mooncake 原生流程最小修改；自己的未合入代码可以充分整理。不要新增无必要的全局锁、碰撞表、PendingExternal 包装、中转逻辑或层层 Submit 抽象。单个和批量对外接口的风格需与合作实现一致。

文档面向未参与讨论的实现者，只写最终设计、必要依据、约束及明确标注的未决问题；不用把修改指令和对话过程写成正文。PR 描述用简短的 Purpose / Modifications / Test，检视回复用英文，一般 1～2 句，只陈述真实完成的修改。
