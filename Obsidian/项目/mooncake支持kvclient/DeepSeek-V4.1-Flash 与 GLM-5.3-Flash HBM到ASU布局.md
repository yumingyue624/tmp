# DeepSeek-V4.1-Flash 与 GLM-5.3-Flash HBM → ASU 布局分析

> [!info] 口径说明
> 本文所有配置参数、HBM 排布、Mooncake 导出切片顺序与 512 B 对齐计算，均直接依据本地官方 `vllm-ascend` 与 `sglang` 仓库中的**官方教程 / Cookbook 常用配置**及真实源码核对，不依赖下游 PR 实现。

## 总览对比

| 模型 | 推理引擎 | 采用的官方常用配置 | ASU Namespace 划分（`base_kvns=tenant-a`, `pp=0`） | 非 512 B 对齐 Slice | 单 Key 总大小（512 B 对齐后） |
|---|---|---|---|---|---|
| **DeepSeek-V4.1-Flash** | **vLLM-Ascend** | A2/A3 Mooncake Pool（§5.4）· `block_size=128` · `use_layerwise=false` · Long KV BF16 + Indexer INT8 | `tenant-a_group0_pp0`（4 压缩源层）<br>`tenant-a_group2..11_pp0`（SWA 10×4 层，可选）<br>*Group 1 状态环跳过* | Group 0 Indexer Scale：<br>C2 `128 B`（+384 B）×3<br>C1 `256 B`（+256 B）×1 | Group 0：`370,688 B`（原始 `369,280 B` + 补齐 `1,408 B`）<br>SWA 每组：`524,288 B`（已对齐） |
| **DeepSeek-V4.1-Flash** | **SGLang Direct Linker** | H200 / 默认聚合 `KVLayout.V4`（`flashmla` FP8）· `page_size=256` · 强制 FP4 Indexer | `tenant-a_deepseek_v4_c2_pp0`（3 层）<br>`tenant-a_swa_pp0`（40 层 / +3 DSpark）<br>`tenant-a_deepseek_v4_c1_pp0`（1 层）<br>`..._c2_indexer_pp0` / `..._c1_indexer_pp0` | `c2`：`74,880 B`（+384 B）<br>`swa`：`149,760 B`（+256 B）<br>*`c1` 仅 1 层末片不补；两 Indexer 天然对齐* | `c2`：`225,408 B`<br>`swa`（40 层）：`6,000,384 B`<br>`c1`：`149,760 B`<br>`c2_idx` / `c1_idx`：`26,112 B` / `17,408 B` |
| **GLM-5.3-Flash** | **vLLM-Ascend** | 950DT (A5) TP8/PCP8 · MTP=5 · 自动 `block_size=1152`（9×128）· 主 KV FP8 · Indexer FP8 · SSM FP32 | `tenant-a_group0_pp0`（11 / +1 全注意力层）<br>`tenant-a_group2..4_pp0`（34 KDA 层分 12/11/11）<br>*Group 1 Tail 环跳过* | Group 0 FP8 Indexer Scale：<br>每层 9 片 `128 B`（每片 +384 B，末层末片不补） | Group 0：`7,146,624 B`（11 层）/ `7,796,352 B`（12 层）<br>Group 2：`6,881,280 B`；Group 3/4：`6,307,840 B` |
| **GLM-5.3-Flash** | **SGLang Direct Linker** | B200 CUDA（无 MTP）· TP4 · `page_size=256` · TRTLLM raw FP8 主 KV · FP8 Indexer（`kpool=4`） | `tenant-a_k_pp0`（11 层）<br>`tenant-a_indexer_pp0`（11 层）<br>`tenant-a_mamba_pp0`（34 层，Key 带 `tp{r}`） | `indexer`：每层 `8,448 B` 单 Slice（+256 B，末层不补） | `k`：`1,441,792 B`（已对齐）<br>`indexer`：`95,488 B`<br>`mamba`：`36,904,960 B`（已对齐） |

---

## 1. DeepSeek-V4.1-Flash

