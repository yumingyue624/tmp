# PR #4 fake backend E2E：最终交接 v6（两条 connector 链路 A/B 均通过；layout 阻塞已定位）

更新时间：2026-10-28 11:20（UTC，容器内时间）。上一版：`HANDOFF_05_s3_ascend_connector.md`。
本目录下 v1-v6 为按阶段递增的交接文档，后续会话只需读最新一版 + 本文件第 6 节。

## 1. 本会话最终结论

| 编号 | 场景 | 结果 |
|---|---|---|
| S0 | MooncakeStoreConnector，358 tokens / 2 block | A/B 通过 |
| S1 | MooncakeStoreConnector，708 tokens / 5 block | A/B 通过 |
| S2 | MooncakeStoreConnector，2 prompt 并发 / 6 block | A/B 通过 |
| S3 | **AscendStoreConnector**，708 tokens / 5 block，legacy | A/B 通过 |
| S3-layout | AscendStoreConnector + 6 个 layout 字段 | 失败：外部 `INVALID_KEY` 被原生成功掩盖；已用夹具复现 |
| S4 | 删除 1 个对象后回放 | miss→重算→自动重写→再回放 6/6 通过 |
| S5 | **AscendStoreConnector**，2 prompt 并发 / 6 block | A/B 通过 |

- A = 真实 vLLM 请求触发外部写入；文件按 key 生成、大小与逐 256KB 哈希与 HBM 一致。
- B = **新 master + 新 vLLM 进程**；exists 全部命中、load 字节数与逐块校验通过、回放期间无 put、文件 mtime 不变。

## 2. 已修复的问题（写回 Windows PR 工作区，未提交）

文件：`D:\workspace\Mooncake\mooncake-store\src\storage\kvclient_backend.cpp`

```diff
-            uint64_t object_offset = 0;
+            // Legacy objects (no layout) place each slice after the previous
+            // one, matching GetBatchAsync's cumulative read offsets.
+            uint64_t object_offset = logical_offset;
...
-            if (layout) logical_offset += length;
+            logical_offset += length;
```

`git status`：仅该文件 `M`，`git diff --stat` 为 4 insertions / 2 deletions。容器 `/workspace/Mooncake-pr4` 已同步并重建 `/workspace/build-mooncake-pr4`。

测试夹具修复（不属于生产代码）：
- `probes/kv_validation_store.py`：record 模式必须在对象文件真实存在时才记录；否则打印 `external_missing`。修复前会把「原生成功、外部失败」误记为成功。
- 新增 `probes/pr4_record_from_file.py`：发生重写后以文件内容重建期望值。

## 3. 未解决：layout 被 key 版本阻塞（P0）

镜像 vllm-ascend `8fde6d4e`（v0.30.0rc2）的 AscendStore key：

```text
Qwen3-0.6B@dcp:0@head_or_tp_rank:0@pp_rank:0@group:0@cache_role:kv@cache_family:default@<hash>
```

PR4 `ParseVllmKey` 只接受文档快照 vllm-ascend `6961e480` 的 6 段格式：

```text
model@pcp0@dcp0@head_or_tp_rank:0@pp_rank:0@<hash>
```

实测证据（`s3-layout-probe-run2.log`）：

```text
client_service.cpp:2049 External store operation failed at index=0..4: INVALID_KEY
KVCLIENT_VALIDATION {"event": "put", ..., "results": [0,0,0,0,0], "lengths": [14680064 x5]}
KVCLIENT_VALIDATION {"event": "external_missing", "key": "...", "expected": ".../asu-0/....bin"} x5
store files: (empty)   record file: (absent)
请求仍成功返回，耗时 0.974s
```

处理方案（需决策，未擅自改生产解析器）：

1. 对齐 vllm-ascend 到 `6961e480`（文档快照），重验与 vLLM 0.30.0 的兼容性。
2. 把 PR4 解析器改为前缀驱动，兼容 6/8 段；`pcp` 缺省 0，`group/cache_role/cache_family` 忽略。风险：`group` 与 `kv_group_slots` 的语义需作者确认，多 group 布局尤其如此。

