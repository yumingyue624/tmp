
## 概述

Mooncake Store 通过外存适配层（`ExternalStoreBackend` -> `KvClientBackend`）接入 `KVClient` 外部存储，用于承接大模型推理引擎（vLLM-Ascend / SGLang）的 KV Cache 卸载。

外部存储的**写入路径与删除路径设计**，覆盖以下核心能力：

- **原生与外存双写互补**：在全量写与分层 Range Session 写路径中前置提交外存任务以隐藏 I/O 延迟，写路径任一存储成功即返回成功。
- **分层 Session 容错回退**：原生副本分配失败时自动跳过原生、直写外存（`external_only`），并按原生与外存独立追踪分片失败状态，避免向 Master 发布残缺内存副本。
- **独立删除且保持原生契约**：外存删除脱离原生副本租约独立执行，等待完成后保持原生 Master 返回语义。

## 整体架构

![Mooncake Store 接入 KVClient 整体分层架构](assets/01_architecture_overview.svg)

| 架构层次                               | 原生 Mooncake 现有能力                                                                                      | 新增 KVClient 外存接入能力                                         |
| :--------------------------------- | :---------------------------------------------------------------------------------------------------- | :--------------------------------------------------------- |
| **客户端层** (`RealClient` / `Client`) | `Put` / `BatchPut`、Range Put Session、`Remove` / `BatchRemove`、`IsExist` / `Get`、`TransferEngine` 内存注册 | 原生与外存双写、Range Session 仅写外存回退与分目标错误追踪、独立删除、查询与未命中外存读取、内存双注册 |
| **外存适配层** (`ExternalStoreBackend`) | 无（原生仅面向 Master 管理的内存 / 磁盘副本）                                                                          | 抽象外存后端接口与 `KvClientBackend` 实现（写入适配、删除适配、控制面与读查适配、内存注册表）   |
| **底层存储目标**                         | Master + TransferEngine（DRAM / NVMe / 3FS 原生副本）                                                       | `KVClient` 外部存储（与原生副本并行协同，互为容错兜底）                          |

## 写入路径

写入路径分为**非 Session 全量双写**与**分层 Range Session 写入**两条路径，分别处理整对象单次写入与逐层多次分片写入。

**1. 非 Session 全量双写（`Client::Put` / `Client::BatchPut`）**

![非 Session 写入时序](assets/02_whole_put_flow.svg)

覆盖 `put`、`put_parts`、`put_batch`、`put_from` 与 `batch_put_from` 等上层入口：先完成参数与校验和检查，随后异步提交 `BatchPutExternalAsync`（透传原始 `ObjectKey`，租户命名空间在 `Init` 时绑定至 `io_options_.kvns`），并发执行原生 `PutStart -> Transfer -> PutEnd / PutRevoke`，最终经由 `CompleteExternalPut` 等待外存结束并按 key 收敛结果（任一路径成功即返回 `OK`）。

**2. 分层 Range Session 写入（`RealClient::batch_put_session_*`）**

![Session 分片写入时序](assets/03_session_put_flow.svg)

服务于推理引擎逐层多次调用 `batch_put_from_multi_buffer_ranges` 的场景。`PutSessionEntry` 新增三个状态字段以独立追踪双目标完整性：

```cpp
struct PutSessionEntry {
    // 原有字段：replicas, object_size, write_mode, writable, inflight_transfers
    bool external_only{false};                 // 原生分配失败时置 true，跳过原生、仅写外存
    std::optional<ErrorCode> native_error{};   // 原生任一 range 失败后记录首个错误码，标记原生失效并停止后续写入
    std::optional<ErrorCode> external_error{}; // 外存任一 range 失败后记录首个错误码，标记外存失效并停止后续写入
};
```

> **单目标完整性不变量**：一个对象由多次分片 range 拼装而成，任一目标只要某次分片写入失败，该目标上的对象即不完整。首次失败后即保留首个错误码、标记该目标失效，并跳过后续向该目标的写入，直至会话结束统一收口。

| 阶段 | 双写会话 (`external_only = false`) | 仅写外存会话 (`external_only = true`) |
| :--- | :--- | :--- |
| `batch_put_session_start` | `StartBatchPutForSizes` 成功且含内存副本，建立双写会话 | 原生分配失败或无内存副本，且外存已启用、参数合法，跳过原生、建立仅写外存会话 |
| `batch_put_from_multi_buffer_ranges` | 并发提交外存（无 `external_error`）与原生（无 `native_error`），经 `complete_session_range_put` 独立更新双目标错误状态 | 仅提交外存；成功返回本次写入字节数，失败记录首个 `external_error` 并标记外存失效 |
| `batch_put_session_end` | 等待在途传输归零；原生无错走 `BatchPutEnd`；历史原生出错的 key 由 `collect_failed_native_puts` 剥离并转走 `revoke_put_replicas` | 置 `writable = false`、排空在途传输并删除本地会话 |
| `batch_put_session_revoke` | 等待在途传输归零后调用 `revoke_put_replicas`（清 HotCache + `BatchPutRevoke` + 删会话） | 排空在途传输后直接删除本地会话 |