核心架构参数（40 层隐藏层 + 3 层 DSpark draft，`head_dim=512`，`index_head_dim=128`，`sliding_window=128`）：
- 压缩 KV 源层 `kv_source_layer_ids = [2, 8, 14, 20]`：其中 `L2/L8/L14` 压缩比为 `2`（C2），`L20` 压缩比为 `1`（C1，同时也是 candidate 源层）。
- `compress_ratios = [0, 0] + [2]*18 + [1]*20`（另含 3 层 SWA-only 的 DSpark draft）。

### 1.1 vLLM-Ascend（官方 A2/A3 Mooncake Pool 配置 §5.4）

![DeepSeek-V4.1-Flash HBM -> ASU 布局（vLLM-Ascend）](assets/dsv41_vllm_hbm_to_asu.svg)

**官方配置与布局要点**
- **配置依据**：`DeepSeek-V4.1-Flash.md` §5.4 显式采用 `AscendStoreConnector` + `backend: "mooncake"`、`--block-size 128`、`use_layerwise: false`（CED 混合注意力不支持 layerwise pooling）；`--kv-cache-dtype` 默认 `auto`，由硬件能力 `DSV41_PACKED_CACHE` 自动决定 HBM 布局。
- **Group 0 按层名字典序导出**：HBM 中每个物理 slab 内部为 `[long_kv_cache | indexer.k | indexer.scale]`，但 `pool_worker.py` 在 `_infer_cache_group_metadata()` 中按层名字典序排序（`.indexer.k_cache` < `.long_kv_cache`），因此每层提交顺序为 **K → Scale → Long KV**：
  - C2 源层（`L2/L8/L14`，64 行）：`8,192 B`（INT8 K）→ `128 B`（FP16 Scale，**补齐 384 B**）→ `65,536 B`（BF16 Long KV），单层步长 `74,240 B`；
  - C1 源层（`L20`，128 行）：`16,384 B`（INT8 K）→ `256 B`（FP16 Scale，**补齐 256 B**）→ `131,072 B`（BF16 Long KV，末片已对齐）；
  - Group 0 合计 `370,688 B`（原始 `369,280 B` + 累计补齐 `1,408 B`）。
- **Group 1 与 SWA 组**：
  - Group 1（3 层 `CircularBufferSpec` 压缩器状态环）`prefix_cacheable=False`，始终跳过；
  - Group 2..11（10 组 × 4 层 SWA，每层 `131,072 B` = `524,288 B`/组）及可选 DSpark Group 12（3 层 `393,216 B`）仅在 `--no-swa-bounded-replay` 时写入（PD Prefill 开启 `--swa-bounded-replay` 时跳过）。

> [!note] A5 / 950DT 硬件布局差异
> A5 自动启用 `uses_a5_packed_cache() == True`（packed FP4/MXFP8）：
> - Group 0：C2 层为 `4,096 B` K + `256 B` Scale（**+256 B 补齐**）+ `20,480 B` Long KV（×3）；C1 层（L20）为 `8,192 B` K + `512 B` Scale + `8,704 B` `k_cache_folded` + `40,960 B` Long KV，合计 `133,632 B`（原始 `132,864 B` + 补齐 `768 B`）。
> - SWA 每层为 `69,632 B`（`128 × 544 B`），天然 512 B 对齐。

---

### 1.2 SGLang Direct Linker（官方 H200 / 默认聚合 `KVLayout.V4`）

![DeepSeek-V4.1-Flash HBM -> ASU 布局（SGLang Direct Linker）](assets/dsv41_sglang_hbm_to_asu.svg)

**官方配置与布局要点**
- **配置依据**：SGLang 对 DeepSeek-V4.1-Flash 固定 `page_size=256`，CUDA 默认 `kv_cache_dtype=fp8_e4m3`，Indexer 强制 FP4（`force_fp4=True`，`68 B/slot`）；在 H200 以及未显式设置 `SGLANG_DSV4_KV_LAYOUT` 的聚合部署（`TP > 1`）中，默认选用 `flashmla` + `KVLayout.V4`。
- **5 个独立 ASU Namespace（TP 间副本共享，C2 `CompressStatePool` 请求私有不导出）**：
  - `tenant-a_deepseek_v4_c2_pp0`（3 层，128 slot/page）：每层 `74,880 B`（`130×576`，`%512=128`），前 2 层各补齐 **`384 B`** 至 `75,264 B`，末层不补 = `225,408 B`；
  - `tenant-a_swa_pp0`（40 层，可选 +3 层 DSpark，256 slot/page）：每层 `149,760 B`（`260×576`，`%512=256`），前 39 层各补齐 **`256 B`** 至 `150,016 B`，末层不补 = `6,000,384 B`（开启 `--enable-encoder-swa-bounded-replay` 时完全省略该 namespace）；
  - `tenant-a_deepseek_v4_c1_pp0`（1 层 L20）：`149,760 B`（仅 1 层即为末片，尾部不补齐）；
  - `tenant-a_deepseek_v4_c2_indexer_pp0`（3 层 × `8,704 B` = `26,112 B`）与 `tenant-a_deepseek_v4_c1_indexer_pp0`（1 层 `17,408 B`）：均为 512 B 整数倍，天然对齐。

