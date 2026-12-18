# PR #4：vLLM-Ascend → Mooncake → KVClient 文件 fake backend 端到端交接

记录日期：2026-10-28。本文记录本地代码检查结果和下一阶段执行计划；尚未启动远端推理或完成硬件端到端测试。

## 1. 目标和验收标准

用真实模型、真实 NPU 和真实推理请求验证以下链路：

```text
vLLM-Ascend / AscendStoreConnector
  → MooncakeBackend.batch_put_from_multi_buffers
  → Mooncake C++ Client / KvClientBackend
  → UCM 仓库 kv_semantics 提供的 libkv_client.so
  → SDK 内置 FakeTransProvider
  → NPU HBM ↔ Host ↔ 本地文件
```

fake 的是 ASU 存储端；NPU 上的 KVCache、SDK 请求及协议处理、文件读写必须真实执行。此链路不经过 UCM 的 `AsuStore` 封装，也不是 DramPool/DramStore 链路。

| 阶段 | 必须提供的证据 |
|---|---|
| A：推理触发外部写入 | 请求完成；HBM 注册成功；SDK Store/BatchStore 和 Wait 成功；本次运行的文件被实际创建/更新；记录 key、offset、length |
| B：外部回读后推理 | A 通过；排除原生内存和进程内缓存命中；证明调用 SDK Load/BatchLoad、从文件回填 HBM，并继续完成推理 |
| C：多分片/分层 | A、B 基础上验证 TP/head 分组、layerwise、部分区间就绪及并发，检查各区间不重叠、读取数据正确 |

HTTP 200、生成文本正常、第二次请求更快，都不能单独证明外部路径成功。Put 的现有语义是任一端成功即可返回成功，外部提交失败时仍可能依靠原生内存完成推理。

## 2. 代码、分支和本地状态

| 项目 | 当前信息 |
|---|---|
| PR | https://github.com/yumingyue624/Mooncake/pull/4，Draft |
| PR 分支 | `feat/kvclient-backend-integration` |
| PR 基线分支 | `kvclient-external-store-base` |
| 同事基线 | `2d8453e7cc8f506e33d7d223a8391afff61d43f6`，来自 ayaka836/Mooncake 的 `kvclient-external-store` |
| Mooncake 当前提交 | `eac74ed778485b6a8f89c0eeec7ec92d441a02df` |
| 主工作区 | `D:\workspace\Mooncake`，已经切到 PR 分支，本文生成时工作区干净 |
| UCM 本地参考 | `D:\workspace\unified-cache-management`，`develop`，`33b59e53b164acb0da481834efca2e706b2ce027` |
| vLLM-Ascend 本地参考 | `D:\workspace\vllm-ascend`，`main`，`6961e480e76330fb44b783339f8b5691731b3301` |
| vLLM 本地参考 | `D:\workspace\vllm`，`main`，`428b988c98a0dee06c47d4a70858317b60169461` |

后三个提交只是检查源码时的快照，不代表这组三方版本已验证兼容。下一 session 需重新检查远端实际安装版本、源码位置和 PR 最新 SHA。

其他工作区：`D:\workspace\mooncake-kvclient-rework` 当前 detached；`mooncake-external-store-pr` 是旧 PR #3；`mooncake-kvclient` 是另一条实现。测试 PR #4 时不要选错目录。

主工作区切换前的旧修改及笔记保存在 stash：

```text
e50962174cafb11f57a74cbc6cbf313c12df7e7b
On kv-device-client-port: before-switch-to-pr4-kvclient-backend-integration
```

该 stash 包含旧版 backend、构建和测试修改以及资料文件，不要整体应用到 PR #4。UCM 工作区有大量未跟踪资料，vLLM-Ascend 也有未跟踪笔记；同步前检查状态，使用独立测试 checkout。

## 3. 当前实现和关键约束

### 3.1 已实现