## 删除路径

![删除路径执行时序](assets/04_delete_flow.svg)

删除路径独立于写入与副本租约管理，覆盖 `Client::Remove` / `Client::BatchRemove` 及上层 `remove` / `batch_remove`：

1. 在调用 `master_client_.Remove` / `BatchRemove` 之前直接提交 `BatchRemoveExternalAsync`（调用 `kv_client_->DeleteAsync`），不受原生副本租约或 `force` 取值制约。
2. 原生删除执行完毕后，通过 `CompleteExternalRemove` 等待外存删除任务排空，对失败条目打印 `WARNING` 日志用于诊断。
3. 最终返回值严格保持原生 Master 删除结果，不因外存成功或失败改变原有删除接口语义。

## 各 API 故障降级与返回语义

下表定义各写入与删除 API 在原生存储与外存单边失败、双边失败及边界场景下的降级策略（Fallback）与最终返回值：

| API（含上层入口） | 原生失败 · 外存成功 | 原生成功 · 外存失败 | 双路均失败 / 特殊边界 |
| :--- | :--- | :--- | :--- |
| `Client::Put` / `BatchPut` (`put` / `put_parts` / `put_batch` / `put_from` / `batch_put_from`) | 外存兜底覆写结果，返回 `OK`（涵盖原生 `PutStart`、`Transfer`、`PutEnd`、`PutRevoke` 任一阶段失败） | 记录外存 `WARNING`，返回 `OK`（原生返回 `OBJECT_ALREADY_EXISTS` 亦视作成功） | 双路失败返回原生 `ErrorCode` 并记外存 `WARNING`；前置参数或 checksum 校验失败直接返回校验错误，不写外存 |
| `RealClient::batch_put_session_start` | 启用外存且 `key` 非空、`size > 0` 时，建立 `external_only = true` 会话并返回 `0`（若因无内存副本失败，同时清 HotCache 并 `BatchPutRevoke` 非内存副本） | N/A（本阶段仅做原生分配，不发起外存 I/O） | 未启用外存返回原生错误（或 `INVALID_REPLICA`）；空 `key` 或 `size == 0` 返回 `INVALID_PARAMS` |
| `RealClient::batch_put_from_multi_buffer_ranges` | 记录首个 `session.native_error` 并标记原生失效（停止该 key 后续原生写入），本次返回外存写入字节数 `bytes` (`>= 0`) | 记录首个 `session.external_error`、标记外存失效并记 `WARNING`（停止该 key 后续外存写入），本次返回原生写入字节数 `bytes` | 双目标均失效（`external_only` 且有 `external_error`，或同时存在 `native_error` 与 `external_error`，含此前分片已标记失效的情况）返回错误码，优先 `native_error`，否则 `external_error`；参数或越界校验失败直接返回 `INVALID_PARAMS` |
| `RealClient::batch_put_session_end` | 双写会话历史原生失败：从 `BatchPutEnd` 剥离并转调 `revoke_put_replicas` 撤销残缺原生副本，撤销成功返回 `OK`。`external_only` 会话：排空并删会话，返回 `OK` | 双写会话历史外存失败：正常走 `BatchPutEnd` 发布原生副本，返回 `BatchPutEnd` 结果（成功即 `OK`） | 双写会话双路失败：剥离并 `revoke_put_replicas`，返回 `native_error`（若 revoke 自身失败则覆写为 revoke 错误码）；`external_only` 外存曾失败返回 `*external_error`；原生 `BatchPutEnd` 失败直接返回该错误码 |
| `RealClient::batch_put_session_revoke` | `external_only` 会话：排空在途并删本地会话，返回 `OK`（不调 Master，不删外存） | 双写会话：不受外存状态影响，排空在途并执行 `revoke_put_replicas`，返回原生 revoke 结果（`OBJECT_NOT_FOUND` 视作 `OK`） | 原生 `BatchPutRevoke` 失败返回原生错误码（响应数不匹配返回 `RPC_FAIL`） |
| `Client::Remove` / `BatchRemove` (`remove` / `batch_remove`) | 排空外存删除任务，仍返回原生 `ErrorCode` | 排空外存删除任务并记 `WARNING`，返回 `OK` | 双路失败记外存 `WARNING`，返回原生 `ErrorCode` |