> [!note] B200 / GB300 PD 默认配置差异
> SM100/SM103 在 PD 分离模式（或 `attn_tp_size=1`）下默认选用 `flashmla_mega`（`KVLayout.V41 + V41_FP4` 或 `V41_NEW + V41_FP4_NEW`）：
> - `swa = 135,168 B/层`、`c1 = 73,728 B/层`、`c2 = 36,864 B/层`、`c1_indexer = 17,408 B`、`c2_indexer = 8,704 B`——**5 个 namespace 全部天然 512 B 对齐**。

---

## 2. GLM-5.3-Flash

核心架构参数（`3:1` 混合架构，45 层隐藏层 + 1 层全注意力 MTP 层 `L45`）：
- **11 个全注意力 NoPE DSA 层**：`[3, 7, 11, 15, 19, 23, 27, 31, 35, 39, 43]`（`kv_lora_rank=512`，`qk_rope_head_dim=0`，`index_head_dim=128`，**`index_kpool=4`**）。
- **34 个线性 KDA 层**：其余隐藏层（`linear_num_heads=64`，`linear_head_dim=128`，`linear_conv_kernel_dim=4`）。

### 2.1 vLLM-Ascend（官方 950DT / A5 配置）

![GLM-5.3-Flash HBM -> ASU 布局（vLLM-Ascend）](assets/glm53_flash_vllm_hbm_to_asu.svg)

**官方配置与布局要点**
- **配置依据**：`GLM5.3-Flash.md` 中 950DT（8×96GB）单机 TP8 与 PD+KV Pool（`use_layerwise: false`）均采用 `kv_cache_dtype=fp8`、`indexer_kv_dtype=fp8`、`mamba_ssm_cache_dtype=auto (fp32)`、`num_spec=5`；`--block-size` 无需手传，由 `patch_mamba_config.py` 按 KDA 状态大小与主 MLA 单 token 字节数自动算得 **`1152 = 9 × 128`**（`scale = 9`）。
- **Group 0（`tenant-a_group0_pp0`，11 层 / +MTP 为 12 层，TP 间副本共享）**：
  - 主 MLA 为连续整块 `1152 × 528 = 608,256 B`（1 片，已对齐）；
  - FP8 Indexer 在 HBM 中按 9 个 `5,120 B` kernel 页交错存放 `K (4,096 B)` 与 `Scale (128 B)`（`small_page_size = 46,080 B`）。因 `fp8 != fp32` 且跨页非连续，`pool_worker` 将其拆成 **9 片 `4,096 B` K + 9 片 `128 B` Scale** 依次发送；每片 `128 B` Scale 后均需补齐 **`384 B`**（末层最后一片不补），单层 19 片步长 `649,728 B`，11 层总计 `7,146,624 B`（含 MTP 12 层为 `7,796,352 B`）。
- **Group 1（Indexer Tail 环，`9,216 B`）**：`prefix_cacheable=False`，跳过不落盘。
- **Group 2 / 3 / 4（34 个 KDA 线性层按 `12 / 11 / 11` 分组，按 TP/PCP 分片）**：每层 2 片 `conv_state (49,152 B)` + `recurrent_state (524,288 B)` = `573,440 B`，全程天然 512 B 对齐（Group 2 = `6,881,280 B`，Group 3/4 = `6,307,840 B`）。

