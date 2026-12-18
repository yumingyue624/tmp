# PR #4 fake backend E2E：阶段进展与续跑交接（v1）

更新时间：2026-10-28 09:45（UTC，容器内时间）。本文件记录已完成工作、结论、可复现命令和续跑方式；若后续会话中断，直接按第 6 节继续。

## 1. 一句话状态

在远端容器 `mc_kvclient_nt`（110.138.0.3，NPU3）上，用 PR #4 HEAD `eac74ed7` 重建 Mooncake，跑通了 `vLLM → Mooncake → KvClientBackend → libkv_client(FAKE) → 本地文件` 的阶段 A/B。

- HEAD 原样：阶段 A 失败，多 Slice 写入互相覆盖，文件仅 262144 B（应 14680064 B）。
- 应用一行修复（legacy offset 累计）后：阶段 A、阶段 B 均通过，逐 256KB 分块校验一致。
- 修复目前只在容器 `/workspace/Mooncake-pr4`（`results/pr4-legacy-offset.patch`），**尚未写回 Windows PR 工作区**（v1 时点）。

## 2. 环境（已核实）

| 项 | 值 |
|---|---|
| 容器 | `mc_kvclient_nt`（镜像 `quay.io/ascend/vllm-ascend:v0.30.0rc2`） |
| 设备 | `ASCEND_RT_VISIBLE_DEVICES=3`（容器内逻辑 0），NPU 3/6/7 空闲 |
| CANN | 9.2.0（`/usr/local/Ascend/cann-9.2.0`） |
| vLLM | 0.30.0，commit `ced6857afa0ea7b2e3f0846a62e1394e90f15607` |
| vLLM-Ascend | commit `8fde6d4e335fe300e2b949aab0e31659cce0811d` |
| Mooncake | PR #4 HEAD `eac74ed778485b6a8f89c0eeec7ec92d441a02df`，clone 在 `/workspace/Mooncake-pr4` |
| SDK | `/workspace/build-kvclient/sdk/src/libkv_client.so`（`RUNTIME_ENVIRONMENT=ascend`，`FAKE` provider） |
| Master | `/workspace/build-mooncake-pr4/mooncake-store/src/mooncake_master`，`127.0.0.1:18581` |
| vLLM API | `127.0.0.1:18580`，模型 `/models/Qwen3-0.6B` |
| fake 目录 | `/workspace/fake-store-pr4/asu-0/<16位哈希>.bin` |
| 连接器 | 镜像自带 `MooncakeStoreConnector`（**不是** `AscendStoreConnector`） |

连接方式与凭据见 `C:\Users\Xuuuuuun\.codex\skills\ascend-container-test\SKILL.md`（不要复制凭据到本文）。

## 3. 已发现的问题

### 3.1 P0：legacy（不配 layout）多 Slice 写入丢数据

`mooncake-store/src/storage/kvclient_backend.cpp`：

- `:515` `uint64_t object_offset = 0;`
- `:537` `if (layout) logical_offset += length;`

不配置布局时每个 Slice 都写 offset 0，后写覆盖前写；而读侧 `GetBatchAsync`（`:319-326`）按累计 offset 读，读写语义不一致。

实测：`put` 返回 `[0,0]` 成功，文件 262144 B；56 个 256KB Slice 只剩最后一个。

修复（容器内已应用，`results/pr4-legacy-offset.patch`）：

```cpp
uint64_t object_offset = logical_offset;   // 原来 = 0
...
logical_offset += length;                  // 原来 if (layout) 才累加
```

### 3.2 P1：layout 路径与镜像自带 connector 的 key 格式不匹配

- PR4 `ParseVllmKey` 期望 `model@pcp0@dcp0@head_or_tp_rank:0@pp_rank:0@hash`（`kvclient_backend.cpp:39-55`）。
- 镜像 `MooncakeStoreConnector` 实际生成 `model@tp_rank:0@pcp0@dcp0@pp_rank:0@group:0@hash`。

因此当前镜像下 layout 模式会 `INVALID_KEY`，只能用 legacy 全字符串 key。镜像内 vllm-ascend 的 `AscendStoreConnector`（`kv_pool/ascend_store/metadata.py:158`）格式与 PR4 一致，但尚未接起来（见 3.3）。

### 3.3 P1：AscendStoreConnector 接线未验证（下一步）

镜像 vllm-ascend 已具备 `ASCEND_GLOBAL_RESOURCE_CONFIG` → `store.register_buffer` 路径（`backend/mooncake_backend.py:314-329`），但：

- `_setup_store` 未转发 `external_store_backend` / `external_store_options`（只传 ssd/tenant）。
- 该后端强制 `config.protocol == "ascend"`；本机 NPU3 RoCE down，之前只用 TCP 跑通。
- 需要用测试补丁：转发 options、允许 tcp、设置 `ASCEND_GLOBAL_RESOURCE_CONFIG`，再跑 `AscendStoreConnector + backend=mooncake + layout`。

