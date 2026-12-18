# ASU整体流程

```
vLLM connector  ── self.store.xxx() ──┐
                                      │
UcmKVStoreBaseV1 (Python ABC, ucmstore_v1.py)   ← 统一 Python 接口
  ├─ lookup / lookup_on_prefix / prefetch       查询族
  ├─ load / dump            (传 torch tensor)
  ├─ load_data / dump_data  (传 device addr)    搬运族
  └─ wait / check                                任务族
        │  self.store_.xxx() (pybind11)
PipelineStore (pipeline_store.py.cc)
        │  StoreBack()->xxx()
StoreV1 (C++ ABC, ucmstore_v1.h)                ← 统一 C++ 接口
  ├─ Lookup / LookupOnPrefix / Prefetch         查询族
  ├─ Load / Dump                                 搬运族
  └─ Check / Wait                                任务族
        │
AsuStore (asu_store.cc, libasustore.so)         ← 其中一个实现
  ├─ Lookup/LookupOnPrefix → BuildBlockKeys → backend_->Query
  └─ Load/Dump              → Submit → BuildKvBuffers → backend_->LoadAsync/StoreAsync
```

# ASU Key 全流程梳理

本文梳理 KV cache **key** 从 vLLM-Ascend 一路到 ASU kvprotocol 线上字节、再到结果回填的完整流转过程,覆盖组合、拆分、形态转换的每个节点。

---

## 0. 架构分层

整条链路跨越两层抽象,边界清晰:

```
vLLM connector (Python)
    │  self.store.xxx()
UcmKVStoreBaseV1  (Python ABC, ucm/store/ucmstore_v1.py)        ← 统一 Python 接口
    │  self.store_.xxx() (pybind11)
PipelineStore     (C++ binding, ucm/store/pipeline/cpy/pipeline_store.py.cc)
    │  StoreBack()->xxx()
StoreV1           (C++ ABC, ucm/store/ucmstore_v1.h)            ← 统一 C++ 接口
    │
AsuStore          (libasustore.so, ucm/store/asu/cc/asu_store.cc) ← Store→Transport 桥接
    │  backend_->xxx()
AsuBackend (client 模式 / transport 模式)
    │
AsuClient         (ucm/transport/kv/asu/client/)  ← router + view + 多 transport
    │
AsuTransport      (ucm/transport/kv/asu/trans/)   ← IoScheduler + kvprotocol + 连接
    │
TransProvider     (Fake / AIV / AICPU)            ← 真实 HCOMM 在外部容器
```

> **client 模式**:走 `AsuClient` + Router + 多 transport(本文主链路)。 **transport 模式**:单 `AsuTransport` 直连,旁路 Router(`asu_store.cc:274-335`)。
> 配置项 `asu_mode` 决定。

---

## 1. "Key" 概念辨析

整条链路上 "key" 是重载词,务必分清:

|                  |                            |                                         |                      |
| ---------------- | -------------------------- | --------------------------------------- | -------------------- |
| **概念**           | **类型**                     | **含义**                                  | **出现阶段**             |
| `ucm_block_ids`  | `list[bytes]`（16B MD5）     | vLLM 侧内容寻址块键,前缀链式哈希                     | Python 阶段            |
| `BlockId`        | `std::array<std::byte,16>` | C++ Store 层 16B 块哈希,与上者同构               | AsuStore 阶段          |
| `CacheKey`       | `std::string`（8B）          | Transport 层不透明键字符串,**8 字节**             | AsuClient→kvprotocol |
| `vllm_block_ids` | `list[int]`                | HBM paged-block 整数下标,**不是内容键**,只用来取设备指针 | Python 阶段            |
| `shard_index`    | `int`                      | 层 id（layerwise）或 0,随 key 走,**不是键本身**    | Python→AsuStore      |

> 全仓不存在 `router_key` 一词。Router 只认 `CacheKey` 这个 opaque 字符串。

---

## 2. 完整调用链

缩进表示调用嵌套,`★` 标注 key 形态变化 / 拆分重组点。行号见各文件。

### 阶段 A — Python:Key 诞生与拆分（vLLM connector）

