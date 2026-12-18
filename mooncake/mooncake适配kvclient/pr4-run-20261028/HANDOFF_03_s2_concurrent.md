# PR #4 fake backend E2E：进展交接 v3（并发场景通过；负向运行中）

更新时间：2026-10-28 10:20（UTC，容器内时间）。上一版：`HANDOFF_02_s1_multiblock.md`。

## 1. v3 相对 v2 的变化

1. 场景 **S2：2 个不同 prompt 并发请求** 阶段 A/B 通过（max-num-seqs=4）：
   - prompt 530 tokens（4 block）+ 330 tokens（2 block），共 6 个 key。
   - A：6 个对象全部 14680064 B，逐 256KB 分块哈希与 HBM 一致（`all_match: true`）。
   - B（新 master + 新进程）：exists 分批 `2/2`、`4/4` 全部命中；两次 load `[14680064×2]`、`[14680064×4]`；6 个 key 全部 byte_check，`mismatches` 全空；replay 无 put。
2. 修正回放校验器：并发请求会分批查询/加载，原断言要求单个 exists 覆盖全部 key，现改为「所有 exists 结果都命中 + byte_check 覆盖全部 key」。
3. 正在跑 **S4 负向**：删除 S2 的一个对象文件后回放，观察 miss/重建行为。

## 2. 累计结果

| 场景 | 内容 | A | B | 关键证据 |
|---|---|---|---|---|
| S0 | 358 tokens / 2 block | 通过 | 通过 | 2 keys |
| S1 | 708 tokens / 5 block | 通过 | 通过 | 5 keys，70MB |
| S2 | 2 prompt 并发 / 6 block | 通过 | 通过 | 6 keys，84MB，无 put |
| S4 | 缺失 1 个对象文件 | 运行中 | - | 期望：该 key miss、请求仍成功、缺失对象被重写 |

## 3. 已修复并写回 PR 工作区

`D:\workspace\Mooncake\mooncake-store\src\storage\kvclient_backend.cpp`（未提交）legacy offset 修复；容器 `/workspace/Mooncake-pr4` 与 Windows 工作区一致，`git diff` 只有两个 hunk。

## 4. 产物

容器：
- `/workspace/results/s2-concurrent-{record,a-files,b-checks}.json`
- `/workspace/results/s2-concurrent-{record,replay}-responses.json`
- `/workspace/logs/s2-concurrent-{record,replay}.log`
- `/workspace/results/s2-concurrent-replay-missing.log`（负向）

场景 store：`/workspace/fake-store-pr4/s1-multiblock`、`/workspace/fake-store-pr4/s2-concurrent`（后者当前少 1 个文件，备份为 `.bin.removed`）。

## 5. 续跑命令

```bash
# S2 复跑（会清空该场景 store）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'

# S4 负向（先删除一个对象，再回放）
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_remove_one.sh'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_neg_b.sh s2-concurrent /workspace/results/prompts/s2-concurrent.json'

# 恢复被删对象/清理
docker exec mc_kvclient_nt bash -lc 'mv /workspace/fake-store-pr4/s2-concurrent/asu-0/*.bin.removed /workspace/fake-store-pr4/s2-concurrent/asu-0/1badabd30adf87b5.bin 2>/dev/null || true; python /workspace/probes/pr4_stop.py'
```

## 6. 下一步

1. 判定 S4 结果并记录：是否 miss、是否重写、文本是否一致。
2. 尝试 S3 `AscendStoreConnector + layout`（需 vllm-ascend 测试补丁，见 v1 第 3.3 节）。
3. 若 S3 受环境阻塞，明确记录首个决定性错误和所需补丁，再决定是否用 key 适配方案。
