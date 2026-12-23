> [!info] 口径说明
> 本文所有配置参数、HBM 排布、Mooncake 导出切片顺序与 512 B 对齐计算，均以官方正式发布版本 **`vllm-ascend v0.30.0`** 与 **`sglang v0.5.23`** 源码及对应教程/配方为准，其中 DeepSeek-V4.1-Flash 的 vLLM-Ascend SWA 物理布局按 KVClient 的 SWA 合并映射逻辑绘制。

## 总览对比

| 模型 | 推理引擎 | 采用的官方常用配置 | ASU Namespace 划分（`base_kvns=tenant-a`, `pp=0`） | 非 512 B 对齐 Slice | 单 Key 总大小（512 B 对齐后） |
|---|---|---|---|---|---|
| **DeepSeek-V4.1-Flash** | **vLLM-Ascend** | §5.4 A2 Mooncake Pool（非 A5 通用布局）· `block_size=128` · `use_layerwise=false` · Long KV BF16 + Indexer INT8 | `tenant-a_group0_pp0`（4 压缩源层）<br>`tenant-a_swa_pp0`（Group 2–11 合并，可追加 Group 12）<br>*Group 1 状态环跳过* | Group 0 Indexer Scale：<br>C2 `128 B`（+384 B）×3<br>C1 `256 B`（+256 B）×1 | Group 0：`370,688 B`（原始 `369,280 B` + 补齐 `1,408 B`）<br>SWA 合并后 `5,242,880 B`（含 3 层 draft 时为 `5,636,096 B`） |
| **DeepSeek-V4.1-Flash** | **SGLang Direct Linker** | H200 / 默认聚合 `KVLayout.V4`（`flashmla` FP8）· `page_size=256` · 强制 FP4 Indexer | `tenant-a_deepseek_v4_c2_pp0`（3 层）<br>`tenant-a_swa_pp0`（40 层 / +3 DSpark）<br>`tenant-a_deepseek_v4_c1_pp0`（1 层）<br>`..._c2_indexer_pp0` / `..._c1_indexer_pp0` | `c2`：`74,880 B`（+384 B）<br>`swa`：`149,760 B`（+256 B）<br>*`c1` 仅 1 层末片不补；两 Indexer 天然对齐* | `c2`：`225,408 B`<br>`swa`（40 层）：`6,000,384 B`<br>`c1`：`149,760 B`<br>`c2_idx` / `c1_idx`：`26,112 B` / `17,408 B` |
| **GLM-5.3-Flash** | **vLLM-Ascend** | 950DT (A5) §5.3 Prefill TP8 · `mtp_layers=1` · `num_speculative_tokens=5` · 自动 `block_size=1152`（9×128）· 主 KV FP8 · Indexer BF16 · SSM FP32 | `tenant-a_group0_pp0`（11 / +1 全注意力层）<br>`tenant-a_group2..4_pp0`（34 KDA 层分 12/11/11）<br>*Group 1 Tail 环跳过* | 无（全部天然 512 B 对齐） | Group 0：`7,501,824 B`（11 层）/ `8,183,808 B`（12 层）<br>Group 2：`6,881,280 B`；Group 3/4：`6,307,840 B` |
| **GLM-5.3-Flash** | **SGLang Direct Linker** | **`v0.5.23` 暂不支持**（`linker_pool_assembler.py:569-575` 仅放行 `MLATokenToKVPool`，拒绝 `DSATokenToKVPool + MambaPool`） | — | — | — |

---

## 1. DeepSeek-V4.1-Flash

核心架构参数（40 层隐藏层 + 3 层 DSpark draft，`head_dim=512`，`index_head_dim=128`，`sliding_window=128`）：
- 压缩 KV 源层 `kv_source_layer_ids = [2, 8, 14, 20]`：其中 `L2/L8/L14` 压缩比为 `2`（C2），`L20` 压缩比为 `1`（C1，同时也是 candidate 源层）。
- `compress_ratios = [0, 0] + [2]*18 + [1]*20`（另含 3 层 SWA-only 的 DSpark draft）。

### 1.1 vLLM-Ascend（`v0.30.0` §5.4 A2 Mooncake Pool 配置 / 非 A5 通用布局）

![DeepSeek-V4.1-Flash HBM -> ASU 布局（vLLM-Ascend）](assets/dsv41_vllm_hbm_to_asu.svg)

