---
title: 新版 ASU（kv_semantics）整体流程
tags:
  - ASU
  - kv_semantics
  - UCM
  - KVClient
repo: unified-cache-management (upstream/develop)
commit: 36281f98
updated: 2026-11
---

# 新版 ASU（`kv_semantics`）整体流程

> [!abstract] 代码基线与核心变更
> - **对应代码**：`unified-cache-management` `upstream/develop`，commit `36281f98`（2026-11），全文所有行号均以该 commit 为准确认。
> - **与老版核心差异**：客户端从 `ucm/transport/kv/asu/client` 迁移至 `kv_semantics/src/client`；`CacheKey` 从 `std::string` 改为 `std::array<std::byte, 8>`；`AsuClientImpl` / `AsuTransportImpl` 更名为 `kv::KvClient` / `kv::AsuTransport`；**不再存在 `PREFIX` 广播查询**。

---

## 0. 架构分层

```text
vLLM connector (Python)  ── self.store.xxx() ──┐
                                               │
UcmKVStoreBaseV1 (Python ABC, ucm/store/ucmstore_v1.py)     ← 统一 Python 接口
  ├─ lookup / lookup_on_prefix / lookup_on_reverse / prefetch   查询族
  ├─ load / dump            (传 torch tensor)
  ├─ load_data / dump_data  (传 device addr)                    搬运族
  └─ wait / check                                               任务族
        │  self.store_.xxx() (pybind11)
PipelineStore (C++ binding, ucm/store/pipeline/cpy/pipeline_store.py.cc)
        │  StoreBack()->xxx()
StoreV1 (C++ ABC, ucm/store/ucmstore_v1.h)                  ← 统一 C++ 接口
  ├─ Lookup / LookupOnPrefix / LookupOnReverse / Prefetch
  ├─ Load / Dump
  └─ Check / Wait
        │
AsuStore (libasustore.so, ucm/store/asu/cc/asu_store.cc)    ← Store→Client 桥接
  ├─ Lookup / LookupOnPrefix / LookupOnReverse → BuildBlockKeys → client_->QueryAsync
  └─ Load / Dump → Submit → BuildKvBuffers → client_->LoadAsync / StoreAsync
        │  client_->xxx()
kv::KvClient (kv_semantics/src/client/, kv_client_impl.cc)  ← Router + View + 多 Transport
        │
kv::AsuTransport (kv_semantics/src/trans/, kv_transport_impl.cc) ← IoScheduler + kvprotocol + 连接
        │
TransProvider (Fake / AIV / AICPU, kv_semantics/src/trans_provider/) ← 真实 HCOMM 在外部
```

> [!note] `asu_mode` 模式说明
> `asu_mode` 仍保留 `client` / `transport` 两种配置（`asu_store.cc:678-700`），但两者都会创建 `kv::KvClient`（`asu_store.cc:811-817`）。
> `transport` 模式仅要求 `asu_ids` 恰好为 1 个（`asu_store.cc:693-699`），实际等价于「单 transport 的 client」，Router 仍存在但始终落到唯一节点。

---

## 1. "Key" 概念辨析

| 概念 | 类型 | 含义 | 出现阶段 |
| :--- | :--- | :--- | :--- |
| `ucm_block_ids` | `list[bytes]`（16B MD5） | vLLM 侧内容寻址块键，前缀链式哈希 | Python |
| `BlockId` | `std::array<std::byte, 16>`（`ucm/store/detail/type/types.h:34`） | C++ Store 层块哈希，与上者同构 | `AsuStore` |
| `CacheKey` | `std::array<std::byte, 8>`（`kv_semantics/include/kv_types.h:39-40`） | Transport 层不透明键，**固定 8 字节** | `KvClient` → `kvprotocol` |
| `kv::Key` | `std::string`（`trans_types.h:37`） | Router 专用；由 `CacheKeyView` 把 8B 数组当作字符串视图（`trans_types.h:36-39`） | Router |
| `vllm_block_ids` | `list[int]` | HBM paged-block 整数下标，**不是内容键**，仅用于取设备指针 | Python |
| `shard_index` | `int` | 块内切片号；当前 connector 固定传 `0`（`ucm_connector.py:2557,2758`） | Python → `AsuStore` |
| `mrKey` | `std::optional<uint32_t>` | 已注册内存的 token；由 client 回填，随 SQE 下发（`kv_client_impl.cc:416-424`） | `KvClient` → `kvprotocol` |

> [!info] 命名辨析
> 全仓不存在 `router_key`；Router 只认 `kv::Key`（8 字节 `CacheKey` 的字符串视图）。

---

## 2. 完整调用链

缩进表示调用嵌套，`★` 标注 key 形态变化 / 拆分重组点。

### 阶段 A — Python：Key 诞生与拆分（vLLM connector）