- Client 通过基类 `ExternalStoreBackend` 调用配置选择的 backend；实现类为 `KvClientBackend`。
- Put/BatchPut、Upsert/BatchUpsert：先提交外部任务，再执行原生写，最后通过公共 Wait 获取结果；逐 key 合并，任一端成功即成功。
- Remove/BatchRemove：先提交外部删除，再执行原生删除和外部 Wait；返回原生结果。`force` 只影响原生租约检查。
- 读写共用同事的 `SaveTask`、`Wait(TaskHandle)` 和 SDK 实例。写侧没有单独的 Wait 接口或任务表。
- 同事基线的 `memory_idle_`、`active_loads_` 及读/注册相关实现保留；写侧不新增计数操作。
- 配置解析在私有 `ParseLayoutConfig`；批量写入准备拆为 `ResolveStoreLayout`、`FindRegisteredMemory`、`AppendStoreEntries`。

### 3.2 key 与布局

当前支持的 AscendStore 字符串格式：

```text
普通：model@pcp0@dcp0@head_or_tp_rank:0@pp_rank:0@chunk_hash
分层：model@pcp0@dcp0@head_or_tp_rank:0@chunk_hash@3
```

分层格式末尾直接是数字，没有 `layer:` 前缀，也不带 PP rank；当前按 PP=1、p=0 处理。

配置布局后，外部 key 的哈希输入为 `tenant + '\0' + model_name + '\0' + chunk_hash`，执行 XXH64(seed=0)，用 `XXH64_canonicalFromHash` 编码为 8 字节。rank、layer 不进入对象身份。

```text
offset = ((((p*C+c)*D+d)*N+l)*H+h)*S + 本层数据内偏移
布局   = [PP][PCP][DCP][layer][KV group][S bytes]
```

- `N` 在当前普通模式下必须等于实际层数；各层数据等长，输入按 layer 顺序排列。
- 普通模式的单层有效长度为本次所有 Slice 总长度除以 N；分层模式为本次总长度。
- `S` 是每层每组预留容量，不等于实际传输长度；有效数据须不超过 S。
- 传输描述按层边界和协议上限拆分，不复制或补齐源 payload；offset、传输长度检查 512 B 对齐。
- 当前初始化拒绝 PP≠1，以及预留对象容量大于 2^32 字节的布局。
- 不配置全部布局字段时保留原有完整字符串 key/offset=0 路径；这不等于多 buffer 布局已经正确。

### 3.3 必须优先处理的接线缺口

| 缺口 | 已核对的现状 | 下一步 |
|---|---|---|
| connector 配置转发 | AscendStore 的 `MooncakeStoreConfig` 只读取原有字段，setup 调用未传 backend options | 在测试分支最小补齐读取、转发和参数日志；仅修改 JSON 不生效 |
| HBM 注册未进入 SDK | connector 的 `register_buffer(ptrs,lengths)` 只调用 `global_te.register_buffer` | 确认真实 HBM 地址经 `store.register_buffer(ptr,size)` → Client::RegisterLocalMemory → backend；检查 TE 重复注册是否允许，避免机械双注册 |
| 新布局读 offset | `GetBatchAsync` 仍按目标 Slice 容量累加 offset，未使用新的 p/c/d/l/h 布局 | 单组、无槽内空隙时可验证退化布局；多分组或有空隙时须与同事对齐适配 |
| 查询粒度 | `BatchExistsAsync` 查询合并后的对象是否存在 | layer/TP 只完成一部分时，不能把整个 block 宣告可读；否则其他层/分片可能因 exists 命中而跳过 Store |
| 实际对象长度 | 现有读路径仍依赖请求长度，结果大小来自成功 Slice 长度累加 | 区分目标容量与真实数据长度，核对模型及 connector 的请求范围 |
| fake 文件跨进程写 | key 锁是进程内锁；不同 SDK 进程可能并发创建同一文件 | 先单进程/单分片验证，再检查文件首次创建、覆盖、并发 offset 写入及部分文件可见性 |

SDK `StoreAsync` 不传 eventHandle；AscendStore 发送线程在调用后端前同步其 ready event。调试时保留现有就绪同步，不另造异步前置事件接口。