**为什么 HBM 图中从左到右标的是 `③ → ① → ②`（以及 `Slab 余量` 的含义）**

图里从左到右画的是 **HBM 页内字节布局**（页内偏移从低到高），而圆圈里的 `① ② ③` 标的是 **导出写进 ASU 时的切片发送顺序**——这两者顺序相反，是因为 `vllm-ascend` 的 `pool_worker` 在导出时按 `layer_name` 做了字符串字典序排序。

1. **为什么 HBM 页内字节布局是 `[Long KV | Indexer K | Indexer Scale | Slab 余量]`？（决定从左到右的位置）**
   - 在 `vllm_ascend/worker/v2/attn_utils.py` 给共享页槽切 tensor view 时：
     - **`Long KV`**（`.long_kv_cache`）固定从每一页的 **`offset = 0`** 开始放；
     - **`Indexer`**（`.indexer.k_cache`，注意这里的 `K` 和 `Scale` 均属于 Indexer 而非主 KV）把起始偏移显式设为 `initial_offset = source_spec.unpadded_page_size_bytes`（即**紧贴在 Long KV 后面**），然后再依次切出 **`Indexer K`** 和 **`Indexer Scale`**。
   - 所以同一 block 在页内按字节偏移从低到高就是：`[ offset 0: Long KV ] -> [ Indexer K ] -> [ Indexer Scale ] -> [ Slab 余量 ]`。
   - **关于 `Slab 余量（57,216 B）`**：在 `vllm_ascend/models/deepseek_v41/cache_config.py` 的 `get_layer_tuples()` 中，4 个 Backing Tensor 槽（Slot 0–3）被 Group 0（Long KV + Indexer）、Group 1（C2 压缩器状态环，`131,072 B`）和 SWA Group 2..11（每层 `131,072 B`）共同复用，每槽单页步长取同一槽上各用途的最大值。前 3 个槽上 Group 0（C2 源层 L2/L8/L14）自身有效数据仅占 `65,536 + 8,192 + 128 = 73,856 B`，但为兼容同槽 `131,072 B` 的 Group 1 状态环与 SWA 页，单页仍按 `131,072 B` 步长分配；末尾多出的 `131,072 - 73,856 = 57,216 B` 即为页内未使用的 **Slab 余量**（不随 Slice 发送到 Mooncake / ASU）。第 4 个槽上的 L20（C1）有效数据为 `147,712 B`（已大于 SWA 的 `131,072 B` 且无 Group 1 状态环），因此页内占满无余量。

2. **为什么导出时顺序变成了 `① Indexer K → ② Indexer Scale → ③ Long KV`？（决定圆圈编号）**
   - AscendStore / Mooncake 并不是直接扫 HBM 地址导出，而是按 `vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py` 的 `_infer_cache_group_metadata()` 遍历 `kv_caches` 字典收集传输列表：
     ```python
     for phys in sorted(layer_names_by_physical):                 # 外层：按物理层号 L2 -> L8 -> L14 -> L20
         for layer_name in sorted(layer_names_by_physical[phys]): # 内层：按 layer_name 字典序排序！
             caches = self._as_cache_tuple(self.kv_caches[layer_name])
     ```
   - 同一个物理层（比如 Layer 2）在 Group 0 里有两个 key：`model.layers.2.self_attn.indexer.k_cache`（里面是 `(Indexer K, Indexer Scale)` 二元组）和 `model.layers.2.self_attn.long_kv_cache`（里面是 `Long KV`）。
   - 因为字母 **`i`**（`indexer`）排在 **`l`**（`long_kv_cache`）前面，`sorted(...)` 会把 **`.indexer.k_cache` 排在 `.long_kv_cache` 前面**，于是这一层被拆出的 3 个 Slice 发送顺序就变成了：**第 ① 片 `Indexer K`**（HBM 中间）→ **第 ② 片 `Indexer Scale`**（HBM 后边）→ **第 ③ 片 `Long KV`**（HBM 最前边）。L20 标成 `⑥、④、⑤` 同理（A5 上新增的 `.indexer.k_cache_folded` 字典序同样在 `.long_kv_cache` 之前）。
   - 同时因为字典序把非对齐的 Indexer Scale（`128 B` / `256 B`）夹在了 Indexer K 和 Long KV 中间，4 个源层的 Scale 后面全都有 Slice 跟着，因此 4 个 Scale 全部要补齐到 512 B（累计补齐 `3×384 + 256 = 1,408 B`）。

