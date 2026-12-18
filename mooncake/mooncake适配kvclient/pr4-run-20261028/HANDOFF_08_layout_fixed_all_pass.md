# PR #4 fake backend E2E：交接 v8（key 解析 + 读 offset 已修；layout 退化/空隙、双 connector 全部通过）

更新时间：2026-10-28 12:35（UTC，容器内时间）。上一版：`HANDOFF_07_key_parser_layout_fix.md`。
若会话中断：先读本文件，第 0 节确认容器，第 6 节续跑。

## 0. 容器（重要）

原 `mc_kvclient_nt` 被外部重建为 vLLM 0.23.0 镜像且丢失 `/workspace` 挂载。数据保留在宿主机 `/root/mc_kvclient_nt`。

现用容器：**`codex_pr4_kvclient`**

- 镜像 `quay.io/ascend/vllm-ascend:v0.30.0rc2`（vLLM 0.30.0，CANN 9.2.0）
- `--privileged --network host --shm-size 16g`，`ASCEND_RT_VISIBLE_DEVICES=3`
- 挂载 `-v /root/mc_kvclient_nt:/workspace`、`-v /data/model:/models:ro`、driver/npu-smi/dcmi/sbin/timezone
- 已在新容器内补跑：`prepare_deps.sh`（glog/gflags/fmt/spdlog/xxhash…）、`/tmp/patch_vllm_ascend.sh`、`pr4_prepare.sh`
- **所有命令使用 `docker exec codex_pr4_kvclient ...`**

## 1. 生产代码修复（Windows PR 工作区，未提交）

文件：`D:\workspace\Mooncake\mooncake-store\src\storage\kvclient_backend.cpp`，`git diff --stat` = 75 insertions / 26 deletions。三块：

1. Legacy 多 Slice 写入 offset 累计（v4 已做）。
2. `ParseVllmKey` 前缀驱动，兼容：
   - `model@pcp0@dcp0@head_or_tp_rank:0@pp_rank:0@hash`
   - `model@pcp0@dcp0@head_or_tp_rank:0@hash@layer`（layerwise）
   - `model@tp_rank:0@pcp0@dcp0@pp_rank:0@group:0@hash`（镜像 MooncakeStoreConnector）
   - `model@dcp:0@head_or_tp_rank:0@pp_rank:0@group:0@cache_role:kv@cache_family:default@hash`（镜像 AscendStoreConnector）
   - `ParseRank` 同时接受 `dcp0` / `dcp:0`。
3. `GetBatchAsync` 在配置 layout 时按层映射对象内偏移（`base + layer*layer_stride + within`），跨层 Slice 返回 `NOT_SUPPORTED`；未配置 layout 时保持累计 offset。

容器 `/workspace/Mooncake-pr4` 与 Windows 工作区一致，`/workspace/build-mooncake-pr4` 已重建。补丁文件：`results/pr4-kvclient-fixes.patch`。

## 2. 本次新增/回归场景（全部 A/B 通过）

| 场景 | connector | key 格式 | layout | 文件大小 | A | B |
|---|---|---|---|---|---|---|
| S3-layout-degenerate | AscendStoreConnector | 8 段 | S=524288（无空隙） | 14,680,064 B | 通过 | 通过（5/5 exists、5 个 key 全通过、无 put） |
| S6-layout-gap | AscendStoreConnector | 8 段 | S=1,048,576（每层 512KB 空隙） | 28,835,840 B | 通过（offset 0/262144/1048576/…） | 通过（读侧新映射命中，load 14,680,064×5） |
| S7-mooncake-layout-gap | MooncakeStoreConnector | 7 段（tp_rank） | S=1,048,576（空隙） | 28,835,840 B | 通过 | 通过（5/5、全 key 校验、无 put） |
| S2 回归（legacy） | MooncakeStoreConnector | 7 段 | 无 | 14,680,064 B | 通过 | 通过（6 key、无 put） |

