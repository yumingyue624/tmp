# PR #4 fake backend E2E：进展交接 v5（AscendStoreConnector 链路阶段 A/B 通过；layout 被 key 格式阻塞）

更新时间：2026-10-28 11:10（UTC，容器内时间）。上一版：`HANDOFF_04_s4_missing_object.md`。

## 1. v5 新增结论

1. **接通了文档目标的 `AscendStoreConnector → MooncakeBackend(mooncake) → KvClientBackend → FAKE 文件` 链路**（S3），阶段 A/B 通过：
   - 708 tokens → 5 个 key；A 写入 5×14680064 B，文件逐块校验一致。
   - B（新 master + 新进程）：exists 5/5、load `[14680064×5]`、5 个 key byte_check 全通过、无 put。
2. **layout 模式被 key 格式阻塞**（S3-layout，P0）：
   - 该镜像 vllm-ascend（`8fde6d4e`，v0.30.0rc2）的 AscendStore key 为：
     `model@dcp:0@head_or_tp_rank:0@pp_rank:0@group:0@cache_role:kv@cache_family:default@<hash>`
     （8 段，无 `pcp`，含 `group/cache_role/cache_family`）
   - PR4 `ParseVllmKey`（`kvclient_backend.cpp:39-55`）按固定 6 段解析，只接受
     `model@pcp0@dcp0@head_or_tp_rank:0@pp_rank:0@hash`。
   - 实测：配置 6 个 layout 字段后，外部写入全部 `INVALID_KEY`（`client_service.cpp:2049`），但 `batch_put_from_multi_buffers` 仍返回 `[0,0,0,0,0]`，store 目录为空 —— 原生成功掩盖了外部失败（文档 §1 警告的场景实测复现）。
3. **测试夹具有个假阳性 bug，已修**：`ValidationStore` 仅凭 `put` 返回值记录“成功”。现在 record 模式会在记录前检查对象文件是否真的存在，否则打印 `external_missing` 并跳过（`probes/kv_validation_store.py`）。此改动只影响测试夹具。
4. 明确：PR4 期望的 key 格式对应文档快照的 vllm-ascend `6961e480`（`metadata.py` 6 段格式），而容器镜像里是更新的 8 段格式。**不是 PR4 写错，而是版本对齐问题**。

## 2. 场景矩阵（累计）

| 场景 | connector | 内容 | A | B |
|---|---|---|---|---|
| S0 | MooncakeStoreConnector | 358 tokens / 2 block | 通过 | 通过 |
| S1 | MooncakeStoreConnector | 708 tokens / 5 block | 通过 | 通过 |
| S2 | MooncakeStoreConnector | 2 prompt 并发 / 6 block | 通过 | 通过 |
| S3 | AscendStoreConnector | 708 tokens / 5 block，legacy offset | 通过 | 通过 |
| S3-layout | AscendStoreConnector | 配 layout 六字段 | 失败（INVALID_KEY，被原生掩盖） | - |
| S4 | MooncakeStoreConnector | 删除 1 个对象 | 自愈（重算+重写） | 通过（按文件重建期望后 6/6） |
| S5 | AscendStoreConnector | 2 prompt 并发 | 运行中 | 待跑 |

## 3. 关键代码/配置位置

- Windows PR：`D:\workspace\Mooncake`，仅 `kvclient_backend.cpp` legacy offset 两处修改（未提交）。
- 容器源码/构建：`/workspace/Mooncake-pr4`、`/workspace/build-mooncake-pr4`。
- vllm-ascend 测试补丁（**只改镜像内文件，不属于 PR**）：
  - 备份：`/workspace/probes/mooncake_backend_original.py`
  - 补丁内容：允许 `protocol=tcp`；把 `extra_config` 的 `external_store_backend/options` 转发给 `store.setup`；setup 后按 `validation_mode` 包装 `ValidationStore`。
  - 脚本：`/tmp/patch_vllm_ascend.sh`（幂等，已应用）
- 运行 AscendStore 链路：`/workspace/pr4_run_vllm_ascent.sh`（`LAYOUT=1` 打开 layout 字段，`LAYOUT=0` legacy）；`ASCEND_GLOBAL_RESOURCE_CONFIG='{"store":{}}'` 使能 `store.register_buffer`。
- 阶段脚本：`pr4_stage_a_ascent.sh`、`pr4_stage_b_ascent.sh`。

## 4. layout 阻塞的两种处理方案（待决策）

1. **对齐 vllm-ascend 版本**：切到文档快照的 `6961e480`（或包含 6 段格式的分支）。风险：与镜像 vLLM 0.30.0 的兼容性需重验。
2. **扩展 PR4 解析器**：改为按前缀解析，兼容 6 段与 8 段（`pcp` 可缺省=0，忽略 `group/cache_role/cache_family`；但多 group 布局需要额外维度）。风险：语义需作者确认，尤其 `group` 与 `kv_group_slots` 的关系。
   - 我没有擅自改生产解析器；建议先与作者对齐。

## 5. 续跑命令

```bash
# S3 AscendStore legacy 复跑
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a_ascent.sh s3-connector /workspace/results/prompts/s1-multiblock.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b_ascent.sh s3-connector /workspace/results/prompts/s1-multiblock.json'

# S5 AscendStore 并发
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_a_ascent.sh s5-concurrent-ascent /workspace/results/prompts/s2-concurrent.json'
docker exec mc_kvclient_nt bash -lc 'bash /workspace/pr4_stage_b_ascent.sh s5-concurrent-ascent /workspace/results/prompts/s2-concurrent.json'

# S3-layout（预期失败，用于复现 INVALID_KEY + 原生掩盖）
LAYOUT=1 docker exec mc_kvclient_nt bash -lc 'LAYOUT=1 bash /workspace/pr4_stage_a_ascent.sh s3-layout /workspace/results/prompts/s1-multiblock.json'
```

## 6. 下一步

1. 判定 S5 并发结果。
2. 用修好的夹具复跑 S3-layout，拿到 `external_missing` 事件作为“原生掩盖”证据。
3. 根据用户/作者意见决定 layout 方案；若扩展解析器，再验证 S=524288（无空隙）与 S>layer（有间隙，读侧仍是累计 offset）两种配置。