```
UCMDirectConnector.get_num_new_matched_tokens(request, num_computed)  ── ucm_connector.py:415
│  每个 request 进来时,生成完整 16B 块键链,查外部命中,存 requests_meta
├─→ generate_hash(block_size, token_ids, parent_hash)  ── :300
│      按 block_size 步长遍历 token,链式产出 list[16B];尾块不满丢弃
│   → RequestHasher.__call__(input_data)  ── :183
│         md5(meta_bytes + pickle(input)) → 16B
│         meta = f"{model}:{tp_size}:{dtype}:{rank_id}"  (:180)
│   └─→ request_hasher("UCM_HASH_SEED")  ── :265  (链头锚点 seed)
│
├─→ store.lookup_on_prefix(external_block_ids)  ── :452  [查询路径,见阶段A']
│      调度器问外部存了多少前缀块(只传 16B keys,无地址)
│
UCMDirectConnector.build_connector_metadata(scheduler_output)  ── :549
│  从调度输出取 vllm_block_ids(整数块号),与 ucm_block_ids(16B)配对
└─→ _generate_dispatch_meta(req_meta, num_scheduled_tokens, vllm_block_ids)  ── :501
       切 LOAD/DUMP:ucm_block_ids 按 [hbm_hit:total_hit] / [start:end] 切片
       返回 RequestDispatchMeta(load_block_ids, dump_block_ids)
       ★ key 拆分点1:一个 request 的块键列表被切成"要拉的"和"要写的"两段
```

**DUMP 路径（跨 request 合并）:**

```
UCMDirectConnector.wait_for_save()  ── :698
│  遍历 metadata.request_meta,extend 累积所有 request 的 dump 块 → total_ucm_block_ids
│  (LOAD 路径相反:start_load_kv :609 循环内每 request 单独调)
└─→ self.store.dump_data(total_ucm_block_ids, shard_indexs, total_ptrs, event_handle)  ── :734
       Python store 接口;传 16B keys + shard index + 设备地址 + event
       ★ 此处是 Python→C++ 边界,后面 key 进入 BlockId 世界
```

**A'. 查询路径（对比,不搬数据）:**

```
store.lookup_on_prefix(block_ids) → PipelineStore.LookupOnPrefix → AsuStore::LookupOnPrefix (:385)
   → BuildBlockKeys (:670, 只造 key) → backend_->Query(PREFIX, 广播所有 ASU)
```

---

### 阶段 B — Python→C++ 边界:三数组 zip 成 Shard

```
UcmPipelineStore.dump_data(block_ids, shard_index, src_addr, prerequisite)  ── pipeline/connector.py:146
│  把 16B keys 拼成 flat np.uint8 buffer,调 pybind
└─→ self.store_.Dump(ids, indexes, addrs, prerequisite_handle)  ── :151  (pybind11)

PipelineStore::Dump(ids, indexes, addrs, prerequisite_handle)  ── pipeline_store.py.cc:146
└─→ MakeTaskDesc(ids, indexes, addrs)  ── :73
       BufferArrayView 把 flat buffer 按 16B 步长还原
       zip 三数组 → vector<Shard>{owner=BlockId(16B), index, addrs}
       ★ key 组合点:三组分离数组拼成结构化记录
└─→ StoreBack()->Dump(TaskDesc)   (进 AsuStore)
```

---

### 阶段 C — AsuStore:16B BlockId → 8B CacheKey + fanout（libasustore.so）

```
AsuStore::Dump(task)  ── asu_store.cc:419
│  WaitPrerequisiteEvent 等 event;调 Submit(task, &AsuBackend::StoreAsync)
│  (Load :414 → Submit(task, &AsuBackend::LoadAsync))
│
AsuStore::Submit(task, submit)  ── :681
├─→ BuildKvBuffers(task)  ── :695
│     每个 Shard × tensorSizes.size() 个张量 → KVBuffer
│     entry.key = MakeAsuKey(shard.owner)   (:714)  ← 同 block 各 tensor 共用一键
│     entry.buffer = {addr, size, memoryType}  (:716-718)
│     entry.offset = BuildTensorOffsets(shard.index)[tensorIndex]  (:721)
│     ★ key 拆分点2:1 个 16B BlockId → N 个 KVBuffer(同 8B key,不同 buffer)
│  │
│  ├─→ MakeAsuKey(block)  ── :58
│  │     HashAsuKey(block) → uint64 → 8B 小端 std::string
│  │     ★★★ key 形态转换:16B BlockId → 8B CacheKey
│  │  └─→ HashAsuKey(block)  ── :52  → BlockIdHasher (types.h:39, std::hash<string_view>)
│  │
│  └─→ BuildTensorOffsets(shardIndex)  ── :643
│        MLA(:603)/GQA(:614, 分 layerwise/非layerwise) 算每张量在 shard 内偏移
│
└─→ backend_->StoreAsync(entries, taskId)   (LoadAsync for LOAD)
      ClientBackend(:247)/TransportBackend(:310) 透传
      ★ client 模式 → AsuClient;transport 模式 → 单 AsuTransport(旁路 router)
```