> [!note] A3 常用配置差异
> A3 官方推荐 `int8` 主 KV + `bf16` Indexer + `bf16` SSM（TP16 自动 `block_size=384`；PD Prefill PCP8 自动 `block_size=640`）：BF16 Indexer 无独立 Scale，单片连续为 `24,576 B` / `40,960 B`，此时所有 Group 均天然 512 B 对齐。

---

### 2.2 SGLang Direct Linker（官方 B200 CUDA 无 MTP 配置）

![GLM-5.3-Flash HBM -> ASU 布局（SGLang Direct Linker）](assets/glm53_flash_sglang_hbm_to_asu.svg)

**官方配置与布局要点**
- **配置依据**：官方 B200 配方（`test_glm53_flash_b200.py`）使用 `--tp-size 4 --dsa-prefill-backend trtllm --dsa-decode-backend trtllm --kv-cache-dtype fp8_e4m3`，自动推导 `page_size = 64 × index_kpool = 256`。
- **3 个独立 ASU Namespace**：
  - `tenant-a_k_pp0`（11 层，TP 间副本共享）：TRTLLM raw FP8 NoPE 每层 `256 × 512 = 131,072 B`（已对齐，11 层 `1,441,792 B`）；
  - `tenant-a_indexer_pp0`（11 层，TP 间副本共享）：`kpool=4` 压缩为 64 行/页，页内 `[64×128 B FP8 K | 64×4 B FP32 Scale]` 合并为 **1 个 `8,448 B` slice**（`%512=256`），前 10 层各补齐 **`256 B`** 至 `8,704 B`，末层不补 = `95,488 B`；
  - `tenant-a_mamba_pp0`（34 层，按 TP4 分片，Key 内带 `tp{r}` 区分）：`DevicePoolEntry.get_page_buffer_meta()` 按 `components` 外层循环顺序，**先连续排满全部 34 层 `temporal`（`34 × 1,048,576 = 35,651,584 B`），再连续排满全部 34 层 `conv`（`34 × 36,864 = 1,253,376 B`）**，单 slot 总计 `36,904,960 B`，天然 512 B 对齐。

> [!warning] 当前 SGLang Direct Linker 限制与 H200 差异
> - **MTP 限制**：`linker_pool_assembler.py:560-568` 明确拒绝为 `FULL + MAMBA` 混合模型挂载 NEXTN/EAGLE packed draft pool（会直接抛出 `ValueError`），因此当前仅支持无 MTP 的混合 KDA 部署。
> - **H200 BF16 TP8 配置**：主 KV 为 `262,144 B/层`，`temporal` 为 `524,288 B/层`，`conv` 为 `18,432 B/层`（均已对齐）；`indexer` 依然为 `8,448 B/层` 需补齐 `256 B`。

---

## 3. 官方依据索引

| 模块 | 官方文件 |
|---|---|
| vLLM-Ascend DeepSeek-V4.1-Flash 教程 & 布局 | `vllm-ascend/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md`<br>`vllm-ascend/vllm_ascend/models/deepseek_v41/cache_config.py`<br>`vllm-ascend/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py` |
| vLLM-Ascend GLM-5.3-Flash 教程 & 布局 | `vllm-ascend/docs/source/tutorials/models/GLM5.3-Flash.md`<br>`vllm-ascend/vllm_ascend/models/glm5next/{cache_config.py,cache_views.py,kda.py,kv_cache.py}`<br>`vllm-ascend/vllm_ascend/patch/worker/patch_mamba_config.py` |
| SGLang DeepSeek-V4.1-Flash Cookbook & 布局 | `sglang/docs/cookbook/autoregressive/DeepSeek/DeepSeek-V4_1.mdx`<br>`sglang/docs/src/snippets/configs/deepseek-ai/deepseek-v4_1.jsx`<br>`sglang/python/sglang/kernels/ops/attention/dsv4/kv_layout.py`<br>`sglang/python/sglang/srt/mem_cache/deepseek_v4_memory_pool.py` |
| SGLang GLM-5.3-Flash 配方 & Direct Linker | `sglang/test/registered/e2e/models/test_glm53_flash_b200.py`<br>`sglang/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py`<br>`sglang/python/sglang/srt/mem_cache/storage/mooncake_store/{mooncake_direct_linker.py,mooncake_store.py}` |