```text
UCMDirectConnector.get_num_new_matched_tokens(request, num_computed)  ── ucm_connector.py:2161
│  每个 request 首次进入时生成完整 16B 块键链，并做外部命中查询
├─→ self.request_block_hasher(request)  ── :2178
│      RequestHasher.make_request_block_hasher 生成的闭包 ── request_hasher.py:124-164
│      只对满块哈希，尾块 break 丢弃 ── :142-145
│      链式：parent = MD5(meta + pickle((parent, tokens, extra_keys))) ── :153-160
│      meta = build_kv_hash_meta(vllm_config, rank_id) ── ucm_connector.py:155-174
│      ★ key 拆分点 0：multimodal 的 extra_keys 也参与本块哈希 ── request_hasher.py:147-152
│
├─→ self._lookup_all_stages(external_block_ids)  ── :2227-2233（查询路径，见阶段 A'）
│      只查 [lookup_start_block_num*cp_world_size :] 这一段
│
UCMDirectConnector.build_connector_meta(scheduler_output)  ── :2426
└─→ _generate_dispatch_meta(req_meta, new_tokens, vllm_block_ids)  ── :2367-2424
       查询段：ucm_block_ids[hbm_hit*cp : total_hit*cp]      ── :2395-2400
       落盘段：ucm_block_ids[start_idx*cp : end_idx*cp]      ── :2402-2409
       返回 RequestDispatchMeta(load_block_ids, dump_block_ids, dump_block_start)  ── :2420-2424
       ★ key 拆分点 1：一个 request 的块键列表被切成「要拉的」和「要写的」两段
```

**DUMP 路径（跨 request 合并）：**

```text
UCMDirectConnector.wait_for_save()  ── :2713
│  遍历 metadata.request_meta，extend 累积所有 request 的 dump 块 ── :2729-2749
│  MLA 先按 TP 切片：_get_rank_dump_blocks → _select_mla_dump_blocks
│       ── :1917-1925 / :1902-1915（即 slice(tp_rank, None, tp_size)）
│  非 MLA 且 tp_rank != 0 时把 rank0 key 再哈希一次 ── :2743-2747
│  (LOAD 路径相反：start_load_kv :2511 循环内每 request 单独调)
└─→ self._rank_consistency.submit_dump(self.store, ..., event_handle)  ── :2760
       → store.dump_data(...) ── rank_consistency.py:227-252
       ★ 此处是 Python → C++ 边界，后面 key 进入 BlockId 世界
```

**阶段 A' — 查询路径（对比，不搬数据）：**

```text
store.lookup_on_prefix(block_ids)
   → PipelineStore.LookupOnPrefix                         ── pipeline_store.py.cc:216
   → AsuStore::LookupOnPrefix                             ── asu_store.cc:352
   → QueryPrefix(:376) → BuildBlockKeys(:923)
   → client_->QueryAsync(keys) + Wait(:882-897)
   ★ 新版不再 PREFIX 广播：client 按 key 正常路由到各 ASU，
     再在 client Finalize 里按「原始下标顺序」算连续命中前缀（:232-238）
```

---

### 阶段 B — Python → C++ 边界：三数组 zip 成 Shard

```text
UcmPipelineStore.dump_data(block_ids, shard_index, src_addr, prerequisite)  ── pipeline/connector.py:180
│  16B keys 拼成 flat np.uint8 buffer；addrs 转 np.uint64 ── :187-192
└─→ self.store_.Dump(ids, indexes, addrs, prerequisite_handle)  ── :193 (pybind11)

PipelineStore::Dump(ids, indexes, addrs, prerequisite_handle)  ── pipeline_store.py.cc:253
└─→ MakeTaskDesc(ids, indexes, addrs)  ── :136-157
       BufferArrayView 按 16B / 8B 步长还原三数组
       zip 成 vector<Shard>{owner=BlockId(16B), index, addrs}
       ★ key 组合点：三组分离数组拼成结构化记录
       prereq / distribute_backend_load 挂到 TaskDesc 上（:246-248 / :257-258）
└─→ StoreBack()->Dump(TaskDesc)   (进 AsuStore)
```

> LOAD 对应 `load_data`（`pipeline/connector.py:160-178`）→ `PipelineStore::Load`（`:241-252`），多了 `prerequisite_handle` 与 `distribute_backend_load` 两个透传位。

---

### 阶段 C — `AsuStore`：16B `BlockId` → 8B `CacheKey` + fanout

```text
AsuStore::Dump(task)  ── asu_store.cc:482
│  → Submit(task, true)   (Load :474 → Submit(task, false))
│
AsuStore::Submit(task, store)  ── :533-562
├─→ BuildKvBuffers(task)  ── :933-963
│     每个 Shard × tensorSizes.size() 个张量 → 一个 KVBuffer
│     entry.key = MakeAsuKey(shard.owner)          ── :948（同 block 各 tensor 共用一键）
│     entry.buffer.region = {DEVICE, addr, size, deviceId}  ── :949-953
│     entry.buffer.handle = FindPersistentHandle(region)    ── :954
│     entry.offset = BuildTensorOffsets(shard.index)[t]     ── :945,958
│     ★ key 拆分点 2：1 个 16B BlockId → N 个 KVBuffer（同 8B key，不同 buffer）
│  │
│  ├─→ MakeAsuKey(block)  ── :94-100
│  │     HashAsuKey(:88-92) → uint64 → memcpy 进 8B 数组
│  │     ★★★ key 形态转换：16B BlockId → 8B CacheKey
│  │  └─→ BlockIdHasher（types.h:40-46，std::hash<std::string_view>）
│  │
│  └─→ BuildTensorOffsets(shardIndex)  ── :872-879
│        MLA(:821) / GQA(:832) / HMA(:861) 算每张量在 shard 内的偏移
│
└─→ client_->StoreAsync(entries, taskId, prerequisite)   ── :548
    │  (Load 走 client_->LoadAsync :549)
    │  prerequisite 内部做 Trans::Event(handle).Synchronize() ── :539-547
    └─→ ★ client → transport 边界：一次 client 调用 = 一次 RouteKeys = N 个节点任务
```