结论：解析器与读映射改动对 legacy 路径无回归；layout 的“退化”和“有空隙”两种布局都能正确写入并回读。

## 3. 之前已通过（累计）

S0/S1/S2（MooncakeStoreConnector，1/5/6 key）、S3/S5（AscendStoreConnector，5/6 key）、S4（删除对象→miss→重算→重写→再回放 6/6）。

## 4. 仍然存在的限制/风险

1. `group:`、`cache_role:`、`cache_family:` 被忽略；`kv_group_slots>1` 或 H>1 的布局未验证（需要明确 `group` 与 `kv_group_slots` 的对应关系）。
2. 读 Slice 跨层直接 `NOT_SUPPORTED`，未做拆分；当前 vLLM 每 Slice=256KB < layer=512KB，不会触发。
3. KV 字节跨计算不可逐位复现（v4 已实测）；重写后必须以文件重建期望值。
4. FAKE provider 短读零填充（`fake_trans_provider.cc:445-452`），损坏文件可能静默使用错误数据。
5. key 锁是进程内锁，多进程并发写同一对象未验证。
6. 环境：`USE_TENT=OFF`、`MC_FORCE_TCP=1`、NPU3 RoCE down。

## 5. 产物（Windows）

`D:\workspace\tmp\mooncake\mooncake适配kvclient\pr4-run-20261028\`

- `pr4-kvclient-fixes.patch`、`vllm_ascend_test.patch`
- `s3-layout-degenerate-{record,a-files,b-checks}.json`、`s3-layout-degenerate-{record,replay}.log`
- `s6-layout-gap-*`、`s7-mooncake-layout-gap-*`
- `s2-concurrent-{a-files,b-checks}.json`
- 历史：`HANDOFF*.md`、`pr4-legacy-offset.patch`、早期 S0-S5 产物

容器 `codex_pr4_kvclient:/workspace` 下同名文件在 `results/`、`logs/`，fake 数据在 `fake-store-pr4/<scenario>`。

## 6. 续跑命令

```bash
docker exec codex_pr4_kvclient bash -lc 'npu-smi info | head -20'
docker exec codex_pr4_kvclient bash -lc 'bash /workspace/prepare_deps.sh'      # 容器重建后需要
docker exec codex_pr4_kvclient bash -lc 'bash /tmp/patch_vllm_ascend.sh'      # 容器重建后需要
docker exec codex_pr4_kvclient bash -lc 'bash /workspace/pr4_prepare.sh'

# layout 退化（AscendStoreConnector）
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 bash /workspace/pr4_stage_a_ascent.sh s3-layout-degenerate /workspace/results/prompts/s1-multiblock.json'
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 bash /workspace/pr4_stage_b_ascent.sh s3-layout-degenerate /workspace/results/prompts/s1-multiblock.json'

# layout 空隙（AscendStoreConnector）
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 SLOT_BYTES=1048576 bash /workspace/pr4_stage_a_ascent.sh s6-layout-gap /workspace/results/prompts/s1-multiblock.json'
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 SLOT_BYTES=1048576 bash /workspace/pr4_stage_b_ascent.sh s6-layout-gap /workspace/results/prompts/s1-multiblock.json'

# layout 空隙（MooncakeStoreConnector）
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 SLOT_BYTES=1048576 bash /workspace/pr4_stage_a.sh s7-mooncake-layout-gap /workspace/results/prompts/s1-multiblock.json'
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 SLOT_BYTES=1048576 bash /workspace/pr4_stage_b.sh s7-mooncake-layout-gap /workspace/results/prompts/s1-multiblock.json'

docker exec codex_pr4_kvclient bash -lc 'python /workspace/probes/pr4_stop.py'
```

## 7. 建议下一步

1. 与作者确认 `group` 语义后，补 H>1 / 多 group 场景。
2. 已可通过 `LAYOUT=1` 在两种 connector 下复现；建议把 S6/S7 纳入 PR 测试清单。
3. 视需要补“截断/损坏文件”负向与多进程并发写。