---

### 阶段 D — AsuClient:Router 按 ASU 分 subbatch

```
AsuClientImpl::StoreAsync(entries, taskId)  ── asu_client_impl.cpp:257
└─→ SubmitAsync(STORE, entries, taskId)  ── :374
   └─→ SubmitAsyncOnce(opType, entries, taskId, needRefresh)  ── :383
      │  建 ClientTaskContext,entryStatus 按 count 开槽
      │
      ├─→ ExtractEntryKeys(entries)  ── :81
      │     KVBuffer.key → vector<CacheKey>   (buffer 留原地)
      │
      ├─→ snapshot->router->RouteKeys(keys)  ── :404   ★ key 拆分点3
      │  │  返回 unordered_map<AsuId, vector<EntryIndex>>
      │  │
      │  └─→ Router::RouteKeys  ── router.cpp:134
      │        逐键 hash_(key) → RouteKey 选 owner → 按目的 ASU 分桶
      │     ├─→ RingHashRouter::RouteKey  ── :169   一致性哈希环 lower_bound
      │     ├─→ MaglevRouter::RouteKey  ── :227     lookupTable_[hash%size]
      │     ├─→ ContiguousBlockAffinityRouter::RouteKeys  ── :246  每 K 连续键绑同 ASU
      │     └─→ BatchTopKAffinityRouter::RouteKeys  ── :279  整批指纹选 TopK 子集再哈希
      │     (默认 hash = Crc32IEEE, router.cpp:37)
      │
      │  [循环 :413-421] 每条 (asuId, indices) → 一个 ClientSubTask
      │     subTask.entries = entries[index] (复制)
      │     subTask.originalIndices = index   ★ 片段回溯句柄
      │     ★ 无跨 request 合并:一次 submit = 一次 RouteKeys = N 个 subtask
      │
      ├─→ taskManager_.Submit(ctx, taskId)  ── :424  (注册,单调 TaskId)
      └─→ DispatchTask(ctx)  ── :514
            逐 subtask:transports[asuId]->StoreAsync(subTask.entries, subTask.transTaskId) ★★★★★
            (:531 LOAD→LoadAsync :529; DELETE→DeleteAsync :533)
            ★ client→transport 边界,每个 ASU 一个 transport task
```

---

### 阶段 E — AsuTransport:IoScheduler 切子批 + kvprotocol 打包