3. **HBM 里 Group 0（C2 / C1）、Group 1、Group 2..11 / 12 的地址关系是什么？**
   - 在 `vllm_ascend/models/deepseek_v41/cache_config.py`（`get_deepseek_v41_kv_cache_config()`）与 `vllm_ascend/worker/v2/attn_utils.py`（`_allocate_kv_cache()`）中，**4 个 Slot（Slot 0–3）分别拥有独立的 Backing Tensor，各自内部按固定页步长寻址，Slot 之间不保证设备虚拟地址连续**；实际底层 HBM 物理地址映射由驱动管理：
     - **Slot 0 / 1 / 2**（各 `num_blocks × 131,072 B`）：承载 `L2`、`L8`、`L14` 的 C2 源层，同时被对应 Group 1 状态环、主干 SWA（`L0/4/…/36`、`L1/5/…/37`、`L2/6/…/38`）及 DSpark Draft 3 层复用；
     - **Slot 3**（`num_blocks × 147,712 B`）：承载 `L20` 的 C1 源层，同时被主干 SWA（`L3/7/…/39`）复用（无 Group 1 状态环，也无 Draft）。
   - **Group 0 的 C2（L2/L8/L14）与 C1（L20）**：分属 4 个独立 Backing Tensor，彼此不保证虚拟地址连续；只有**同一 Slot 内部、同一 `block_id` 页内**的 `[Long KV | Indexer K | Indexer Scale]` 按页内字节偏移紧邻排布。
   - **Group 1 与 Group 2..11 / 12（SWA）**：通过全局 Block Manager 分配**互不重叠的独立 `block_id`** 来复用这 4 个 Slot（不排除相邻 `block_id` 恰好落在同一 Slot 的相邻页上），因此各逻辑 Group 互不覆盖、逻辑上各自独立寻址。

**官方配置与布局要点**
- **配置依据**：`DeepSeek-V4.1-Flash.md` §5.4 显式采用 `AscendStoreConnector` + `backend: "mooncake"`、`--block-size 128`、`use_layerwise: false`（CED 混合注意力不支持 layerwise pooling）；`--kv-cache-dtype` 默认 `auto`，由硬件能力 `DSV41_PACKED_CACHE` 自动决定 HBM 布局。
- **Group 0 按层名字典序导出**：HBM 中每个物理 slab 内部为 `[long_kv_cache | indexer.k | indexer.scale]`，但 `pool_worker.py` 在 `_infer_cache_group_metadata()` 中按层名字典序排序（`.indexer.k_cache` < `.long_kv_cache`），因此每层提交顺序为 **Indexer K → Indexer Scale → Long KV**：
  - C2 源层（`L2/L8/L14`，64 行）：`8,192 B`（INT8 K）→ `128 B`（FP16 Scale，**补齐 384 B**）→ `65,536 B`（BF16 Long KV），单层步长 `74,240 B`；
  - C1 源层（`L20`，128 行）：`16,384 B`（INT8 K）→ `256 B`（FP16 Scale，**补齐 256 B**）→ `131,072 B`（BF16 Long KV，末片已对齐）；
  - Group 0 合计 `370,688 B`（原始 `369,280 B` + 累计补齐 `1,408 B`）。
- **Group 1 与 SWA 组**：
  - Group 1（3 层 `CircularBufferSpec` 压缩器状态环）`prefix_cacheable=False`，始终跳过；
  - Group 2..11（10 组 × 4 层 SWA，每层 `131,072 B` = `524,288 B`/组）及可选 DSpark Group 12（3 层 `393,216 B`）；当 KVClient 配置 `swa_bounded_replay=true` 时跳过 SWA 映射（`v0.30.0` 引擎侧本身无 `--swa-bounded-replay` 参数）。
  - **KVClient 合并 SWA**。Mooncake 各组从 offset 0 单独提交。`AppendVllmDsv4SwaLayout()` 为每组分配基址，`NamespaceMapping::RemapGnsidAndOffset()` 将其映射到同一个 `tenant-a_swa_pp0`。同一 block 的 Group 2–11 按组号连续写入，物理 offset 为 `(group_id - 2) × 524,288 + 组内 offset`。40 个 Slice 均天然对齐，共 `5,242,880 B`。启用 3 层 DSpark 时，Group 12 从该位置追加 `393,216 B`，对象总长为 `5,636,096 B`。

