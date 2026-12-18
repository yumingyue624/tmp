# PR #4 最新代码测试报告（332b8b9a）— 单卡 + 多卡矩阵

> 本文件是唯一滚动文档，每次有新结果直接更新本文件，不再新增报告。
> 被测：`https://github.com/yumingyue624/Mooncake/pull/4`，commit `332b8b9a`。
> 容器：`codex_pr4_kvclient`（vLLM 0.30.0 / CANN 9.2.0 / A2 8×910B3）。

## 0. 本地改动保存

- 分支 `codex/pr4-local-wip`（commit `76f90e33`，基于 `eac74ed7` + 我的旧补丁）。
- 当前 `feat/kvclient-backend-integration` 工作区干净，等于远端 `332b8b9a`。

## 1. 环境与适配

- layout 配置项（332b8b9a）：`pp_size/pcp_size/dcp_size/layer_count/head_or_tp_size/shard_bytes`，通过 `--kv-transfer-config → kv_connector_extra_config.external_store_options` 传入。
- 单卡：`TP=PP=DCP=PCP=1`；多卡用 `ASCEND_RT_VISIBLE_DEVICES` 指定设备。
- 测试补丁（仅容器内）：vllm-ascend `mooncake_backend.py` 转发 external 配置/允许 tcp/ValidationStore；vllm `MooncakeStoreConnector` 的 `worker.py` 转发。
- 夹具修复：`kv_seed` 原来在算哈希时强制 `aclrtSetDevice(0)`，TP>1 时会切错设备导致 `event/stream device mismatch`；已改为只 `aclrtGetDevice`，不切设备。
- 环境不稳定：测试期间容器两次被外部 `SIGKILL`（Exit 137），设备 3/6 被其他任务占用；以下多卡结果使用 NPU 0/1。

## 2. 单卡矩阵（已通过，细节见历史记录）

| 编号 | 连接器 | layout | 场景 | 结果 |
|---|---|---|---|---|
| R1 | MooncakeStore | 无 | 1/5/5(重复)/9 block 顺序 | 通过（9 key，重复请求 5/5 命中且无 put） |
| R2 | MooncakeStore | 无 | 4 prompt 并发 | 通过（16 key） |
| R3 | AscendStore | 无 | 5 block | 通过 |
| R4 | MooncakeStore | 有 | 9 block | 通过 |
| R5 | AscendStore | 有 | 9 block | 通过 |
| R6 | AscendStore | 有，shard=1MB | 5 block | 通过（数据仍连续 14,680,064 B） |
| R7 | MooncakeStore | shard=256KB（容量不足） | 5 block | 外部 `INVALID_PARAMS` 被原生成功掩盖，0 文件 |
| R8 | AscendStore | 有 | 截断 1 个对象到 1MB 后回放 | 静默零填充，load 成功、请求成功，Slice 4–55 错 |
| R9 | 直接 SDK | 无 | 2 进程同 key 并发写 | 8 次中 2 次“混合对象” |

## 3. 多卡/并行矩阵（本轮新增）

| 编号 | 并行配置 | 连接器 | layout | 结果 |
|---|---|---|---|---|
| M1 | TP=2 | AscendStore | 无 | **通过**：2 rank × 5 key=10 key；每 rank 文件 7,340,032 B；A/B 全通过、无 put |
| M2 | TP=2 | AscendStore | 有（head=2, shard=262144） | **失败**：rank0 写 5 key，rank1 只写 3 key；2 个对象只有 7,340,032 B（rank1 区域缺失）；回放生成文本与 A 不同 |
| M3 | TP=2 + layerwise | AscendStore | 有 | **阻塞**：TCP `writeBody failed ... Bad address`，无文件、无外部事件 |
| M4 | TP=2 + DCP=2 | AscendStore | 无 | **不可用**：vLLM 拒绝，GQA 的 DCP 要求 TP > 模型 KV heads（8） |
| M5 | PP=2 | AscendStore | 无 | **A 通过**：pp_rank=0/1 各 5 key，逐 rank 校验通过；**B 被设备占用阻塞**（NPU0 剩余 11.82 GiB < 0.2×60.96=12.19 GiB） |
| M6 | PP=2 | AscendStore | 有 | 未跑（预期 setup `NOT_SUPPORTED`，代码 `pp_size != 1`） |
| M7 | TP=4 | — | — | 未跑（测试期间无 4 张空闲卡） |

### M2 细节（重要）

- layout 对象身份剔除 rank 字段 → 两个 rank 共享同一对象；rank0 写 base 0，rank1 应写 base 7,340,032。
- 实际结果：2 个对象只有 7,340,032 B，只有 rank0 的半区；rank1 的 record 少 2 个 key。
- 原因：保存前按“对象是否存在”判断（exists），rank0 先创建对象后，rank1 认为已存在而跳过自己的写入；对象级 exists 无法区分“本 rank 区域是否已写”。
- 后果：回放时 rank1 读到未写区域（0/旧数据），生成文本变化：
  - A: `" The key value cache can avoid repeating transformer prefill work because it stores the key"`
  - B: `" Explain why a key value cache can avoid repeating transformer prefill work.  "`
- 对应文档 §3.3 的“查询粒度”缺口；`ParseLayoutConfig` 允许 head_or_tp_size>1，但实际多 rank 共享对象时不成立。

### M3 细节