查询路径的 key 只到 `CacheKey` 为止：

```text
AsuStore::Lookup          ── :336-350 → QueryBlocks(:899-921)
AsuStore::LookupOnPrefix  ── :352-365 → QueryPrefix(:376-397)
AsuStore::LookupOnReverse ── :367-373 → QueryReverse(:399-422)
    三者都 BuildBlockKeys(:923-931) → client_->QueryAsync(keys) + Wait(:882-897)
    prefix 语义：client 返回 prefixHitKeys，AsuStore 转成 prefixHitKeys - 1（:395-396）
```

---

### 阶段 D — `KvClient`：Router 按 ASU 分 subbatch

```text
kv::KvClient::StoreAsync(entries, taskId, prerequisite)  ── kv_client_impl.cc:246
└─→ SubmitAsync(STORE, entries, taskId, prereq)  ── :393-456
   │  建 ClientTask，entryStatus 按 entries.size() 开槽 ── :425
   │  mrKey 由 registeredRegions_ 回填（调用方传入值被清掉）── :416-424
   ├─→ taskManager_.Submit(ctx, taskId) ── :427
   └─→ taskQueue_.TryPush(ctx) → WorkerLoop :513-540 → ClientTaskManager::Process :134

ClientTaskManager::Process  ── client/task/task_manager.cc:134
└─→ BuildTransportTasks(task)  ── :266-310
   │  1) 打散：snapshot->router->RouteKeys(keys)  ── :273-275
   │     keys 型(QUERY/DELETE) 用 ToRouterKeys(:52)，entries 型用 ExtractEntryKeys(:60)
   │     返回 unordered_map<NodeId, vector<EntryIndex>>
   │  2) 校验每个 nodeId 都有 transport ── :276-282
   │  3) 每个 nodeId 建一个 TransportTask ── :284-304
   │     原始下标记录在 transportTask->originalIndices（★ 片段回溯句柄）
   │     ★ key 拆分点 3：一次 submit 的键按目的 ASU 分成 N 个节点任务
   │  4) 清空父任务容器，remainingTransport* 置为节点数 ── :305-308
   └─→ DispatchTask(task)  ── :312-350
         逐节点：transport->Submit(transportTask)，注册 onComplete(taskIndex) ── :325-341
         任一下发失败 → CompleteUndispatchedTransportTasks 兜底回填 ── :345,207-228

Router 实现  ── client/router/router.cc
  Router::RouteKeys(:135-145)                         逐键 RouteKey → 按节点分桶
  RingHashRouter::RouteKey(:171-181)                  hash(key) 在环上 lower_bound
  MaglevRouter::RouteKey(:229-233)                    lookupTable_[hash % size]
  ContiguousBlockAffinityRouter::RouteKeys(:249-264)  每 K 连键绑同节点
  BatchTopKAffinityRouter::RouteKeys(:281-293)        整批指纹选 TopK 后再 hash
  CreateRouter(:323-340)                              按 RouterConfig.type 选择，默认 ring hash
  默认 hash = Crc32IEEE（:38-59）
```

**视图与刷新（新版关键机制）：**

```text
ViewServer::GetGlobalView              ── client/view/view_server.h:52 / view_server.cc:49,101
GlobalView{asuMap}                     ── client/view/view_server.h:38-44
KvClientImpl::BuildSnapshot            ── kv_client_impl.cc:598-639
   每个 asuId → BuildTransport(:641)（复用旧快照中的同 node transport :609-612）
   最后 CreateRouter(nodeIds, ...) 放进不可变 ViewSnapshot ── :627-637
RefreshView / RequestBackgroundRefresh ── :788 / :836
   任意 Wait 返回「需要刷新」状态时触发后台刷新 ── :279-282
   ★ 已提交任务持有自己的 ViewSnapshot（task_context.h:129），刷新不影响在途任务
```

---

### 阶段 E — `AsuTransport`：IoScheduler 切子批 + `kvprotocol` 打包