## 4. 环境与测试补丁

| 项 | 值 |
|---|---|
| 容器 | `mc_kvclient_nt`（`quay.io/ascend/vllm-ascend:v0.30.0rc2`） |
| 设备 | `ASCEND_RT_VISIBLE_DEVICES=3` |
| CANN | 9.2.0 |
| vLLM | 0.30.0 `ced6857a` |
| vllm-ascend | `8fde6d4e` |
| Mooncake | PR #4 `eac74ed7` + 本会话 offset 修复 |
| 环境限制 | `USE_TENT=OFF`、`MC_FORCE_TCP=1`、NPU3 RoCE down |

vllm-ascend 测试补丁（只改镜像内文件，已备份，补丁文件 `results/vllm_ascend_test.patch`）：

1. `MooncakeBackend` 允许 `protocol=tcp`。
2. 把 `extra_config` 的 `external_store_backend/options` 转发给 `store.setup`。
3. setup 后按 `validation_mode` 包装 `ValidationStore`。

`ASCEND_GLOBAL_RESOURCE_CONFIG='{"store":{}}'` 用于走 `store.register_buffer` 路径（真实 HBM 注册进 PR4 backend）。

## 5. 关键产物

Windows：`D:\workspace\tmp\mooncake\mooncake适配kvclient\pr4-run-20261028\`

- 交接文档：`HANDOFF_PR4_E2E.md`、`HANDOFF_02..06*.md`
- 修复与补丁：`pr4-legacy-offset.patch`、`vllm_ascend_test.patch`
- S3：`s3-connector-{record,a-files,b-checks}.json`、`s3-connector-{record,replay}.log`
- S5：`s5-concurrent-ascent-{record,a-files,b-checks}.json`、`s5-concurrent-ascent-{record,replay}.log`
- layout 复现：`s3-layout-probe-run2.log`、`s3-layout-probe-record-responses.json`
- 早期：`pr4-e2e-summary.json`、S1/S2 产物

容器 `/workspace`：脚本 `pr4_stage_{a,b}.sh`（MooncakeStoreConnector）、`pr4_stage_{a,b}_ascent.sh`（AscendStoreConnector）、`pr4_run_vllm{,_ascent}.sh`、`pr4_prepare.sh`、`pr4_start_master.sh`、`pr4_stop.py`；探针在 `probes/`；结果在 `results/`、`logs/`、`fake-store-pr4/<scenario>`。

## 6. 续跑

```bash
# 1) 准备（幂等）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_prepare.sh'
#    若 vllm-ascend 文件被还原，重新打测试补丁：
docker exec mc_kvclient_nt bash -lc 'bash /tmp/patch_vllm_ascend.sh'

# 2) MooncakeStoreConnector（S2 并发）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'

# 3) AscendStoreConnector（S5 并发）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a_ascent.sh s5-concurrent-ascent /workspace/results/prompts/s2-concurrent.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b_ascent.sh s5-concurrent-ascent /workspace/results/prompts/s2-concurrent.json'

# 4) layout 复现（预期 INVALID_KEY + external_missing）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/s3_layout_probe.sh'

# 5) 清理
docker exec mc_kvclient_nt bash -lc 'python /workspace/probes/pr4_stop.py'
```

## 7. 后续建议（按优先级）

1. 与 PR 作者确认 layout key 版本策略（方案 1 或 2）；确认后补 layout 的读侧 offset 映射（当前 `GetBatchAsync` 仍是累计 offset，`group_slot_bytes > layer_bytes` 时会错位）。
2. 增加「数据损坏」场景：当前 FAKE provider 短读会零填充（`fake_trans_provider.cc:445-452`），需要确认上层是否会静默使用错误 KV。
3. 多进程/多实例并发写同一对象（当前 key 锁只在进程内）。
4. Layerwise（`use_layerwise=true`）单独扩：先固定单卡、单 group。