## KvClientBackend 写描述符装配与结果归约

![KvClientBackend 写描述符装配与结果归约流水线](assets/05_kvclient_write_pipeline.svg)

`KvClientBackend` 通过统一的描述符装配与结果归约流水线实现 `BatchPutAsync` 与 `BatchPutRangesAsync`：

1. **已注册内存寻址与短锁快照**：`FindRegisteredMemory` 统一匹配已注册的 Device 与 Host 内存区间；`AppendStoreEntries` 在 `shared_lock(memory_mutex_)` 下通过 `regions_.upper_bound(addr)` 查找并值拷贝 `kv::RegisteredMemory` 快照后立即释放锁，避免阻塞并发注册或注销。
2. **非连续 Slice 逻辑保序与限幅拦截**：按输入 `sources` 顺序构建 `kv::KVBuffer`（整对象按 `logical_offset += slice.size` 递推，分片写使用显式 `target_offsets`）；任一 `offset` 或 `size` 超过 `UINT32_MAX` 直接返回 `NOT_SUPPORTED`。
3. **单 Key 原子提交**：`BuildStoreEntries` 中单个 key 任一 slice 校验失败时，执行 `entries.resize(begin)` 回退该 key 已追加的全部条目，不向 SDK 提交半残描述符，同批次其余合法 key 正常提交。
4. **多 Entry 归约（`WaitForKeyResults`）**：仅当整体状态为 `OK` 或 `PARTIAL_FAILED` 时读取 `entryStatus[j]`；若返回长度与 `indices.size()` 不一致则全部已提交 key 判为 `RPC_FAIL`；同一 key 拆分出的多个条目遵循 **Any-Failure-Wins**（任一条目失败即覆盖该 key 结果）。

## 并发、生命周期与已知限制

- **缓冲区生命周期**：异步外存任务句柄由 RAII 守卫（`ExternalStoreTaskGuard`）托管，配合 `CompleteExternalPut` 与 `complete_session_range_put`，确保正常返回、早退或异常路径在退出前均完成 `Wait`，源缓冲区在 `Wait` 返回前保持有效且不可修改。
- **空批次与全非法批次**：`keys` 为空或未启用外存时返回空任务句柄；若所有 key 在前置装配阶段被拦截导致 `entries.empty()`，直接返回就地完成闭包，不发起无效 SDK 调用。
- **并发 Session 清理**：`batch_put_session_end` 与 `batch_put_session_revoke` 先置 `writable = false` 并经 `wait_session_put_idle` 等待 `inflight_transfers == 0`，避免在途分片写入与 `PutRevoke` 或会话删除产生竞态。
- **接口命名与封装**：外存写接口参数在 `ExternalStoreBackend`、`Client` 与 `KvClientBackend` 间统一为 `sources` 与 `target_offsets`；`CompleteExternalPut` / `CompleteExternalRemove` 内聚于 `client_service.cpp` 匿名命名空间，`RealClient` 会话清理辅助函数限定为 `private`。
- **规格上限与验证边界**：受限于 `KVClient` SDK 描述符位宽，单 slice 长度与逻辑偏移上限为 `uint32_t`（4 GiB - 1）。基于 Stub Backend 的本地 C++ 测试已覆盖写删描述符、单 key 回退、Range Session 仅写外存回退与 Host 缓冲区读写路径；全量构建测试套与真实 `KVClient` 后端上的端到端验证待执行。

## 变更文件索引

| 文件路径 | 核心变更 |
| :--- | :--- |
| `mooncake-store/include/storage/external/external_store_backend.h` | 定义 `BatchPutAsync`、`BatchPutRangesAsync`、`BatchRemoveAsync` 接口并统一 `sources` / `target_offsets` 命名 |
| `mooncake-store/src/storage/external/kvclient_backend.h` / `.cpp` | 实现写删异步接口、`AppendStoreEntries` / `BuildStoreEntries` / `WaitForKeyResults`，并放开 `FindRegisteredMemory` 对 Host 缓冲区的寻址支持 |
| `mooncake-store/include/client_service.h` / `src/client_external_store.cpp` | 新增 `Client::BatchPutExternal*Async`、`BatchRemoveExternalAsync` 及任务句柄封装 |
| `mooncake-store/src/client_service.cpp` | `Client::Put` / `BatchPut` / `Remove` / `BatchRemove` 接入原生与外存双写及独立删除，统一 `CompleteExternalPut` / `CompleteExternalRemove` |
| `mooncake-store/include/real_client.h` / `src/real_client.cpp` | 扩展 `PutSessionEntry`；实现 `external_only` 仅写外存回退、分目标错误追踪、失败原生副本 `PutRevoke` 与 `ExternalTransferRequests` 复用 |