```text
kv::AsuTransport::Submit(transportTask)  ── trans/kv_transport_impl.cc:231-238
│  entryStatus.assign(节点条目数, OK)  ── :235
│  deadline = now + timeoutMs          ── :236
└─→ SubmitTask(:250-276) 注册 task，入 executeQueue_

AsuTransportImpl::WorkerLoop   ── :278-284
└─→ TransportTaskExecutor::Execute(task)  ── trans/task/trans_task_executor.cc:307-377
   │  CAS PENDING → INFLIGHT
   ├─→ PrepareTaskSubBatches(task, subBatchContexts)  ── trans/task/kv_submit_flow.cc:54-113
   │  │
   │  ├─→ IoScheduler::SplitForAsu(entries/keys, opType)  ── trans/task/io_scheduler.cc:64-78
   │  │     SplitBatchView(:37-52) 按 ioNum 切连续块
   │  │     每块 ScheduledIoBatch{BatchView}  ★ 键不复制，只改 view offset/size
   │  │     (GetSqeIoNum :80-90: LOAD/STORE=1, BATCH_*=110, DELETE=254, QUERY=256)
   │  │     运行时还会被服务端能力值压小 ── kv_transport_impl.cc:130-138
   │  │
   │  └─→ [每子批] BuildEntrySubBatchRequest  ── trans/proto/sqe_request.cc:351-374
   │        (key 批: SubmitKeySubBatchRequest :376-392)
   │     ├─→ entryStatus.assign(本子批长度, OK) ── :356 / :381
   │     ├─→ ValidateSqeMrKeys(:45-55) / PrepareSubBatchRequest(:125-136)
   │     │     AllocateRequestCid + AllocateSubBatchFlagBuffer(:83-99)
   │     ├─→ BuildSqeRequest(:308-347) 分派
   │     │  ├─→ BuildBatchStoreRequest    ── :169-194
   │     │  │     key/offset/addr/mr_key/length → KvBatchStoreEntry
   │     │  │     ★ key 从 BatchView 拷进 SqeRequest POD
   │     │  ├─→ BuildBatchRetrieveRequest :232-255
   │     │  ├─→ BuildDeleteRequest        :267-280 → CopyKeys(:257-265) 深拷 key
   │     │  └─→ BuildExistRequest         :282-296（sc 属性默认 true :292）
   │     └─→ PackSubBatchRequest  ── :139-160  ★★★ key → wire 序列化
   │            GetPackedSize → sendBufferManager.Allocate(HOST_PINNED)
   │            ProtocolManager::PackRequest → Kv*Protocol::PackSqe
   │
   ├─→ AssignSubBatchConnections  ── trans_task_executor.cc:286-305
   │     connManager_->SelectConnection ── conn/connection_manager.cc:118-131
   │     ROUND_ROBIN / LEAST_LOADED，与 key 内容无关（:265-321）
   │
   ├─→ BuildSubBatchSendBuffers  ── kv_submit_flow.cc:115-128
   ├─→ SendSubBatchBuffers       ── :130-167
   │     transProvider_->Send(ioBatches, kernelCount, quietCount)
   │
   └─→ 子批挂到 task，初始化 remainingSubBatchCount，TryFinalize ── trans_task_executor.cc:353-375
```

**Wire 协议布局（`trans/proto/kv_protocol.h:49-55`）：**

| 项 | 值 | 说明 |
| :--- | :--- | :--- |
| `kSqeDwordCount` | `16` | SQE 头固定 16 dword |
| `kBatchEntryDwordCount` | `9` | `BatchStore` / `BatchRetrieve` 每条 9 dword |
| `kKeyEntryDwordCount` | `4` | `Delete` / `Exist` 每条 4 dword |
| `kMaxBatchNumber` | `110` | 协议硬上限，超过直接拒绝（`kv_protocol.cc:467,601,667,792`） |

```text
BatchStore / BatchRetrieve 每条 entry：
  base[0]       = offset
  base[1..2]    = 8B CacheKey（memcpy）        ── kv_protocol.cc:552 / :742
  base[5..6]    = buffer_addr 低 / 高 32 位    ── :554-555
  base[7]       = (mr_key & 0xFF) << 24 | (length & 0xFFFFFF)
  base[8]       = (DptrType << 24) | (mr_key >> 8)

Delete / Exist 每条 entry：
  base[0..1]    = 8B CacheKey（memcpy）        ── :899 / :1050

单值 Store / Retrieve：
  target[12..13]= 8B CacheKey                  ── :179 / :318
```

---

### 阶段 F — 服务端拆包存储（`FakeTransProvider`；真实 HCOMM 在外部）

```text
FakeTransProvider::Send(ioBatches, ...)  ── fake_trans_provider.cc:667
└─→ [逐 batch] CompleteFakeBackendRequest  ── :604
   │  asuId = request[1]; opcode = request[0] & 0xFF
   ├─→ ReadBatchEntries  ── :151-165   (Delete/Exist: ReadKeyEntries :167-175)
   │     按 9-dword 步长逐条；entry.key = ReadKey(entry + 1)
   │  └─→ ReadKey  ── :77-93   memcpy 8B（PackEntry 的逆）
   └─→ CompleteBatchStore  ── :511-531
      └─→ StoreBytes  ── :386-427  aclrtMemcpy D2H，写文件
          <path>/asu-<id>/<FNV(key)>.bin（KeyFileName :95-115，仅文件命名）
   (CompleteBatchRetrieve :534-555 / CompleteDelete :557-575 / CompleteExist :577-602)
   └─→ PackCqeHeader(:117-149) + 4bit/1bit result buffer 写 flag buffer
```

---

### 阶段 G — 响应回传 + 结果按原位重组