## 4. 运行环境和构建

### 4.1 先盘点环境

远端操作前读取本机 skill：

```text
C:\Users\Xuuuuuun\.codex\skills\ascend-container-test\SKILL.md
```

该 skill 记录了 `root@110.138.0.3:22` 的连接方式和凭据。不要把凭据复制进交接文档、日志或 Git。

可供检查的既有容器：`ymy_ascend_test`（ASU/CANN 9.1 参考环境）、`codex_drampool_cann851`（DramPool 8.5.1 环境）。本文未连接远端，容器、模型和空闲设备均需重新确认。此任务不能直接套用 DramPool 的 A2 兼容补丁。

首先记录：NPU 型号和空闲卡、驱动/CANN/torch/torch-npu/ATB、vLLM 和 vLLM-Ascend 版本、模型路径、容器挂载和空闲端口。选一套能完成原生 vLLM-Ascend 推理的兼容组合，再引入本 PR。

首轮建议：普通同构注意力模型，单 NPU，TP=PP=PCP=DCP=1，普通非分层模式，eager，固定 block size。不要用 MLA、混合注意力和多进程聚合同时起步。

### 4.2 SDK fake provider

主要源码：

```text
UCM/kv_semantics/src/trans_provider/fake/fake_trans_provider.cc
UCM/kv_semantics/src/client/utils/config_utils.cc
UCM/kv_semantics/kv_test/scripts/fake_backend_common.sh
UCM/kv_semantics/kv_test/scripts/test_fake_backend_single_asu.sh
```

独立构建模板，变量须根据盘点结果设置：

```bash
cmake -S "$UCM_ROOT/kv_semantics" -B "$UCM_BUILD" \
  -DCMAKE_BUILD_TYPE=Debug -DRUNTIME_ENVIRONMENT=ascend \
  -DASCEND_ROOT="$ASCEND_ROOT" \
  -DBUILD_KV_CLIENT_PROVIDER_FAKE=ON \
  -DBUILD_KV_CLIENT_PROVIDER_AICPU=OFF \
  -DBUILD_KV_CLIENT_PROVIDER_AIV=OFF -DBUILD_UNIT_TESTS=OFF
cmake --build "$UCM_BUILD" --target kv_client kv-test -j4
```

必须使用 `RUNTIME_ENVIRONMENT=ascend` 才是在真实 HBM 上执行 `aclrtMemcpy`，不能用 simu memcpy 替代设备验证。确认产物 `libkv_client.so`、`libkv_transport.so` 及依赖均被当前进程加载。

先运行仓库已有的 `test_fake_backend_single_asu.sh`（设置 `KV_TEST_BIN`）。它只证明 SDK 基础链路，不证明 vLLM 请求已经走通。

### 4.3 Mooncake

沿用所选 Ascend 环境有效的 Mooncake 构建参数，追加：

```text
-DSTORE_USE_KVCLIENT=ON
-DKVCLIENT_INCLUDE_DIR=<UCM_ROOT>/kv_semantics/include
-DKVCLIENT_LIBRARY=<本次构建的 libkv_client.so 绝对路径>
```

按实际环境启用 Ascend 传输和指针识别所需选项；不能只有上述三个选项就宣称 Ascend 构建完整。保留 CMakeCache、编译日志，安装到隔离 Python 环境。

启动推理前检查实际导入的 `mooncake.store`、vLLM、vLLM-Ascend 的文件路径，以及扩展库 `ldd` 和 SDK 依赖路径，排除旧 wheel 或旧 `.so`。同步代码使用独立 clone/worktree 或 Git bundle，不重置共享脏目录。

## 5. 两层配置

### 5.1 Store/connector 配置

AscendStore 从 `MOONCAKE_CONFIG_PATH` 读取原有 JSON。将以下字段并入实际测试配置，并补齐 connector 转发；这不是自动存在于仓库的配置文件：

