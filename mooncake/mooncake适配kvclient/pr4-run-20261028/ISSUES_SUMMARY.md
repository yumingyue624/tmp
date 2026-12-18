# PR #4 fake backend E2E：问题汇总表

生成时间：2026-10-28（容器 UTC）。范围：`vLLM → Mooncake → KvClientBackend → libkv_client(FAKE) → 本地文件` 的阶段 A/B 测试。
代码基线：Mooncake PR #4 `eac74ed7` + 本会话修复；容器 `codex_pr4_kvclient`（vLLM 0.30.0，CANN 9.2.0，NPU3）。

## 1. 生产代码 / 契约问题

| 编号 | 级别 | 问题 | 现象与证据 | 根因位置 | 影响 | 状态 | 验证 |
|---|---|---|---|---|---|---|---|
| P1 | P0 | legacy（不配 layout）多 Slice 写入互相覆盖 | `put` 返回成功，但 2 key×56 Slice 只生成 262144 B 文件（应 14680064 B） | `mooncake-store/src/storage/kvclient_backend.cpp` `AppendStoreEntries`，修复前 `object_offset=0`、`logical_offset` 仅在 layout 时累加（原 :515/:537；现 :564/:586） | 外部缓存写坏、回读错位 | **已修** | S0/S1/S2/S3/S5/S2 回归 |
| P2 | P0 | key 解析只认固定 6 段，实际 connector 是 7/8 段 | 配 layout 后外部 `INVALID_KEY`（`client_service.cpp:2049`），store 为空 | `ParseVllmKey` 修复前 :39-72 按位置解析，要求 `pcp` 在第 2 段 | 镜像自带两种 connector 都无法使用 layout | **已修**（前缀驱动，兼容 4 种格式，现 :47-130） | S3-degenerate、S6、S7 |
| P3 | P0 | 读侧未使用 layout 偏移 | 写侧按层偏移、读侧仍按 Slice 容量累加；有空隙时读错位 | `GetBatchAsync` 修复前 :319-326 只做累计（现 :347-378） | `group_slot_bytes > 每层字节` 时数据错误 | **已修**（跨层 Slice 返回 `NOT_SUPPORTED`） | S6/S7（每层 512KB 空隙） |
| P4 | P1 | 外部失败被原生成功掩盖 | 外部 5 个 key 全 `INVALID_KEY`，`batch_put_from_multi_buffers` 仍返回 `[0,0,0,0,0]`，请求正常完成 | `Put/BatchPut` 合并语义（文档 §1 明确设计如此） | 只看 HTTP/返回值会误判外部写入成功 | **未改**（设计语义）；测试夹具已能检出 `external_missing` | `s3-layout-probe-run2.log` |
| P5 | P1 | `group` / `cache_role` / `cache_family` 被忽略 | 8 段 key 只解析 dcp/head/pp，`group` 未进入布局维度 | `ParseVllmKey` 忽略未知维度 | `kv_group_slots>1` / H>1 的布局未验证，可能错位 | **未修**（需作者确认 `group` 与 `kv_group_slots` 关系） | 未验证 |
| P6 | P2 | 读 Slice 跨层不支持 | 新映射遇到 `within_layer + size > layer_bytes` 直接 `NOT_SUPPORTED` | `GetBatchAsync` 现 :365-367 | 大 Slice 或自定义布局无法读 | **限制**（当前 256KB/层 512KB 不触发） | 未触发 |
| P7 | P2 | layerwise 未实测 | 解析器支持 `...@hash@layer`，但没有跑 `use_layerwise=true` | — | layerwise 写入/回读正确性未知 | 未验证 | — |
| P8 | P2 | key 锁是进程内锁 | 不同 SDK 进程并发创建/覆盖同一对象可能冲突 | FAKE provider `KeyMutex` 仅进程内 | 多进程/多实例场景风险 | 未验证 | — |
| P9 | P2 | FAKE 短读零填充，可能静默使用坏数据 | 文件被截断时 `LoadBytes` 补零不报错 | `kv_semantics/src/trans_provider/fake/fake_trans_provider.cc:445-452` | 损坏文件可能被当成有效 KV | 未验证 | — |

## 2. 测试方法 / 环境问题