```text
AsuTransportImpl::CompletionLoop  ── kv_transport_impl.cc:286-313
└─→ TransportTaskExecutor::Poll(task)  ── trans/task/trans_task_executor.cc:379-462
   │  逐未完成子批：读 flag buffer 里的 cid（:416-425，cid 必须匹配本子批）
   ├─→ ProtocolManager::UnpackResponse  ── kv_protocol.cc:1236
   │  └─→ Kv*Protocol::UnpackCqe  ── :561/:751/:902/:1053
   │        UnpackCqeBase(:30-34): cid = data[3] & 0xFFFF, status = (data[3] >> 17) & 0x7FFF
   │        4bit 结果位图(:36-45) / 1bit 结果位图(:47-56)
   │        Exist 额外取 existing_key_number = data[0] & 0xFFFF（:1057）
   ├─→ KvResponseStatusToSubBatchStatus  ── trans/utils/trans_task_utils.cc:104-137
   ├─→ FillEntryStatusFromCqeResult      ── :139-167
   │     子批 OK → QUERY 全 KEY_EXIST，其它全 OK
   │     QUERY + CHECK_RESULT_BUFFER + !sc → 前 existing_key_number 个命中
   │     其它 CHECK_RESULT_BUFFER → 逐项读 result_buffer 翻译
   └─→ CompleteSubBatch(:248-256) → remainingSubBatchCount--
       TryFinalizeFromSubBatches(:51-63) → BuildFinalStatus(:32-41)

TransportTaskManager::NotifyCompletion  ── trans/task/trans_task_manager.cc:65-84
└─→ BuildResult  ── :86-104   子批 entryStatus 按 vector 顺序拼回节点级
      ★ key 重组点 1

ClientTaskManager::CompleteTransportTask  ── client/task/task_manager.cc:168-205
└─→ [逐节点任务] 用 originalIndices 散回原位  ── :187-200
      task->queryResult.exists[originalIndices[i]] = result.queryResult->exists[i]
      task->entryStatus[originalIndices[i]]        = result.entryStatus[i]
      ★ key 重组点 2：被拆散到多 ASU / 多子批的结果按原下标回填成有序向量

ClientTaskManager::Finalize  ── :230-264
    QUERY 计算 prefixHitKeys（从 0 开始连续命中，遇 0 停）── :232-238
    任一节点任务失败 → PARTIAL_FAILED ── :254-256
```

---

## 3. Key 形态变化总览

| 阶段 | 函数 | Key 形态变化 | 源码位置 |
| :--- | :--- | :--- | :--- |
| A | `RequestHasher.__call__` | 任意对象 → `MD5(meta + pickle)` 16B | `request_hasher.py:115-122` |
| A | `make_request_block_hasher` | token 前缀链 → `list[16B]`，只满块 | `request_hasher.py:124-164` |
| A | `_generate_dispatch_meta` | 16B 列表切 LOAD / DUMP 两段 | `ucm_connector.py:2367-2424` |
| B | `MakeTaskDesc` | flat bytes → `BlockId[16]` + `Shard` | `pipeline_store.py.cc:136-157` |
| **C** | **`MakeAsuKey`** | **16B `BlockId` → 8B `CacheKey`** | **`asu_store.cc:94-100`** |
| C | `BuildKvBuffers` | 1 key → N `KVBuffer`（同 key 多 tensor） | `asu_store.cc:933-963` |
| D | `ToRouterKeys` / `ExtractEntryKeys` | `CacheKey` → `kv::Key`（`string_view` 8B） | `client/task/task_manager.cc:52-66` |
| D | `RouteKeys` | 按 ASU 分桶（返回原始下标） | `client/router/router.cc:135-145` |
| E | `BuildBatchStoreRequest` | `CacheKey` → `SqeRequest.entry.key` | `sqe_request.cc:169-194` |
| **E** | **`PackEntry`** | **8B key → `memcpy` 进 wire dword** | **`kv_protocol.cc:548-559`** |
| F | `ReadKey` | wire dword → `CacheKey`（逆操作） | `fake_trans_provider.cc:77-93` |
| G | `FillEntryStatusFromCqeResult` + `originalIndices` 散回 | 位图 → 原位结果向量 | `trans_task_utils.cc:139-167` + `client/task/task_manager.cc:168-205` |

---

## 4. 拆分点与重组点

### 四个拆分点（与老版同构，位置与实现变化）

1. `_generate_dispatch_meta`（`ucm_connector.py:2367`）：一个 request 的块键列表切 LOAD / DUMP 两段。
2. `BuildKvBuffers`（`asu_store.cc:933`）：一个 16B `BlockId` fanout 成 N 个 `KVBuffer`（每张量一个，同 key）。
3. `RouteKeys`（`client/router/router.cc:135`）：一次 submit 的键按目的 ASU 分成 N 个节点任务。
4. `SplitForAsu`（`trans/task/io_scheduler.cc:64/72`）：按协议单消息键数上限（110 / 254 / 256）切子批。

### 两个重组点

- `TransportTaskManager::BuildResult`（`trans/task/trans_task_manager.cc:86`）：子批 `entryStatus` 按顺序拼回节点级。
- `originalIndices` 散回（`client/task/task_manager.cc:187-200`）：各节点任务结果按原下标回填成有序向量。

> [!warning] 新增隐式约束
> 子批是「连续切片视图」（`io_scheduler.cc:37-52`），因此「按 `vector` 顺序首尾拼接」等价于「按原数组顺序还原」。若该前提被破坏，结果重组将发生错位。

---

## 5. `BlockId` 算法

### 命名空间 `meta`（`ucm_connector.py:155-174`）

