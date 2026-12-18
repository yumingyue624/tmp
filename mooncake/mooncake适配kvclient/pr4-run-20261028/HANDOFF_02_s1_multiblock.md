# PR #4 fake backend E2E：进展交接 v2（阶段 S1 多 block 通过）

更新时间：2026-10-28 10:05（UTC，容器内时间）。上一版：`HANDOFF_PR4_E2E.md`（v1）。若本会话中断，按第 6 节续跑。

## 1. v2 相对 v1 的变化

1. **修复已写回 Windows PR 工作区** `D:\workspace\Mooncake\mooncake-store\src\storage\kvclient_backend.cpp`（未提交）：
   - `AppendStoreEntries` 的 legacy 路径改为累计 offset：`uint64_t object_offset = logical_offset;`，并无条件 `logical_offset += length;`
2. 容器 `/workspace/Mooncake-pr4` 已同步该文件（diff 只有这两处），仅重建 `store` 目标。
3. 新增场景 **S1：多 block（708 prompt tokens → 5 个完整 128-token block）**，阶段 A/B 通过。
4. 新增测试脚本与场景化运行方式（见第 5 节）。

## 2. 累计测试结果

| 场景 | 内容 | A | B | 备注 |
|---|---|---|---|---|
| S0 | 358 tokens，2 个 block | 通过 | 通过 | 2×14680064 B，逐 256KB 校验 |
| S1 | 708 tokens，5 个 block | 通过 | 通过 | 5×14680064 B=73400320 B，5 个 key 全部 exists 命中、逐块校验一致、replay 无 put |
| S2 | 2 个不同 prompt 并发 | 运行中 | 待跑 | 2 个请求并发，max-num-seqs=4 |
| S3 | layout 模式（P=C=D=1,H=1,S=每层字节） | 待做 | 待做 | 需 AscendStoreConnector 或 key 适配 |
| S4 | 缺失文件负向路径 | 待做 | 待做 | 删除一个对象后 lookup/load 行为 |

S1 证据：`/workspace/results/s1-multiblock-{record,a-files,b-checks}.json`、`/workspace/logs/s1-multiblock-{record,replay}.log`。

## 3. 关键结论（截至 v2）

- 修复后的 PR #4 legacy 路径，对**多 Slice、多 key、多 block** 都能把 HBM 精确写入文件并原样读回。
- 读回发生在**新 master + 新 vLLM 进程**中，replay 阶段没有 put、文件 mtime 不变，排除原生副本和进程内缓存。
- 仍未覆盖：layout offset 映射、AscendStoreConnector 链路、并发写同一 key、文件缺失/损坏、跨进程并发写同一对象。

## 4. 仍未解决的适配问题

1. 镜像自带 `MooncakeStoreConnector` 的 key 格式（`model@tp_rank:0@pcp0@dcp0@pp_rank:0@group:0@hash`）与 PR4 `ParseVllmKey` 期望格式不同 → layout 模式不可用。
2. `AscendStoreConnector + backend=mooncake` 需要测试补丁：转发 `external_store_backend/options`；本机 NPU3 RoCE down，需要放行 `protocol=tcp`；用 `ASCEND_GLOBAL_RESOURCE_CONFIG` 触发 `store.register_buffer`。
3. `USE_TENT=OFF`、`MC_FORCE_TCP=1` 是环境限制，不是 PR 结论。

## 5. 容器内脚本（新增/更新）

| 文件 | 作用 |
|---|---|
| `/workspace/pr4_stage_a.sh <scenario> <prompts.json>` | 建 master、record 模式起 vLLM、发请求、等待 record、校验文件 |
| `/workspace/pr4_stage_b.sh <scenario> <prompts.json>` | 停旧进程、新 master、replay 起 vLLM、发请求、解析事件并断言 |
| `/workspace/probes/pr4_requests.py <stage> <prompts> <scenario>` | 单/并发 HTTP 请求，输出响应 JSON |
| `/workspace/probes/pr4_check_replay.py <log> <record>` | 断言 exists 命中、load 成功、byte_check 覆盖全部 key、无 put |
| `/workspace/results/prompts/*.json` | 场景 prompt 集 |

每个场景使用独立 fake 目录 `/workspace/fake-store-pr4/<scenario>` 和独立配置 `/workspace/config/kvclient-<scenario>.conf`。

## 6. 续跑命令

```bash
# S1 复跑
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a.sh s1-multiblock /workspace/results/prompts/s1-multiblock.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b.sh s1-multiblock /workspace/results/prompts/s1-multiblock.json'

# S2
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'

# 清理
docker exec mc_kvclient_nt bash -lc 'python /workspace/probes/pr4_stop.py'
```

Windows 侧源码（已改、未提交）：`D:\workspace\Mooncake`，`git diff` 应只有 `kvclient_backend.cpp` 两处 hunk。

## 7. 下一步

1. 完成 S2 并发场景。
2. S4 负向：删除一个对象文件后 replay，预期该 key miss、不崩溃；恢复文件后再命中。
3. S3：尝试 `AscendStoreConnector + layout`；若不可行，明确记录阻塞点与所需补丁。
4. 每次完成后新建 v3/v4 交接文档（不要覆盖本文件）。