| 编号 | 问题 | 现象 | 处理 | 状态 |
|---|---|---|---|---|
| T1 | 夹具把 `put` 返回码当外部成功 | P4 场景被误记为成功、record 有值但文件不存在 | `ValidationStore` 记录前检查对象文件，否则输出 `external_missing` | **已修** |
| T2 | layout 模式对象名不是整 key | 文件名应为 `tenant+'\0'+model+'\0'+chunk_hash`；按整 key 计算查不到 | 夹具同时尝试两种身份，verifier 增加 `layout` 模式 | **已修** |
| T3 | 误以为 KV 字节可逐位复现 | 同一 block 在 358/708 tokens 两次计算，56 个 Slice 中 55 个哈希不同 | 重写后以文件内容重建期望（`pr4_record_from_file.py`）；byte-check 只用于“加载 vs 文件” | **已修方法** |
| T4 | 原容器被外部重建 | `mc_kvclient_nt` 变成 vLLM 0.23.0 且丢失 `/workspace` 挂载（数据仍在 `/root/mc_kvclient_nt`） | 新建 `codex_pr4_kvclient`（v0.30.0rc2 + 正确挂载），补依赖与测试补丁 | **已恢复** |
| T5 | TENT 构建导入/退出崩溃 | `corrupted size vs. prev_size` | `USE_TENT=OFF` + `MC_FORCE_TCP=1` | 规避 |
| T6 | NPU3 RoCE down | Ascend 原生传输不可用 | 测试补丁允许 `protocol=tcp`；`ASCEND_GLOBAL_RESOURCE_CONFIG` 走 `store.register_buffer` | 测试补丁 |
| T7 | 测试脚本变量未展开 | 生成字面量 `"$layer_slots"`，`setup` 返回 `-600` | 改用 `printf` 构造 options | **已修** |

## 3. 场景 × 结果矩阵

| 场景 | connector | key 段数 | layout | 规模 | A | B | 证据文件 |
|---|---|---|---|---|---|---|---|
| S0 | MooncakeStoreConnector | 7 | 无 | 2 block / 2 key | 通过 | 通过 | `pr4-e2e-summary.json` |
| S1 | MooncakeStoreConnector | 7 | 无 | 5 block / 5 key | 通过 | 通过 | `s1-multiblock-*` |
| S2 | MooncakeStoreConnector | 7 | 无 | 2 prompt 并发 / 6 key | 通过 | 通过 | `s2-concurrent-*` |
| S3 | AscendStoreConnector | 8 | 无 | 5 block / 5 key | 通过 | 通过 | `s3-connector-*` |
| S4 | MooncakeStoreConnector | 7 | 无 | 删 1 对象后回放 | 自愈 | 通过 | `s2-concurrent-replay-missing.log` |
| S5 | AscendStoreConnector | 8 | 无 | 2 prompt 并发 / 6 key | 通过 | 通过 | `s5-concurrent-ascent-*` |
| S3-layout-degenerate | AscendStoreConnector | 8 | S=524288（无空隙） | 5 key | 通过 | 通过 | `s3-layout-degenerate-*` |
| S6-layout-gap | AscendStoreConnector | 8 | S=1048576（512KB 空隙） | 5 key / 28.8MB 文件 | 通过 | 通过 | `s6-layout-gap-*` |
| S7-mooncake-layout-gap | MooncakeStoreConnector | 7 | S=1048576（空隙） | 5 key / 28.8MB 文件 | 通过 | 通过 | `s7-mooncake-layout-gap-*` |
| 回归 | MooncakeStoreConnector | 7 | 无 | 6 key | 通过 | 通过 | `s2-concurrent-*` |

A = 真实请求产生外部文件，逐 Slice 哈希与 HBM 一致；B = 新 master + 新 vLLM 进程，exists 全命中、load 字节数正确、逐 Slice 校验通过、无 put。

## 4. 未验证清单（按风险排序）

1. `group` 维度 / `kv_group_slots>1` / H>1 的布局（P5）。
2. 跨层读 Slice（P6）与 layerwise（P7）。
3. 损坏/截断文件是否能被上层发现（P9）。
4. 多进程/多实例并发写同一对象（P8）。
5. 真实 ASU 的 UB/RoCE 性能、断链、DMA 停止语义（FAKE 无法覆盖）。

## 5. 证据根目录

- Windows：`D:\workspace\tmp\mooncake\mooncake适配kvclient\pr4-run-20261028\`
- 容器：`codex_pr4_kvclient:/workspace/results`、`/workspace/logs`、`/workspace/fake-store-pr4/<scenario>`
- 修复补丁：`pr4-kvclient-fixes.patch`；vllm-ascend 测试补丁：`vllm_ascend_test.patch`