> [!note] A5 / 950DT 硬件布局差异（`DSV41_PACKED_CACHE`）
> A5 自动启用 `uses_a5_packed_cache() == True`（packed FP4/MXFP8）：
> - Group 0：C2 层为 `4,096 B` K + `256 B` Scale（**+256 B 补齐**）+ `20,480 B` Long KV（×3）；C1 层（L20）为 `8,192 B` K + `512 B` Scale + `8,704 B` `k_cache_folded` + `40,960 B` Long KV，13 片合计 `133,632 B`（原始 `132,864 B` + 补齐 `768 B`）。
> - SWA 每层为 `69,632 B`（`128 × 544 B`），40 层合并 `2,785,280 B`（含 3 层 DSpark 为 `2,994,176 B`），天然 512 B 对齐；且 Slot 3 步长改由 SWA `69,632 B` 决定（L20 有效数据 `58,368 B`，页尾产生 `11,264 B` Slab 余量）。
> - 说明：`v0.30.0` 950DT (A5) 官方教程验证的是 Memcache 池，下方 A5 布局图的 ASU 部分按 KVClient 512 B 对齐与 SWA 合并规则推导。

![DeepSeek-V4.1-Flash HBM -> ASU 布局（vLLM-Ascend · A5 / 950DT）](assets/dsv41_vllm_a5_hbm_to_asu.svg)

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

### 2.1 vLLM-Ascend（`v0.30.0` · 950DT / A5 §5.3 Prefill 配置推导）

![GLM-5.3-Flash HBM -> ASU 布局（vLLM-Ascend）](assets/glm53_flash_vllm_hbm_to_asu.svg)

**官方配置与布局要点**
- **配置依据**：`v0.30.0` `GLM5.3-Flash.md` 中，§5.3 950DT PD Prefill 采用 `TP8`、`--kv-cache-dtype fp8`、`mamba_ssm_cache_dtype=auto (fp32)`、`model.mtp_layers=1`、`model.vllm.num_speculative_tokens=5`（注：§5.1 单机 950DT 为 `num_spec=3`，§5.4 PD+KV Pool 仅给出 A3 Memcache 与 A2 Mooncake 示例，未提供 950DT Mooncake Pool 示例；本节按 §5.3 950DT 参数假设以 `use_layerwise: false` 接入 Mooncake/ASU 推导布局）。`--block-size` 由 `patch/platform/patch_mamba_config.py` 按 KDA 状态大小与主 MLA 单 token 字节数自动算得 **`1152 = 9 × 128`**（`scale = 9`）。在 `v0.30.0` 正式版中，`glm5next/attention.py`（L101–109）固定将 Indexer 设为 **BF16（无量化 Scale）**。
- **Group 0（`tenant-a_group0_pp0`，11 层 / +MTP 为 12 层，TP 间副本共享）**：
  - 主 MLA 为连续整块 `1152 × 528 = 608,256 B`（`Main Slab`，1 片，已对齐）；
  - BF16 Indexer（`kpool=4`，288 压缩行）为连续整块 `288 × 128 × 2 = 73,728 B`（`Small Slab = 73,728 B`，无 Scale，1 片，已对齐）；
  - 单层仅 **2 片**，步长 `681,984 B`，**全程天然 512 B 对齐无需补齐**：11 层总计 `7,501,824 B`（含 MTP 12 层为 `8,183,808 B`）。
- **Group 1（Indexer Tail 环，`9,216 B`）**：复用 `Small Slab`（`73,728 B`，空余 `64,512 B`），`prefix_cacheable=False` 跳过不落盘。
- **Group 2 / 3 / 4（34 个 KDA 线性层按 `12 / 11 / 11` 分组，按 TP8 分片）**：复用 `Main Slab`（`608,256 B`，空余 `34,816 B`），每层 2 片 `conv_state (49,152 B)` + `recurrent_state (524,288 B)` = `573,440 B`，全程天然 512 B 对齐（Group 2 = `6,881,280 B`，Group 3/4 = `6,307,840 B`）。