```
AsuTransportImpl::StoreAsync(entries, taskId)  ── asu_transport_impl.cpp:233
│  包 BatchView<KVBuffer>{data, size}  (零拷贝 view, transport_task_manager.h:76)
│  opType = BATCH_STORE
└─→ SubmitAsync(ctx, taskId)  ── :343   注册 task,入 executeQueue_

AsuTransportImpl::WorkerLoop  ── :368
└─→ ProcessTask(ctx)  ── :408
   │  CAS PENDING→INFLIGHT
   ├─→ SubmitTaskRequests(ctx, subBatchContexts)  ── asu_submit_flow.cpp:52
   │  │
   │  ├─→ IoScheduler::SplitForAsu(entries, opType)  ── io_scheduler.cpp:64
   │  │     SplitBatchView (:36) 按 110/254/256 切连续块
   │  │     每块 ScheduledIoBatch{BatchView}  ★ 键不复制,只改 view offset/size
   │  │     (GetSqeIoNum :80: load/store=110, delete=254, query=256)
   │  │
   │  └─→ [每子批] SubmitEntrySubBatchRequest  ── sqe_request.cpp:319
   │        (key 批: SubmitKeySubBatchRequest :338)
   │     ├─→ PrepareSubBatchRequest  ── :127
   │     │     AllocateRequestCid + AllocateSubBatchFlagBuffer (:84)
   │     ├─→ BuildSqeRequest  ── :284  分派
   │     │  ├─→ BuildBatchStoreRequest  ── :181
   │     │  │     KVBuffer.key/addr/mr_key/length → KvBatchStoreEntry  (:198)
   │     │  │     ★ key 从 BatchView 拷进 SqeRequest POD
   │     │  ├─→ BuildDeleteRequest  ── :243  → CopyKeys (:233) 深拷 key
   │     │  └─→ BuildBatchRetrieveRequest :208 / BuildExistRequest :258
   │     └─→ PackSubBatchRequest  ── :138   ★★★ key→wire 序列化
   │        ├─→ GetPackedSize  (16 + batch*9)*4 字节
   │        ├─→ sendBufferManager.Allocate  (HOST_PINNED 槽)
   │        └─→ ProtocolManager::PackRequest → KvBatchStoreProtocol::PackSqe  ── kv_protocol.cpp:424
   │              头 16 dword + 逐 entry:
   │           └─→ PackEntry(entry, base)  ── :538
   │                 memcpy(base+1, key.data(), min(size,8))   ★ 8B key 落进 dword[1..4]
   │                 (Delete: :901 落 dword[0..3]; 单条 Store: :164 落 target[12..15])
   │
   ├─→ AssignSubBatchConnections(subBatchContexts)  ── asu_transport_impl.cpp:384
   │     connManager_->SelectConnection  ── connection_manager.cpp:97
   │     ROUND_ROBIN/LEAST_LOADED,与 key 内容无关  (:224-269)
   │
   ├─→ BuildSubBatchSendBuffers  ── asu_submit_flow.cpp:111
   │     SendIoBatch{connection, sendSge.device_addr, flagBuffer.device_addr, length}
   │
   └─→ SendSubBatchBuffers  ── :164
      └─→ transProvider_->Send(ioBatches, kernelCount, quietCount)  ── :175
```

---

### 阶段 F — 服务端拆包存储（FakeTransProvider,真实 HCOMM 在外部）

```
FakeTransProvider::Send(ioBatches, ...)  ── fake_trans_provider.cpp:412
└─→ [逐 batch] CompleteFakeBackendRequest  ── :319
   │  asuId = request[1]; opcode = request[0]&0xFF
   ├─→ ReadBatchEntries  ── :195   (Delete/Exist: ReadKeyEntries :210)
   │     按 9-dword 步长逐条:entry.key = ReadKey(entry+1)
   │  └─→ ReadKey  ── :65   memcpy 16B,找首个 '\0' → string  (PackEntry 的逆)
   └─→ CompleteBatchStore  ── :221
      └─→ StoreBytes  ── :97   aclrtMemcpy D2H,写文件 <path>/asu-<id>/<FNV(key)>.bin
          (KeyFileName :73,FNV-1a 64bit → 16hex,仅文件命名,非协议)
   (CompleteBatchRetrieve :246 读回 H2D;CompleteDelete :271;CompleteExist :293)
   └─→ PackCqeHeader :162 + PackResultBuffer4Bit/1Bit :170/:180  写 flag buffer
```

---

### 阶段 G — 响应回传 + 结果按原位重组

```
AsuTransportImpl::PollTaskCompletions  ── asu_transport_impl.cpp:459
│  逐 PENDING 子批:D2H 拷 flag buffer (:481-514)
├─→ ProtocolManager::PollResponseCid  ── kv_protocol.cpp:1251  (cid = data[3]&0xFFFF)
├─→ UnpackResponse → KvProtocol::UnpackCqe  ── kv_protocol.cpp:30
│     cid = data[3]&0xFFFF; status = (data[3]>>17)&0x7FFF
│     UnpackResultBuffer4Bit/1Bit (:36-56)  解每键结果位图
└─→ FillEntryStatusFromCqeResult  ── asu_response_status.cpp:142
      位图 → StatusCode(KEY_NOT_FOUND/KEY_EXIST/...),按打包顺序写 entryStatus
   → BuildResult  ── asu_transport_impl.cpp:544  子批 entryStatus 顺序拼回 task 级

AsuClientImpl::PollTask  ── :551  /  WaitTaskContext  ── :636
└─→ [逐 subtask] 用 originalIndices 散回原位  (:608-612 / :736-740)
      ctx->entryStatus[originalIndices[i]] = subResult.entryStatus[i]
      ★ key 拆分点3 的逆:被拆散到多 ASU/多子批的结果,按原下标回填成有序向量
   全部 subtask 完成才完成;任一失败 → PARTIAL_FAILED (:615-623/:747-755)
```