```text
{model}:{tp_size}:{dtype}:{rank_id}[:spec_method:spec_tokens][:sfa_c8=x:li_c8=y][:dcp=n][:layout=<digest>]
```

| 成分 | 来源 | 作用 |
| :--- | :--- | :--- |
| `model` | `:165` | 不同模型 KV 语义不同，防止碰撞 |
| `tp_size` | `:171` | TP 并行度变化导致分片方式变化 |
| `dtype` | `:172` | `bf16` / `fp8` 同 token 产出的 KV 字节不同 |
| `rank_id` | `:172` | KV 按 TP rank 分片，各 rank 存不同 head |
| `spec_method` / `spec_tokens` | `:157-162` | 投机解码影响 token 序列语义 |
| `sfa_c8` / `li_c8` | `:163-164` | 稀疏量化开关，改变 KV 字节布局 |
| `dcp` | `:166-167` | Decode Context Parallel 影响切分 |
| `layout` | `:168` | KV layout 源码摘要，布局变化时缓存失效 |

### 哈希器（`request_hasher.py:108-122`）

```python
class RequestHasher:
    def __init__(self, meta: str):
        self.meta_bytes = meta.encode("utf-8")
        self.seed = self("UCM_HASH_SEED")  # :113 链头锚点

    def __call__(self, input_data) -> bytes:
        input_bytes = input_data if isinstance(input_data, bytes) else pickle.dumps(input_data)
        return hashlib.md5(self.meta_bytes + input_bytes).digest()  # 16 字节
```

### 链式生成（`request_hasher.py:135-162`）

```text
parent = seed = hasher("UCM_HASH_SEED")
for 每个满块 block_N (tokens[N*K : (N+1)*K]):
    extra_keys = _generate_extra_keys(request, start, end, ...)     # :147-152
    parent = hasher((parent, tuple(tokens[start:end]), extra_keys)) # :153-159
    block_hashes.append(parent)
不满的尾块直接 break                                                 # :144-145
```

`block N` 的 `BlockId = MD5(meta + pickle(BlockId_{N-1}, 本块 tokens, extra_keys))`。递推展开后包含 `0..N` 全部 token 的指纹，因此 `lookup_on_prefix` 可按 key 链找最长匹配前缀。

> [!tip] 两个实现要点
> 1. **只哈希满块**（`request_hasher.py:144-145`）：尾块不分配 key，前缀命中对齐 block 边界。
> 2. **rank 命名空间**：worker 用 `tp_rank % tp_size` 建 hasher（`ucm_connector.py:1771-1774`）。非 MLA 且 `tp_rank != 0` 时把 canonical key 再哈希一次（`:2545-2548` 读、`:2743-2747` 写）；MLA 跳过该重哈希（单 latent，所有 rank 共享键），改按 TP 位置切 dump 记录（`:1902-1925`）。

---

## 6. `Shard` 结构

`Shard`（`ucm/store/detail/type/types.h:51-55`）是 Store 层的逻辑搬运单元：

```cpp
struct Shard {
    BlockId owner;            /* 16B 内容寻址键，标识哪个逻辑块 */
    std::size_t index;        /* 块内切片号（当前 connector 固定 0） */
    std::vector<void*> addrs; /* 每张量一个设备地址 */
};
```

- **`owner`**：经 `MakeAsuKey` 折叠成 8B `CacheKey`（`asu_store.cc:948`），同 owner 的所有 shard / tensor 共用一键。
- **`index`**：经 `BuildTensorOffsets(shard.index)`（`asu_store.cc:872-879`）计算每张量在 shard 内偏移，并校验 `< ShardsPerBlock()`（`:939`、`:819` = `blockSize / shardSize`）。
- **`addrs`**：长度必须等于 `tensorSizes.size()`（`:942`），逐元素配对成 `KVBuffer` 的 buffer。

**生命周期**：
- **生**：`MakeTaskDesc`（`pipeline_store.py.cc:136`）将 Python 三并行数组（`ids` / `indexes` / `addrs`）zip 成 `vector<Shard>`。
- **死**：`BuildKvBuffers`（`asu_store.cc:933`）将每个 `Shard` 拆成 `addrs.size()` 个 `KVBuffer`（同 8B key，不同 buffer / offset）。

---

## 7. Lookup vs Submit / Query vs Lookup

| 维度 | `BuildBlockKeys` 路（Query / Lookup） | `Submit` 路（Load / Dump） |
| :--- | :--- | :--- |
| 目的 | 探测命中 / 规划 | 实际搬运 KV 字节 |
| 产出结构 | `vector<CacheKey>`（仅 8B key） | `vector<KVBuffer>`（`key` + `buffer` + `offset` + `mrKey`） |
| 输入 | `BlockId* + num` | `TaskDesc`（即 `vector<Shard>`，含 `addrs`） |
| client 调用 | `QueryAsync(keys)` + `Wait` | `LoadAsync` / `StoreAsync(entries)` + `Wait` |
| `kvprotocol` | `KvExistRequest`（纯 key 批，1-bit 结果 + `existing_key_number`） | `KvBatchStore` / `Retrieve`（`key` + `addr` + `length`，4-bit 结果） |
| router 行为 | **逐键正常路由，无广播**；前缀命中在 client 端按原序计算 | 始终 `RouteKeys` 按键路由 |
| 返回 | `QueryResult{exists, prefixHitKeys}`（同步等待） | `TaskId`（异步） |
| 阶段 | 调度侧、命中前 | worker 侧、执行期 |
| 调用方 | `get_num_new_matched_tokens`（`ucm_connector.py:2161`） | `start_load_kv` / `wait_for_save`（`:2511` / `:2713`） |

