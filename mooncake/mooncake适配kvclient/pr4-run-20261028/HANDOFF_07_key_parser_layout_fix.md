# PR #4 fake backend E2E：进展交接 v7（已修 key 解析 + 读侧 layout offset；layout 退化场景通过）

更新时间：2026-10-28 11:55（UTC，容器内时间）。上一版：`HANDOFF_06_final_s5_layout.md`。

## 0. 重要环境变更：容器被重建，改用新容器

- 原 `mc_kvclient_nt` 在 02:02 被**重建为 `quay.io/ascend/vllm-ascend:v0.23.0` 镜像且丢失 `/workspace` 挂载**（不是本会话操作；同机另有 `mc_kvclient_nt_0230_pr4` 容器）。
- 数据仍在宿主机 `/root/mc_kvclient_nt`（1.4G）。
- 已用正确镜像新建容器 **`codex_pr4_kvclient`**：
  - 镜像 `quay.io/ascend/vllm-ascend:v0.30.0rc2`（vLLM 0.30.0，CANN 9.2.0）
  - 挂载 `-v /root/mc_kvclient_nt:/workspace`、`/data/model:/models:ro`、driver/npu-smi/dcmi/sbin/timezone
  - `--privileged --network host --shm-size 16g`，`ASCEND_RT_VISIBLE_DEVICES=3`
- 新容器内已重新执行：`prepare_deps.sh`（补 glog/gflags/fmt/spdlog/xxhash 等运行库）、`patch_vllm_ascend.sh`（vllm-ascend 测试补丁）、`pr4_prepare.sh`（worker 补丁 + python overlay + kv_seed 重编）。
- **后续所有命令把 `mc_kvclient_nt` 换成 `codex_pr4_kvclient`。**

## 1. v7 修复内容（已写回 Windows PR，未提交）

文件：`D:\workspace\Mooncake\mooncake-store\src\storage\kvclient_backend.cpp`

1. **key 解析改为前缀驱动**（`ParseVllmKey`）：
   - 兼容文档 6 段格式、layerwise 6 段、镜像 MooncakeStoreConnector 7 段、镜像 AscendStoreConnector 8 段。
   - 前缀：`pcp`、`dcp`、`head_or_tp_rank:`、`tp_rank:`（映射到 head_or_tp_rank）、`pp_rank:`、`group:`（忽略）、`cache_role:`/`cache_family:`（忽略）。
   - `ParseRank` 允许 `dcp0` 与 `dcp:0` 两种写法。
   - layerwise 判定：无 `pp_rank:` 且最后一段是纯数字时视为 layer，hash 取倒数第二段。
2. **读侧 layout offset 映射**（`GetBatchAsync`）：
   - 配置 layout 时，按 `layer = logical/layer_bytes`、`within = logical%layer_bytes`、`offset = base + layer*layer_stride + within` 计算每个读 Slice 的对象内偏移。
   - 不配置 layout 时仍走累计 offset。
   - 若 Slice 跨层则返回 `NOT_SUPPORTED`（不做隐式拆分）。
3. 测试夹具：`pr4_verify_files.py` 支持 layout 文件名（tenant+model+chunk_hash）与带空隙的 offset 校验；`kv_seed` 新增 `hash_chunks_at(path, offsets, sizes)`；`ValidationStore` 同时尝试整 key 与 layout 身份两种文件名。

`git diff --stat`：`kvclient_backend.cpp`（offset 修复 2 处 + 解析器 + 读映射）。容器 `/workspace/Mooncake-pr4` 已同步并重建 `/workspace/build-mooncake-pr4`。

## 2. 新场景结果

| 场景 | 配置 | A | B |
|---|---|---|---|
| S3-layout-degenerate | AscendStoreConnector + layout：P=C=D=1，layer_slots=28，kv_group_slots=1，group_slot_bytes=524288（=每层字节，无空隙） | **通过**：5 key，文件 14,680,064 B，布局 offset 0/262144/…/14,417,920，内容与 HBM 一致 | **通过**：新 master+新进程，exists 5/5，load `[14680064×5]`，5 个 key 逐块校验一致，无 put |
| S6-layout-gap | 同 S3 但 group_slot_bytes=1,048,576（每层留 512KB 空隙） | 运行中 | 待跑 |

关键：layout 模式下对象名是 `tenant + '\0' + model + '\0' + chunk_hash`（不是整 key），文件名为 `asu-0/<FNV64(XXH64)>`；已按此校验。

## 3. 产物

容器 `codex_pr4_kvclient:/workspace`：
- `results/s3-layout-degenerate-record.json`、`s3-layout-degenerate-a-files.json`、`s3-layout-degenerate-b-checks.json`
- `logs/s3-layout-degenerate-{record,replay}.log`、`logs/s3-layout-deg-{a,b}-run.log`
- `results/pr4-legacy-offset.patch`（旧版补丁，可重生成）、`results/vllm_ascend_test.patch`

Windows 同步目录：`D:\workspace\tmp\mooncake\mooncake适配kvclient\pr4-run-20261028\`

## 4. 续跑

```bash
# 容器
docker ps --filter name=codex_pr4_kvclient
docker exec codex_pr4_kvclient bash -lc 'npu-smi info | head -20'

# 若容器再次被重建：先补依赖与补丁
docker exec codex_pr4_kvclient bash -lc 'bash /workspace/prepare_deps.sh'
docker exec codex_pr4_kvclient bash -lc 'bash /tmp/patch_vllm_ascend.sh || true'
docker exec codex_pr4_kvclient bash -lc 'bash /workspace/pr4_prepare.sh'

# S3 layout 退化
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 bash /workspace/pr4_stage_a_ascent.sh s3-layout-degenerate /workspace/results/prompts/s1-multiblock.json'
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 bash /workspace/pr4_stage_b_ascent.sh s3-layout-degenerate /workspace/results/prompts/s1-multiblock.json'

# S6 layout 空隙
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 SLOT_BYTES=1048576 bash /workspace/pr4_stage_a_ascent.sh s6-layout-gap /workspace/results/prompts/s1-multiblock.json'
docker exec codex_pr4_kvclient bash -lc 'LAYOUT=1 SLOT_BYTES=1048576 bash /workspace/pr4_stage_b_ascent.sh s6-layout-gap /workspace/results/prompts/s1-multiblock.json'
```

## 5. 下一步

1. 判定 S6 空隙场景（验证读侧新映射）。
2. 用 MooncakeStoreConnector 也跑一次 layout（`pr4_stage_a.sh` 目前不传 layout，需要加参数），验证 7 段 key 兼容。
3. 回归：S2/S5/S3 在解析器改动后重跑一次（legacy 路径不应受影响）。