---

## 3. key 形态变化总览

|        |                                                       |                                    |                               |
| ------ | ----------------------------------------------------- | ---------------------------------- | ----------------------------- |
| **阶段** | **函数**                                                | **key 形态变化**                       | **位置**                        |
| A      | `generate_hash` / `RequestHasher`                     | token → 16B 链式 MD5                 | `ucm_connector.py:300,183`    |
| A      | `_generate_dispatch_meta`                             | 16B 列表切 LOAD/DUMP 两段               | `:501`                        |
| B      | `MakeTaskDesc`                                        | flat bytes → `BlockId[16]` + Shard | `pipeline_store.py.cc:73`     |
| **C**  | **`MakeAsuKey`**                                      | **16B BlockId → 8B CacheKey**      | **`asu_store.cc:58`**         |
| C      | `BuildKvBuffers`                                      | 1 key → N KVBuffer（同 key 多 tensor） | `:695`                        |
| D      | `ExtractEntryKeys`                                    | KVBuffer.key → `vector<CacheKey>`  | `asu_client_impl.cpp:81`      |
| D      | `RouteKeys`                                           | 按 ASU 分桶（返回 index）                 | `router.cpp:134`              |
| E      | `BuildBatchStoreRequest`                              | CacheKey → SqeRequest.entry.key    | `sqe_request.cpp:181`         |
| **E**  | **`PackEntry`**                                       | **8B key → memcpy 进 wire dword**   | `kv_protocol.cpp:538`         |
| F      | `ReadKey`                                             | wire dword → string（逆）             | `fake_trans_provider.cpp:65`  |
| G      | `FillEntryStatusFromCqeResult` + `originalIndices` 散回 | 位图 → 原位结果向量                        | `asu_response_status.cpp:142` |

---

## 4. 拆分点与重组点

**四个拆分点:**

1. `_generate_dispatch_meta`（`ucm_connector.py:501`）— 一个 request 的块键列表切 LOAD/DUMP 两段
2. `BuildKvBuffers`（`asu_store.cc:695`）— 一个 16B BlockId fanout 成 N 个 KVBuffer（每张量一个,同 key）
3. `RouteKeys`（`router.cpp:134`）— 一次 submit 的键按目的 ASU 分成 N 个 ClientSubTask
4. `SplitForAsu`（`io_scheduler.cpp:64`）— 按协议单消息键数上限（110/254/256）切子批

**两个重组点:**

- `BuildResult`（`asu_transport_impl.cpp:544`）— 子批 `entryStatus` 顺序拼回 task 级
- `originalIndices` 散回（`asu_client_impl.cpp:608-612,736-740`）— 把各 subtask 结果按原下标回填成一个有序向量

---

## 5. BlockId 算法

**哈希器**（`ucm_connector.py:179-190`）:

```python
meta = f"{model}:{tensor_parallel_size}:{dtype}:{rank_id}"
def __call__(input_data) -> bytes:
    return md5(meta_bytes + pickle(input_data)).digest()   # 16 字节
```

**链式生成**（`generate_hash`,`:300-317`）:

```
parent = seed = request_hasher("UCM_HASH_SEED")    # :265 锚点
for 每个满块 block_N (tokens[N*K : (N+1)*K]):
    hash_N = request_hasher((parent, block_N_tokens_tuple))   # :312-313
    parent = hash_N                  # :315 链式:下一块以本块为父
    不满的尾块直接 break            # :308-309 不哈希
```

**block N 的 BlockId =** **`MD5(meta + pickle(BlockId_{N-1}, 本块tokens))`**,递推展开后含:

|                    |                              |                                 |
| ------------------ | ---------------------------- | ------------------------------- |
| **成分**             | **来源**                       | **作用**                          |
| 模型类型 `model`       | meta（`:180`）                 | 不同模型 KV 语义不同,不能撞                |
| `tp_size`          | meta                         | TP 并行度变了分片方式就变                  |
| `dtype`            | meta                         | bf16/fp8 同 token 产出 KV 字节不同     |
| `rank_id`          | meta                         | KV 按 TP rank 分片,各 rank 存不同 head |
| seed               | `"UCM_HASH_SEED"` 常量（`:265`） | 链头锚定                            |
| token 前缀（0..N-1 块） | `parent` 链式传递                | **前缀共享的核心**                     |
| 本块 token（N 块）      | `block_token_ids_tuple`      | 标识本块内容                          |