**"query" 与 "lookup" 的关系**：同一能力在不同层的命名。`StoreV1` 层称为 `Lookup` / `LookupOnPrefix` / `LookupOnReverse`，`KvClient` / transport 层称为 `Query`。三者最终均调用 `QueryAsync`：

- `Lookup` → `QueryBlocks`：逐键结果 → `vector<uint8_t>`（`asu_store.cc:899-921`）
- `LookupOnPrefix` → `QueryPrefix`：取 `prefixHitKeys`，转为 `prefixHitKeys - 1`（`:376-397`）
- `LookupOnReverse` → `QueryReverse`：从尾部往前找第一个命中（`:399-422`）

> [!warning] 与老版的重要差异
> 老版 `Query(PREFIX)` 是「广播所有 ASU 取 OR」；新版 client **没有** `QueryMode` / 广播逻辑（全仓检索不到），前缀命中完全由 client 在 `Finalize` 中按用户原始下标顺序扫描 `exists` 得到（`client/task/task_manager.cc:232-238`），因此单 key 路由错误或失败会直接截断前缀。

---

## 8. LOAD vs DUMP 调用粒度

| 维度 | LOAD | DUMP |
| :--- | :--- | :--- |
| UCM → ASU 接口 | `LoadAsync(vector<KVBuffer>)` 批量 | `StoreAsync(vector<KVBuffer>)` 批量 |
| router 收到的单位 | 8B `CacheKey` × 单个 request 的 block × 张量数 | 8B `CacheKey` × **所有 request** 的 block × 张量数 |
| 批的来源 | **单个 request** | **当前调度步全部 request 合并** |
| 合并发生处 | 不合并（每 request 单独一次） | Python connector 层 `extend`（`ucm_connector.py:2748-2749`），**非** ASU 内部 |

判断依据为 `submit_load` / `submit_dump` 相对 `for` 循环的缩进：
- **LOAD**：`submit_load` 在循环**内**（`:2558`）→ 每 request 一次。
- **DUMP**：`submit_dump` 在循环**外**（`:2760`，与 `for` 同级）→ 整步一次。

**`KvClient` / Router 自身从不跨调用合并**。每次 `client_->LoadAsync` / `StoreAsync` 对应一个 `ClientTask` 与一次独立 `RouteKeys`（`client/task/task_manager.cc:266-310`）。DUMP 的多 request 合并完全在 Python `wait_for_save` 中完成，ASU 侧感知不到 request 边界。

---

## 9. 接口统一性

接口**统一**，上层具备两层统一抽象：

- **C++ `StoreV1`**（`ucm/store/ucmstore_v1.h`）：`Setup` / `Readme` / `Lookup` / `LookupOnPrefix` / `LookupOnReverse` / `Prefetch` / `Load` / `Dump` / `Check` / `Wait`，`AsuStore` / `PosixStore` / `FakeStore` 等均实现该接口。
- **Python `UcmKVStoreBaseV1`**（`ucm/store/ucmstore_v1.py:41-230`）：`lookup`（`:68`）/ `lookup_on_prefix`（`:81`）/ `lookup_on_reverse`（`:98`）/ `prefetch`（`:122`）/ `load`（`:131`）/ `dump`（`:151`）/ `load_data`（`:171`）/ `dump_data`（`:194`）/ `wait`（`:216`）/ `check`（`:226`）。

vLLM connector 全程只面向 `self.store`（`UcmKVStoreBaseV1` 实例）调用，切换后端时接口保持一致。

**"统一"的边界**：
1. **接口对象统一**：均归属 `StoreV1` / `UcmKVStoreBaseV1` 方法。
2. **方法签名因语义而异**：查询族只收 `block_ids`（无地址）；搬运族收 `block_ids + shard_index + addrs / tensors`。
3. **Python 搬运族有两套**：`load`（传 tensor）与 `load_data`（传 device addr），connector 使用 `load_data`。

进入 `AsuStore` 后才发生分流：
- `Lookup*` → `BuildBlockKeys` → `QueryAsync`（只造 key）
- `Load` / `Dump` → `Submit` → `BuildKvBuffers` → `LoadAsync` / `StoreAsync`（造 key + buffer）

---

## 10. 内存注册（新版新增显式环节）

```text
AsuStore::Setup  ── asu_store.cc:287-331
└─→ RegisterKVCaches(registrations)  ── :432-470
    └─→ client_->RegisterRegions(regions, registeredRegions)  ── :450
        └─→ KvClientImpl::RegisterRegionsOnce  ── kv_client_impl.cc:295-391
              memoryProvider_->RegisterMemory → GetMemTokenId  ── :323-350
              再向其它 provider BindProviderRegions            ── :357-377
              最后登记 registeredRegions_（handle → tokenId）  ── :387-389

KvClientImpl::SubmitAsync  ── :416-424
    entry.mrKey = registeredRegions_[entry.buffer.handle].tokenId
```