```json
{
  "external_store_backend": "kvclient",
  "external_store_options": {
    "config_path": "/absolute/run-directory/kvclient.conf",
    "pp_size": "1",
    "pcp_size": "1",
    "dcp_size": "1",
    "layer_slots": "实际模型层数",
    "kv_group_slots": "1",
    "group_slot_bytes": "按实际单层分片数据计算的512B对齐容量"
  }
}
```

首轮建议 S 直接取实际单层有效长度（它必须已经满足 512 B 对齐），避免槽内空隙，以便核对连续读写。模型层数、K/V 或其他 buffer 的长度和顺序必须从当前运行实例采集；占位值需替换成正整数字符串。并行未开启时总数为 1，rank 为 0。六个布局字段可以全部省略，但提供任意一个时必须完整提供六个。

Mooncake 的 Python `setup(config_dict)` 已支持展开 nested `external_store_options`；位置参数形式的 setup 也支持通过 `external_store_backend`、`external_store_options` 关键字传入。vLLM 当前 connector 的 dataclass 和两条 setup 分支仍需转发它们。

SDK 配置路径只传给 `sdk_->Init(config_path)`；布局字段由 Mooncake adapter 读取，不透传给 SDK。

### 5.2 KVClient SDK 配置

这是 `key=value` 文本，不是 JSON。以下是直接供 `KvClient::Init(path)` 使用的单设备模板：

```ini
client_id=mooncake-pr4-e2e
wait_timeout_ms=5000
hash_table.type=RING_HASH
ring_hash.virtual_node_count=128
transport.asuIds=1
asu_info.1=protocol=TCP,local.comm_id=127.0.0.1,port=19001
transport.provider_type=FAKE
transport.device_id=0
transport.fake_backend.path=/absolute/run-directory/asu-files
transport.fake_backend.latency_us=1000
transport.fake_backend.worker_threads=4
transport.fake_backend.complete_immediately=false
```

关键区别：SDK 的文件解析器只把 `transport.*` 转入 transport attrs；必须写 `transport.fake_backend.path` 等完整名称。`kv-test` 脚本中的顶层 `fake_backend.*` 由其专用配置适配代码处理，不能原样照搬到 SDK 文件后认定已生效。

`device_id=0` 只适用于当前测试进程实际使用该逻辑设备的情况，需结合可见设备设置验证。`complete_immediately` 必须为 false；true 会绕过真实 fake-backend 执行，Exist 也会一直报告缺失。

该 provider 在进程内处理请求并写文件，不需要真实 ASU 服务。每次运行使用唯一的绝对 store 路径；文件形如 `asu-files/asu-1/<16位KeyHash>.bin`。文件名由 provider 再次计算 KeyHash，不是直接将 SDK key 打印为十六进制。

不要改用 UCM AsuStore 的 `asu_trans_provider_backend=fake + asu_config_path` 组合；当前 AsuStore 会拒绝该组合。本测试直接通过 Mooncake 调 SDK，不受这条 AsuStore 配置限制。

## 6. 按层推进真实推理

1. **环境基线**：不接外存，先让相同模型和输入在 vLLM-Ascend 上正常生成；保存全部版本和启动命令。
2. **SDK 基础验证**：运行已有 fake provider 流程，证明真实文件写入、读取、删除和 NPU buffer 数据一致。
3. **注册/小块验证**：SDK 与 Mooncake 接通后，验证实际 HBM 的 MRHandle 查找和一个已知 buffer 的往返。注册在初始化/显式注册阶段完成，Put 时不临时注册。
4. **真实请求写入**：用 AscendStoreConnector 发送足够长、含完整 block 的 prompt，证明 SDK 完成及文件区间写入。先完成阶段 A。
5. **回读前核对**：首轮若 P=C=D=H=1，且 S 恰好等于实际单层有效长度，写入布局退化为连续排列，现有累计读 offset 可以与之等价；可先在这一限定配置验证 B。H>1、S 大于有效长度、CP 分片等情况必须补齐读范围映射。两种情况都必须确认完整 Store 已完成，不能仅看文件存在。
6. **强制外部命中**：保持同一 tenant、模型、chunk hash、布局和 fake 文件，先记录旧进程所有写任务完成，再使用本次专用的新 Master/metadata 与新推理进程，排除原生副本及引擎本地 prefix cache。证明读取来自文件后再接受阶段 B。
7. **扩展**：普通单卡通过后，分别增加 layerwise、TP 和 Dummy/IPC，不同时扩大多个维度。PP 暂固定为 1。