**目的**:让相同前缀的 request 复用已算好的 KV block。因为链式,block N 的 key 是 0..N 全部 token 的指纹 → `lookup_on_prefix` 顺着 key 链找最长匹配前缀。

**两个要点:**

1. **只哈希满块**（`:308-309`）:尾块不满不给 key,前缀命中对齐 block 边界。
2. **rank 两层命名空间**:调度侧用 `rank_id=0` 算 canonical key（`:264`）;worker 侧用 `tp_rank%tp_size` 重建 hasher（`:270-272`）,非 MLA 且 `tp_rank!=0` 时把 canonical key 再哈希一次（`:626-628,719-721`）变 rank 私有;MLA 跳过（单 latent,所有 rank 共享一键）。

---

## 6. Shard 结构

`Shard`（`ucm/store/detail/type/types.h:50-54`）是 Store 层的逻辑搬运单元:

```cpp
struct Shard {
    BlockId owner;            /* 16B 内容寻址键,标识哪个逻辑块 */
    std::size_t index;        /* 块内切片号 (layerwise=层号,直连=0) */
    std::vector<void*> addrs; /* 每张量一个设备地址 */
};
```

- **`owner`** → `MakeAsuKey` 折叠成 8B CacheKey（`asu_store.cc:714`）。同 owner 的所有 shard/tensor 共用一键。
- **`index`** → `BuildTensorOffsets(shard.index)`（`:643`）算每张量在 shard 内偏移;校验 `< ShardsPerBlock()`（`:601`=`blockSize/shardSize`）。直连传 `[0]*n`,layerwise 传 `[layer_id]*n`。
- **`addrs`** → `addrs.size()` 必须 `== tensorSizes.size()`（`:708`）;逐元素配对成 KVBuffer 的 buffer。

**生**: `MakeTaskDesc`（`pipeline_store.py.cc:73`）zip Python 三并行数组（ids/indexes/addrs）→ `vector<Shard>`。

**死**: `BuildKvBuffers`（`asu_store.cc:695`）把每个 Shard 拆成 `addrs.size()` 个 KVBuffer（同 8B key,不同 buffer/offset）。

---

## 7. Lookup vs Submit / Query vs Lookup

|               |                                                                     |                                                          |
| ------------- | ------------------------------------------------------------------- | -------------------------------------------------------- |
|               | **BuildBlockKeys 路（Query/Lookup）**                                  | **Submit 路（Load/Dump）**                                  |
| 目的            | 探测命中/规划                                                             | 实际搬 KV 字节                                                |
| 产出结构          | `vector<CacheKey>`（只有 8B key）                                       | `vector<KVBuffer>`（key+buffer+offset）                    |
| 输入            | `BlockId*+num`                                                      | `TaskDesc`（= `vector<Shard>`,含 addrs）                    |
| backend 调用    | `Query(keys, options)`                                              | `LoadAsync`/`StoreAsync(entries)`                        |
| 走的 kvprotocol | `KvExistRequest`（纯 key 批,16B/键,1-bit 结果）                            | `KvBatchStore/Retrieve`（key+buffer_addr+length,4-bit 结果） |
| router 行为     | PREFIX **广播所有 ASU 取 OR**（`asu_client_impl.cpp:188-213`）;PER_KEY 才路由 | 始终 `RouteKeys` 按键路由                                      |
| 返回            | 命中 bitmap / 前缀命中数（同步）                                               | `TaskHandle`（异步）                                         |
| 阶段            | 调度侧、命中前                                                             | worker 侧、执行期                                             |
| 谁调            | `get_num_new_matched_tokens`（`:452`）                                | `start_load_kv`/`wait_for_save`（`:633`/`:734`）           |

**"query" 和 "lookup" 的关系**:同一件事不同层叫法。StoreV1 层叫 `Lookup`/`LookupOnPrefix`,AsuClient/transport 层叫 `Query`。`Lookup` 内部就是调 `Query`,只是 `QueryMode` 不同:

- `Lookup` → `Query(PER_KEY)`:逐键查,路由每键,返回 bitmap
- `LookupOnPrefix` → `Query(PREFIX)`:广播所有 ASU 取 OR,返回最长前缀命中数（因为 8B 哈希后连续前缀块可能散在不同 ASU）

---

## 8. LOAD vs DUMP 调用粒度

|              |                                       |                                                      |
| ------------ | ------------------------------------- | ---------------------------------------------------- |
|              | **LOAD**                              | **DUMP**                                             |
| UCM→ASU 接口   | `LoadAsync(vector<KVBuffer>)` 批量      | `StoreAsync(vector<KVBuffer>)` 批量                    |
| router 收到的单位 | 8B CacheKey × 该 request 的 block × 张量数 | 8B CacheKey × **所有 request** 的 block × 张量数           |
| 批的来源         | **单个 request**                        | **当前调度步全部 request 合并**                               |
| 合并发生处        | 不合并（每 request 独立一次）                   | Python connector 层 `extend`（`:722-723`）,**非** ASU 内部 |

判断依据:`load_data`/`dump_data` 相对 `for` 循环的缩进。

- LOAD:`load_data` 在循环**内**（`:633`,12 空格）→ 每 request 一次
- DUMP:`dump_data` 在循环**外**（`:734`,与 `for` 同级）→ 整步一次

**ASU/Router 自身从不跨调用合并**。每次 `AsuClient::LoadAsync/StoreAsync` = 一个 `ClientTaskContext` = 一次独立 `RouteKeys`（`asu_client_impl.cpp:398-421`）。DUMP 的多 request 合并完全在 Python `wait_for_save` 里 `extend` 拼好,ASU 侧感知不到 request 边界。

---

## 9. 接口统一性

**统一**。上面有两层统一抽象:

- **C++** **`StoreV1`**（`ucmstore_v1.h:40-157`）:`Setup`/`Readme`/`Lookup`/`LookupOnPrefix`/`Prefetch`/`Load`/`Dump`/`Check`/`Wait`。AsuStore/PosixStore/FakeStore 等都实现它。
- **Python** **`UcmKVStoreBaseV1`**（`ucmstore_v1.py:41-204`）:`lookup`/`lookup_on_prefix`/`prefetch`/`load`(tensor)`/`dump`(tensor)`/load_data`(addr)`/`dump_data`(addr)`/`wait`/`check`。

vLLM connector 全程只对着 `self.store`（`UcmKVStoreBaseV1` 实例）调,换后端接口完全一样。

**"统一"的边界**:

1. 接口对象统一:都是 `StoreV1`/`UcmKVStoreBaseV1` 的方法。
2. 方法签名不统一:查询族只收 `block_ids`（没地址）;搬运族收 `block_ids+shard_index+addrs/tensors`。语义决定,非设计不统一。
3. Python 搬运族有两套:`load`（传 tensor）和 `load_data`（传 device addr）。connector 用 `load_data`（已 `extract_block_addrs`）;tensor 版给更上层用。

到 `AsuStore` 才分流:`Lookup* → BuildBlockKeys → Query`（只造 key）;`Load/Dump → Submit → BuildKvBuffers → LoadAsync/StoreAsync`（造 key+buffer）。

---

## 10. 要点速记

1. **16B 与 8B 的鸿沟在** **`AsuStore::MakeAsuKey`**（`asu_store.cc:58-66`）闭合:16B `BlockId` → `std::hash<string_view>` → `uint64` → 8B 小端 `std::string`,正好满足 kvprotocol `key.size()<=8`。
2. **前缀缓存语义在 16B 层**（链式 MD5）成立;8B 层已是哈希折叠,不再保证前缀链性。`LookupOnPrefix` 在 AsuStore 层用原始 16B `BlockId` 调 `Query(PREFIX)`（`:385-406`）实现,非靠 8B 字节前缀。
3. **"聚合 subbatch" 两处含义不同**:Router 按目的 ASU 聚成 `ClientSubTask`;IoScheduler 按协议上限切成 `ScheduledIoBatch`。全程无跨 request 合并。
4. **连接选择与 key 无关**（`connection_manager.cpp:97-113` round-robin）,路由全在 client 层;transport 不知 rank,只对一个 ASU endpoint。
5. **真实 HCOMM/AICPU 服务端与 Provider 不在本仓**——只有 `aicpu_sqe_pack_design.md` 和 `FakeTransProvider` 文件式模拟。
