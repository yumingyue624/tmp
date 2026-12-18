# Mooncake Store 写入与删除的 KVClient 适配设计

Mooncake Store 通过 External Store 后端将写入和删除扩展到 KVClient。普通写入按 key 合并原生与外部路径的结果。Put session 在多次范围写入之间维护每条路径的累计状态，并根据该状态提交或撤销原生副本。删除接口沿用原生结果作为调用方可见的返回值。

本设计对应 [Mooncake Put / Remove 集成](https://github.com/nrj868/Mooncake/pull/4)，复用已有的 [External Store 查询与读取集成](https://github.com/nrj868/Mooncake/pull/5) 所提供的后端初始化、任务守卫和内存注册能力。

## 1. 接口支持范围

| 接口 | KVClient 适配行为 | 返回语义 |
| --- | --- | --- |
| `Client::Put` / `Client::BatchPut` | 提交外部写入，执行原生写入，再等待外部任务 | 逐 key 任一侧写入成功即返回成功 |
| `RealClient::batch_put_session_start` | 申请原生副本。满足回退条件时创建仅外部会话 | 会话建立后返回成功，否则返回参数错误或原生预留错误 |
| `RealClient::batch_put_from_multi_buffer_ranges` | 按显式偏移向会话中仍可用的路径写入，并记录两侧的累计失败 | 逐 key 返回已写入字节数或错误 |
| `RealClient::batch_put_session_end` | 关闭写入口并等待在途传输，按会话状态提交或撤销原生副本。仅外部会话结束时清理本地记录 | 逐 key 返回原生提交结果、仅外部会话结果，或失败原生路径的处理结果 |
| `RealClient::batch_put_session_revoke` | 关闭写入口并等待在途传输。撤销原生预留副本并清理会话记录 | 原生撤销成功、副本已不存在或仅外部会话已清理时返回成功。其他撤销失败返回原生错误 |
| `Client::Remove` / `Client::BatchRemove` | 提交外部删除，执行原生删除，再等待外部任务 | 返回原生删除结果，外部错误记录到日志 |
| `Upsert` / `BatchUpsert`、`RemoveByRegex` / `RemoveAll` | 沿用原生路径 | 由原生接口决定 |

外部后端启用时，普通写入和范围写入使用已注册的源缓冲区。按偏移执行的原生 `BatchTransferWriteRanges` 由 `RealClient` 会话层与外部写入协调。

## 2. 普通 Put / BatchPut

通过参数校验后，Store Client 在原生写入前提交外部任务。单 key Put 通过批量后端入口提交一项。外部任务执行期间，原生路径完成副本预留、数据传输和提交。Store Client 随后通过任务守卫等待已受理的外部任务，并按输入 key 合并结果。

![普通 Put 的外部提交、原生写入与结果合并](assets/pr4-put-remove-design/put-dual-write.svg)

| 原生写入 | 外部写入 | 逐 key 返回值 |
| --- | --- | --- |
| 成功 | 成功、失败或无外部后端 | 成功。外部提交或完成失败时记录日志 |
| 失败 | 成功 | 成功 |
| 失败 | 提交失败、完成失败或无外部后端 | 原生错误 |

请求在提交前校验失败时，直接返回校验错误。KVClient 后端将每个 key 的多个 Slice 转换为 SDK 写入条目，并以逐 key 结果交回 Store Client。参见 [普通写入及结果合并](https://github.com/nrj868/Mooncake/blob/3fee6d1c4c445fdf3ef4133c91b7842ce32d80b7/mooncake-store/src/client_service.cpp#L2110)。

## 3. Put session

Put session 将副本预留、范围写入和原生副本提交拆为独立操作。RealClient 按 key 保存对象大小、原生副本描述、会话是否仅使用外部路径、两侧首次写入错误及在途传输计数。

![Put session 生命周期及原生与外部路径](assets/pr4-put-remove-design/put-session.svg)

### 3.1 会话建立与范围写入

- **Start。** 首先申请原生副本。申请成功且含内存副本时建立普通会话。申请失败或未获得内存副本时，启用外部后端且 key 非空、对象大小大于零的条目可创建仅外部会话并返回成功。未启用外部后端时返回原生申请错误，已申请但无内存副本时返回 `INVALID_REPLICA`。回退参数不合法时返回 `INVALID_PARAMS`。已获得但不满足条件的原生副本进入撤销流程。Start 返回成功表示会话已建立，外部 I/O 从范围写入阶段开始。
- **范围写入。** RealClient 校验会话可写性和各范围是否落在对象内，增加在途计数，再提交外部写入并执行原生范围传输。每侧只接收仍具备写入资格的条目。等待外部任务后，RealClient 按原始批次下标记录结果，并在释放在途计数前更新会话状态。
- **累计状态。** 同一条路径在会话内首次写入失败后，其错误会保留，后续范围跳过该路径。如果两条路径分别在不同范围失败，即使各次传输曾有一侧成功，会话也无法仅凭这些结果完成整对象写入。调用方负责传入对象所需的全部范围。

范围写入按 key 返回以下结果。外部提交失败和外部任务完成失败均记为该 key 的外部路径失败。

| 会话及本次范围写入状态 | 回退行为 | 逐 key 返回值 |
| --- | --- | --- |
| 原生范围传输成功且原生侧无累计错误 | 外部失败时保留原生路径，并记录外部错误 | 原生写入字节数 |
| 原生本次失败、此前已失败或仅外部会话，本次外部写入成功且外部侧无累计错误 | 由外部路径完成本次范围 | 本次外部 Slice 的总字节数 |
| 原生路径不可用且外部侧已有累计错误 | 后续范围跳过已失败的路径 | 优先返回已记录的原生错误，否则返回外部错误 |
| 未启用外部后端 | 仅执行原生范围传输 | 原生写入字节数或原生错误 |
| 输入数组不匹配、会话不存在或不可写、范围越界 | 拒绝对应请求或条目 | `INVALID_PARAMS` |

参见 [范围写入结果合并](https://github.com/nrj868/Mooncake/blob/3fee6d1c4c445fdf3ef4133c91b7842ce32d80b7/mooncake-store/src/real_client.cpp#L8392)。

### 3.2 End

End 将会话标记为不可写，并等待该 key 的所有在途范围写入结束。各 key 独立决策。

| 会话状态 | 原生副本处理 | 返回语义 |
| --- | --- | --- |
| 仅外部会话 | 清理本地会话记录 | 有累计外部错误时返回该错误，否则返回成功 |
| 存在原生副本，且未记录原生范围写入错误 | 向 Master 提交内存副本 | 原生提交失败时直接返回该错误。灵活双副本在内存提交成功后撤销未使用的 NoF 副本。NoF 撤销成功或副本已不存在时返回成功，其他撤销失败返回对应错误 |
| 已记录原生错误，外部路径无累计错误 | 撤销原生预留副本 | 撤销成功时返回成功，撤销失败时返回撤销错误 |
| 已记录原生错误及外部错误 | 撤销原生预留副本 | 返回原生写入错误。撤销失败时返回撤销错误 |

原生提交或撤销接口返回的结果数量与该次调用的 key 数量不一致时，相关条目返回 `RPC_FAIL`。End 的发布操作针对 Mooncake 原生副本。KVClient 数据在范围写入阶段提交。参见 [End 决策和副本提交](https://github.com/nrj868/Mooncake/blob/3fee6d1c4c445fdf3ef4133c91b7842ce32d80b7/mooncake-store/src/real_client.cpp#L8506)。

### 3.3 Revoke

Revoke 先关闭会话写入口并等待在途范围写入，再撤销原生预留副本。原生撤销成功或返回 `OBJECT_NOT_FOUND` 时清理本地会话并返回成功。其他撤销失败返回原生错误，并保留已关闭写入口的会话记录。仅外部会话在等待结束后清理本地记录并返回成功，已写入 KVClient 的范围仍由外部存储管理。参见 [Revoke 实现](https://github.com/nrj868/Mooncake/blob/3fee6d1c4c445fdf3ef4133c91b7842ce32d80b7/mooncake-store/src/real_client.cpp#L8636)。

## 4. Remove / BatchRemove

Store Client 按 key 提交外部删除后调用原生删除。原生路径使用 `force` 决定是否跳过读租约检查。外部删除独立提交，外部完成结果用于诊断，调用方收到原生删除的结果。

![外部删除、原生租约检查与返回值](assets/pr4-put-remove-design/remove.svg)

| 原生删除 | 外部删除 | 逐 key 返回值 |
| --- | --- | --- |
| 成功 | 成功、失败或无外部后端 | 成功。外部提交或完成失败时记录日志 |
| 失败 | 成功 | 原生错误。外部对象可能已删除，例如原生路径因有效租约返回 `OBJECT_HAS_LEASE` |
| 失败 | 提交失败、完成失败或无外部后端 | 原生错误 |

参见 [删除入口与外部结果处理](https://github.com/nrj868/Mooncake/blob/3fee6d1c4c445fdf3ef4133c91b7842ce32d80b7/mooncake-store/src/client_service.cpp#L3878)。