推理命令以本地 `vllm-ascend/docs/source/user_guide/feature_guide/kv_pool.md` 的混部示例为准，核心参数：

```text
--kv-transfer-config '{"kv_connector":"AscendStoreConnector",
  "kv_role":"kv_both","kv_connector_extra_config":{
    "backend":"mooncake","use_layerwise":false,"lookup_rpc_port":"1"}}'
```

这是待按实际版本验证的参数模板。模型、block size、端口、前缀缓存开关和 ready 状态检查，以兼容版本和真实环境为准。使用 `/v1/completions`，固定 temperature=0，保存 prompt token 数和输出；prompt 至少覆盖若干完整 block，不能用极短请求验证写缓存。

第二次请求前确认异步 store 已完成，避免仅重复发送请求而任务仍在后台。若清空原生缓存，先确认操作不会删除 fake 文件；优先使用隔离的 Master/metadata，不清场共享实例。

## 7. 故障定位与产物

| 表现 | 首先检查 |
|---|---|
| 推理正常但没有文件 | backend options 是否转发、实际导入的 so、构建开关、SDK provider 类型、外部错误是否被原生成功掩盖 |
| Put 返回成功但 SDK 报 INVALID_PARAMS | SDK MR 表是否为空、HBM 是否只注册到 TE、Slice 范围和内存类型 |
| 文件写到了意外目录 | SDK 配置是否用了错误的顶层 fake_backend.path、是否依赖相对路径 |
| 文件存在但内容不完整 | 是否只写了第一层/分片，exists 是否让后续写入被跳过；文件存在不等于范围完整 |
| 回读数据错位 | 新布局 offset 与读侧累计 offset 是否仍不一致、实际数据长度是否误当作目标容量 |
| MLA/分层地址异常 | 核对 connector 的 prepare_value/prepare_value_layer 地址与长度；不要按 Slice 序号直接猜 K/V |
| Wait 超时 | 保存底层状态和任务日志，不能把 maxErrorCount=1 或任务删除直接当作 DMA 已停止的证据 |

每次运行保留一个 manifest：源码 SHA、测试补丁、容器和运行时版本、设备映射、模型和布局参数、配置文件、构建和启动命令、PID/端口、HTTP 请求与响应、SDK task/result、文件前后清单及对应 offset/length、耗时及错误日志。

报告阶段 A/B/C 分别通过或未通过。fake provider 会执行设备与 Host 复制，不能据此证明真实 ASU 的 UB/RoCE 性能、断链或 DMA 停止保证。

## 8. 修改边界和新 session 起步指令

- 保持 PR 改动最小；不重命名原生 Put/BatchPut，不引入额外任务抽象、Client 全局锁、碰撞表或测试专用生产接口。
- 复用同事的公共 Wait、SDK 初始化与注册接口；读侧布局改动需明确列出并与同事对齐，不做无关重构。
- 实验脚本放独立测试目录，避免把模型、日志、凭据、示例说明文件或测试专用 friend 混进生产 PR。
- 启动和停止仅作用于本次测试的进程与目录。不得覆盖其他 agent 的改动，不整体恢复旧 stash。

新 session 可以直接从以下任务开始：

> 读取本交接文档与 ascend-container-test skill，先检查 PR #4 最新提交和远端 Ascend 推理环境。目标是完成真实 vLLM-Ascend → Mooncake → KVClient → UCM 文件 fake provider 的阶段 A、B 验证。先补齐配置转发和 HBM 注册接线，再验证写入；外部回读前核对新布局和范围就绪语义。以 SDK、文件和推理三侧证据判定结果，持续处理必要的接线问题，并记录每项修改和准确的验证状态。
