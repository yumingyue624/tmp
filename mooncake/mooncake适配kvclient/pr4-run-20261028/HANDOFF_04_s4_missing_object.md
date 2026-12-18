# PR #4 fake backend E2E：进展交接 v4（并发通过；缺失对象自动重建；KV 非逐位可复现）

更新时间：2026-10-28 10:40（UTC，容器内时间）。上一版：`HANDOFF_03_s2_concurrent.md`。

## 1. v4 新增结论

1. **S2 并发场景通过**：2 个不同 prompt 并发，6 个 key；A 写入 84MB 全部一致；B 新进程 `exists` 全部命中、6 个 key 逐块校验通过、无 put。
2. **S4 缺失对象场景通过（含自愈）**：
   - 删除 1 个对象文件（`1badabd30adf87b5.bin`）后回放：`exists` 为 `[1,0]`，缺失 key 未被加载，其余 5 个正常加载校验。
   - 请求仍然成功，缺失块由推理重算并**自动重新写入**，文件被重建（14,680,064 B），输出与 A/B 完全一致。
3. **重要测试语义修正**：KV cache 字节**不是跨计算逐位可复现的**。
   - 同一前缀 block 在不同长度 prompt / 不同批次下重算，56 个 Slice 中有 55 个哈希不同（仅 1 个相同）。对照：`pr4-stage-record.json` 与 `s1-multiblock-record.json` 的公共 key。
   - 因此「byte_check 必须等于首次写入时的 HBM」只适用于**外部加载路径**；一旦发生重算重写，应改为与**当前文件内容**比较。
   - 已新增 `probes/pr4_record_from_file.py`：用当前文件内容重建期望值。对 S4 重建后的 store 再回放，6/6 命中、6 个 key 全部通过、无 put。

## 2. 场景矩阵

| 场景 | 内容 | A | B | 说明 |
|---|---|---|---|---|
| S0 | 358 tokens / 2 block | 通过 | 通过 | 初次验证 |
| S1 | 708 tokens / 5 block | 通过 | 通过 | 70MB |
| S2 | 2 prompt 并发 / 6 block | 通过 | 通过 | 84MB，无 put |
| S3 | AscendStoreConnector + layout | 待跑 | 待跑 | 下一步 |
| S4 | 删除 1 个对象 | 自愈 | 通过 | miss→重算→重写→再回放 6/6 |

## 3. 证据文件（容器）

- S2：`results/s2-concurrent-{record,a-files,b-checks}.json`、`results/s2-concurrent-{record,replay}-responses.json`、`logs/s2-concurrent-{record,replay}.log`
- S4：`results/s2-concurrent-missing-replay-responses.json`、`logs/s2-concurrent-replay-missing.log`
- 原始 record 备份：`results/s2-concurrent-record-original.json`；基于文件重建后的 record 覆盖了 `results/s2-concurrent-record.json`
- 非确定性对照：`results/pr4-stage-record.json`（358 tokens）vs `results/s1-multiblock-record.json`（708 tokens）

## 4. 源码状态

- Windows PR 工作区 `D:\workspace\Mooncake`：已修改 `mooncake-store/src/storage/kvclient_backend.cpp`（legacy offset，两处 hunk），**未提交**。
- 容器 `/workspace/Mooncake-pr4`：与之上一致；`/workspace/build-mooncake-pr4` 已用该源码重建。
- 测试夹具：`probes/kv_validation_store.py`、`probes/ascend_layout_fixture.py`、`probes/pr4_*`；均不属于生产改动。

## 5. 续跑命令

```bash
# S2 完整复跑（会清空 store）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'

# S4：删一个对象 → 回放（允许 miss）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_remove_one.sh'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_neg_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'

# 重建「以文件为准」的期望值并再回放
docker exec mc_kvclient_nt bash -lc 'source /workspace/runtime_env_pr4.sh; python /workspace/probes/pr4_record_from_file.py /workspace/results/s2-concurrent-record.json /workspace/fake-store-pr4/s2-concurrent /workspace/results/s2-concurrent-record.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'
```

## 6. 下一步

1. S3：给 vllm-ascend 打测试补丁（`mooncake_backend.py`：转发 external options、允许 tcp、包装 ValidationStore），设置 `ASCEND_GLOBAL_RESOURCE_CONFIG='{"store":{}}'` 走 `store.register_buffer`，用 `AscendStoreConnector` + 6 个布局字段验证 layout offset。
2. 若 S3 失败，记录首个决定性错误和所需改动。
3. 追加场景：文件截断/内容损坏时是否能被发现（当前 SDK 对短读零填充，可能静默使用错误数据）。