- `use_layerwise=true` 走 session/range 数据面（`batch_put_session_start` / `batch_put_from_multi_buffer_ranges`），底层 TCP transport 直接收到 device 指针：
  `ClientSession::writeBody failed ... Bad address (value: 14)`
- 本机 NPU3 RoCE down、只能用 TCP，因此 layerwise 在当前环境无法验证；不是 PR 代码路径的结论。

### M4 细节

- `--decode-context-parallel-size 2 --tensor-parallel-size 2` 被 vLLM 拒绝：
  `Decode context parallelism for GQA/MQA requires --tensor-parallel-size (2) to be greater than the model's total number of KV heads (8)`。
- Qwen3-0.6B 只有 8 个 KV head，TP=2 无法满足；需要 TP>8 或换 MLA/更少 KV head 的模型。

### M5 细节

- A（PP=2 legacy）：两个 pipeline stage 各写 5 个 key（`pp_rank:0` / `pp_rank:1`），逐 rank 校验通过。
- B：启动失败，原因不是代码，而是设备被其他任务占用：
  `Free memory on device (11.82/60.96 GiB) ... less than desired GPU memory utilization (0.2, 12.19 GiB)`。
- PP=2 + layout 未运行；代码 `ParseLayoutConfig:275` 明确 `pp_size != 1 → NOT_SUPPORTED`，预期 setup 失败。

### 环境限制（影响多卡覆盖）

- 测试期间容器两次被外部 `SIGKILL`（Exit 137），NPU 3/6 被其他任务占用，NPU 0/1 也被间歇占用。
- 因此 TP=4、PP=2 layout、层化后的 B 阶段未能全部完成；结论以已跑通/已复现的为准。

## 4. 问题清单（累计）

| 编号 | 级别 | 问题 | 证据 |
|---|---|---|---|
| N1 | P1 | layout 旧字段名被静默忽略（只认新名） | `ParseLayoutConfig:255` |
| N2 | P1 | 外部失败被原生成功掩盖 | R7、M2 rank1 跳过写入时也返回成功 |
| N3 | P2 | 截断文件零填充、无完整性检测 | R8 |
| N4 | P2 | FAKE provider 无跨进程文件锁，可产生混合对象 | R9 |
| **N5** | **P0** | **多 rank + layout 共享对象时，对象级 exists 导致后到 rank 跳过写入，KV 缺失且无报错** | **M2** |
| N6 | P2 | layerwise 在 TCP-only 环境不可用（device 指针进 TCP） | M3 |
| N7 | — | DCP 在 Qwen3-0.6B（KV heads=8）上不可用 | M4 |
| N8 | — | PP=2 + layout 预计被 `pp_size != 1` 拒绝（待 M5b 确认） | 代码 `ParseLayoutConfig:275` |

## 5. 证据（容器 `/workspace/results`、`/workspace/logs`）

- 单卡：`r1-*`…`r8-*`
- 多卡：`m1-tp2-legacy-{record-dev0,record-dev1,a-rank*,b-checks}.json`、`logs/m1-*`
- M2：`m2-tp2-layout-{record-dev0,record-dev1,replay-responses,record-responses,b-checks}.json`、`logs/m2-*`
- M3：`logs/m3-*`（含 `writeBody failed`）
- M4：`logs/m4-*`（含 GQA DCP 拒绝）
- M5：`m5-pp2-legacy-*`、`logs/m5-*`

## 6. 复跑命令（多卡）

```bash
# M1 TP=2 legacy
CONNECTOR=ascend TP=2 PP=1 DCP=1 PCP=1 LAYOUT=0 LAYERWISE=0 TEST_DEVICES=0,1 \
  bash /workspace/pr4_stage_a_matrix.sh m1-tp2-legacy /workspace/results/prompts/p5.json
CONNECTOR=ascend TP=2 PP=1 DCP=1 PCP=1 LAYOUT=0 LAYERWISE=0 TEST_DEVICES=0,1 \
  bash /workspace/pr4_stage_b_matrix.sh m1-tp2-legacy /workspace/results/prompts/p5.json

# M2 TP=2 layout
CONNECTOR=ascend TP=2 LAYOUT=1 SHARD_BYTES=262144 HEAD_OR_TP_SIZE=2 TEST_DEVICES=0,1 \
  bash /workspace/pr4_stage_a_matrix.sh m2-tp2-layout /workspace/results/prompts/p5.json

# M3 layerwise
CONNECTOR=ascend TP=2 LAYOUT=1 LAYERWISE=1 SHARD_BYTES=262144 HEAD_OR_TP_SIZE=2 TEST_DEVICES=0,1 \
  bash /workspace/pr4_stage_a_matrix.sh m3-tp2-layerwise /workspace/results/prompts/p5.json

# M5 PP=2 legacy
CONNECTOR=ascend TP=1 PP=2 LAYOUT=0 TEST_DEVICES=0,1 \
  bash /workspace/pr4_stage_a_matrix.sh m5-pp2-legacy /workspace/results/prompts/p5.json
```

## 7. 仍需补测

1. M2 修复后回归：多 rank 共享对象时，exists 必须带“区域/rank”语义，或每个 rank 强制写自己的区域。
2. M5b：PP=2 + layout（预期 setup `NOT_SUPPORTED`）确认。
3. M6：TP=4（需要 4 张空闲卡）。
4. layerwise：需要 ROCm/RoCE 或 store-independent 的 host 数据面；当前 TCP-only 不可测。