因此 wire 上的 `mr_key` 并非由调用方填写，而是由 client 按注册表回填、transport 原样打包（`sqe_request.cc:189,250`）。

---

## 11. 与老版文档的差异清单

| 项 | 老版 | 新版（`36281f98`） |
| :--- | :--- | :--- |
| 客户端位置 | `ucm/transport/kv/asu/client/` | `kv_semantics/src/client/` |
| 客户端类 | `AsuClientImpl` | `kv::KvClientImpl`（`kv_client_impl.cc`） |
| 客户端入口 | `SubmitAsyncOnce` + 内联打散 | `ClientTaskManager::Process` / `BuildTransportTasks`（`client/task/task_manager.cc`） |
| `CacheKey` | `std::string`（8B） | `std::array<std::byte, 8>`（`kv_types.h:39-40`） |
| Router key | 直接用 `CacheKey` | `CacheKeyView` → `kv::Key`（`string_view` 8B，`trans_types.h:36-37`） |
| 前缀查询 | `Query(PREFIX)` 广播所有 ASU 取 OR | 无广播；逐键路由 + client 端按序算 `prefixHitKeys`（`task_manager.cc:232-238`） |
| transport 类 / 方法 | `AsuTransportImpl::StoreAsync` / `ProcessTask` / `PollTaskCompletions` | `AsuTransport::Submit` / `TransportTaskExecutor::Execute` / `Poll` |
| 子批构建 | `SubmitTaskRequests` / `SubmitEntrySubBatchRequest` | `PrepareTaskSubBatches`（`kv_submit_flow.cc:54`）/ `BuildEntrySubBatchRequest`（`sqe_request.cc:351`） |
| 单值 IO 上限 | LOAD / STORE = 110 | LOAD / STORE = 1（`io_scheduler.cc:82`）；`useBatchIoForSingleKey` 默认 `true`，会把单条升级成 BATCH 走 110（`kv_types.h:220-221`） |
| 查询 / 删除上限 | 由能力值决定 | 默认 `QUERY=256` / `DELETE=254`，并被服务端能力值压小（`kv_transport_impl.cc:130-138`） |
| 内存注册 | 隐含 | 显式 `RegisterRegions` + `KVBuffer.mrKey` 回填 |
| 视图刷新 | `AsuClient` 内部 | `ViewServer` + 不可变 `ViewSnapshot` + 后台刷新（`kv_client_impl.cc:598,788,836`） |
| hash meta | `model:tp:dtype:rank` 固定 4 段 | 追加 `spec` / `sparse c8` / `dcp` / `layout` 摘要（`ucm_connector.py:155-174`） |
| 多模态 | 无 | `extra_keys` 参与块哈希（`request_hasher.py:42-64,147-152`） |
| 空 block 过滤 | 无 | `_skip_null_vllm_blocks`（`ucm_connector.py:288-312,2528,1923`） |
| CP / MLA 切分 | 简单按 `tp_rank` 重建 hasher | 增加 `cp_world_size` 乘法（`:2227-2259`）与 MLA TP 位置切片（`:1902-1925`） |
| 错误聚合 | `PARTIAL_FAILED` | 一致：子批任一失败 → 节点 `PARTIAL_FAILED`（`trans_task_manager.cc:32-41`）→ 任一节点失败 → client `PARTIAL_FAILED`（`task_manager.cc:254-256`） |

---

## 12. 要点速记

> [!summary] 核心机制速查
> 1. **16B 与 8B 的鸿沟在 `AsuStore::MakeAsuKey` 闭合**（`asu_store.cc:94-100`）：16B `BlockId` → `std::hash<string_view>` → `uint64` → `memcpy` 成 8B `CacheKey`，满足 `kvprotocol` 固定 8 字节 key（`kv_types.h:39-40`）。注意 `std::hash` 属实现定义，跨 `libstdc++` 版本不保证稳定。
> 2. **前缀缓存语义仅在 16B 层成立**（链式 MD5 + 满块）：8B 层已完成哈希折叠，不再保留前缀链性。`LookupOnPrefix` 在 client 层依靠「原始下标顺序 + `exists` 连续命中」计算，不依赖字节前缀。
> 3. **"聚合 subbatch" 的两层含义**：Router 按目的 ASU 聚成节点级 `TransportTask`；`IoScheduler` 按协议上限切成 `ScheduledIoBatch`。全程无跨 request 合并。
> 4. **连接选择与 key 无关**（`connection_manager.cc:118-131`，round-robin / least-loaded）：路由完全在 client 层完成；transport 不感知 rank，只面向单个 ASU endpoint。
> 5. **回填依赖两份顺序约定**：子批必须是对节点数组的连续切片（`io_scheduler.cc:37-52`），节点任务必须携带 `originalIndices`（`client/task/task_manager.cc:284-304`）；任意一处顺序被破坏都会导致 `entryStatus` / `queryResult.exists` 错位。
> 6. **真实 HCOMM / AICPU 服务端与 Provider 不在本仓**：本仓仅包含 `fake_trans_provider`（文件式模拟）与 `aiv` / `aicpu` 的 SQE / HCCL 适配层。