> [!note] A3 默认配置与后续版本差异
> - A3 默认采用 **INT8 主 KV、BF16 Indexer、BF16 Conv State 和 FP32 Recurrent State**（`mamba_utils.py` 中 `mamba_ssm_cache_dtype="auto"` 默认 `torch.float32`）。官方单机 `TP16`、`num_spec=5` 时 `block_size=640`（BF16 Indexer `40,960 B`），PD Prefill `TP8`、`num_spec=3` 时 `block_size=1,152`（BF16 Indexer `73,728 B`），所有 Group 均天然 512 B 对齐。
> - `v0.30.0` 之后的开发分支才新增 `--attention_config.indexer_kv_dtype fp8`（9 个 `5,120 B` 交错页，单层 19 片需补齐 Scale）。

---

### 2.2 SGLang Direct Linker（`v0.5.23` 暂不支持）

> [!warning] `sglang v0.5.23` 暂不支持 GLM-5.3-Flash Direct Linker
> - 在 `sglang v0.5.23` 中，GLM-5.3-Flash 的 HBM 缓存池（`DSATokenToKVPool` + `IndexKeyCache` + `MambaPool`）和 B200 配方（`test_glm53_flash_b200.py`）均已存在，但 `linker_pool_assembler.py:_build_mamba_device_pool_group()`（L569–575）仅放行 `MLATokenToKVPool`，遇到 `DSATokenToKVPool + MambaPool` 会直接抛出 `ValueError`，同时也不支持 packed MTP draft pool。
> - `DSATokenToKVPool + MambaPool` 接入 Direct Linker 是在 `v0.5.23` 之后（PR #49355 / `v1.0.0`）才合入的功能。
> - 预绘的参考布局图仍保留在 `assets/glm53_flash_sglang_hbm_to_asu.svg`（及 `.excalidraw`）以备后续版本升级复用，此处暂不作为 `v0.5.23` 正式支持方案展开。

- **附：`v0.5.23` HBM 缓存池分配事实（B200 TP4，无 MTP，`page_size=256`）**：
  - `PoolName.KV`（11 层各独立 Tensor）：TRTLLM raw FP8 NoPE，`256 × 512 = 131,072 B/页`；
  - `PoolName.INDEXER`（11 层各独立 `IndexKeyCache` Tensor，`kpool=4`）：单页 `[64×128 B FP8 K | 64×4 B FP32 Scale]` = `8,448 B/页`；
  - `PoolName.MAMBA`（34 层，TP4 分片）：常规路径下为 `temporal`（`[34, size+1, 16, 128, 128]` FP32，单 slot `1,048,576 B/层`）与 `conv`（`[34, size+1, 3, 6144]` BF16，单 slot `36,864 B/层`）各分配 **1 块整 Tensor**，各层为其切片 view。
  - 若为 **H200 BF16 TP8** 配置，主 KV 为 `262,144 B/层`、`temporal` 为 `524,288 B/层`、`conv` 为 `18,432 B/层`，Indexer 仍为 `8,448 B/层`（512 B 对齐需补 `256 B`）。

---

## 3. 官方依据索引

| 模块 | 官方文件 |
|---|---|
| vLLM-Ascend DeepSeek-V4.1-Flash 教程 & 布局 | `vllm-ascend/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md`<br>`vllm-ascend/vllm_ascend/models/deepseek_v41/cache_config.py`<br>`vllm-ascend/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py` |
| vLLM-Ascend GLM-5.3-Flash 教程 & 布局 | `vllm-ascend/docs/source/tutorials/models/GLM5.3-Flash.md`<br>`vllm-ascend/vllm_ascend/models/glm5next/{attention.py,cache_config.py,cache_views.py,kda.py,kv_cache.py}`<br>`vllm-ascend/vllm_ascend/patch/platform/patch_mamba_config.py` |
| SGLang DeepSeek-V4.1-Flash Cookbook & 布局 | `sglang/docs/cookbook/autoregressive/DeepSeek/DeepSeek-V4_1.mdx`<br>`sglang/docs/src/snippets/configs/deepseek-ai/deepseek-v4_1.jsx`<br>`sglang/python/sglang/kernels/ops/attention/dsv4/kv_layout.py`<br>`sglang/python/sglang/srt/mem_cache/deepseek_v4_memory_pool.py` |
| SGLang GLM-5.3-Flash 配方 & Direct Linker | `sglang/test/registered/e2e/models/test_glm53_flash_b200.py`<br>`sglang/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py`<br>`sglang/python/sglang/srt/mem_cache/storage/mooncake_store/{mooncake_direct_linker.py,mooncake_store.py}` |