## 4. 已通过的验证（v1）

| 场景 | 结果 | 证据 |
|---|---|---|
| SDK fake 单/多 ASU | 通过 | `/workspace/logs/pr4-sdk-smoke.log` |
| Mooncake 探针（native/external 混合、多 Slice、精确 range、GC 后失败） | 5 项 PASS | `/workspace/logs/pr4-mc-probe.log` |
| A：真实请求写外部 | 通过（修复后） | 2 key × 56 Slice × 262144 B，文件 14680064 B，分块哈希与 HBM 一致 |
| B：新 master + 新 vLLM 回读 | 通过（修复后） | `exists hits=2`、`load [14680064,14680064]`、`mismatches=[]`、回放期无 put、文件 mtime 不变 |

布局（legacy）：key 为完整字符串，对象内 offset 为累计值 `i*262144`，读侧同样累计。

## 5. 产物位置

Windows：`D:\workspace\tmp\mooncake\mooncake适配kvclient\pr4-run-20261028\`

- `pr4-e2e-summary.json`、`pr4-legacy-offset.patch`
- `pr4-stage-a-files.json`、`pr4-stage-record.json`
- `pr4-record-response.json`、`pr4-replay-response.json`
- `pr4-vllm-record.log`、`pr4-vllm-replay.log`、`pr4-sdk-smoke.log`、`pr4-mc-probe.log`

容器 `/workspace`：

- 源码：`Mooncake-pr4/`（HEAD + 测试补丁，非 git 干净）
- 构建：`build-mooncake-pr4/`、`build-kvclient/`、`python-pr4/`
- 脚本：`pr4_prepare.sh`、`pr4_start_master.sh`、`pr4_run_vllm.sh`、`pr4_stage_a.sh`、`pr4_stage_b.sh`、`runtime_env_pr4.sh`
- 探针：`probes/pr4_request.py`、`probes/pr4_verify_files.py`、`probes/pr4_stop.py`、`probes/kv_validation_store.py`、`probes/kv_seed.cpp`
- 结果：`results/`、`fake-store-pr4/`、`logs/`

注意：`probes/kv_validation_store.py` 和 `ascend_layout_fixture.py` 是**测试夹具**：记录 HBM 分块哈希、回放时逐块校验；`ascend_layout_fixture` 覆盖了镜像 connector 的 `RankLocalStoreLayout`（按补齐 stride 取每块地址）。它们不是生产改动。

## 6. 续跑步骤

```bash
# 0) 容器与设备
docker exec mc_kvclient_nt bash -lc "npu-smi info | head -20"

# 1) 重新准备 Python overlay / kv_seed / worker 测试补丁（幂等）
docker exec mc_kvclient_nt bash -lc "bash /workspace/pr4_prepare.sh"

# 2) 如需从 Windows PR 源码重建（当前容器是 clone + 补丁）：
#    在 Windows 侧 git bundle create 后上传，再 clone 到 /workspace/Mooncake-pr4，
#    同步 extern/pybind11 与 extern/yalantinglibs 后：
docker exec mc_kvclient_nt bash -lc "bash /workspace/build_pr4.sh"

# 3) 阶段 A（会用 record 模式重建 fake-store-pr4）
docker exec mc_kvclient_nt bash -lc "bash /workspace/pr4_stage_a.sh"

# 4) 阶段 B（新 master + 新 vLLM，replay 校验）
docker exec mc_kvclient_nt bash -lc "bash /workspace/pr4_stage_b.sh"

# 5) 关闭本次进程
docker exec mc_kvclient_nt bash -lc "python /workspace/probes/pr4_stop.py"
```

构建参数（已写入 `build_pr4.sh`）：`-DSTORE_USE_KVCLIENT=ON -DKVCLIENT_INCLUDE_DIR=/workspace/kv_semantics/include -DKVCLIENT_LIBRARY=/workspace/build-kvclient/sdk/src/libkv_client.so -DUSE_TENT=OFF -DUSE_ASCEND_DIRECT=ON -DYLT_ENABLE_IBV=OFF`。

`USE_TENT=OFF` + `MC_FORCE_TCP=1`：TENT 在该镜像导入/退出会 `corrupted size vs. prev_size`；NPU3 RoCE down。两者都是环境限制，不是 PR 结论。

## 7. 下一步（本会话继续）

1. 把 3.1 修复写回 `D:\workspace\Mooncake`（PR 工作区，不提交，除非用户要求）。
2. 用修复后的源码重建并复跑 A/B。
3. 增加场景：多 block（≥5 个完整 128-token block）、并发 2 请求、缺少某个文件时的 lookup/load 失败路径。
4. 尝试 `AscendStoreConnector + layout` 链路（3.3 的测试补丁），验证新布局 offset 与读侧一致。
5. 每完成一项，更新本文档（v2、v3…）。
