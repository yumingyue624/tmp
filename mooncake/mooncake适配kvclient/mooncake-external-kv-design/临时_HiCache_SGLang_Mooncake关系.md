# HiCache、SGLang、Mooncake 的关系

更新时间：2026-11-16

---

## 0. 一句话

**HiCache 是 SGLang 的三级 KV 缓存功能；Mooncake 是 HiCache 的 L3 存储后端之一。**

```text
SGLang
└─ HiCache（三级缓存框架）
   ├─ L1：GPU HBM
   ├─ L2：CPU DRAM
   └─ L3：外部存储（可插拔）
      ├─ mooncake   ← Mooncake Store
      ├─ file
      ├─ hf3fs
      ├─ nixl
      ├─ aibrix
      └─ custom
```

---

## 1. HiCache 和 SGLang 的关系

HiCache 不是独立产品，是 **SGLang 自带的层级 KV 缓存功能**。

SGLang 文档原文：

> HiCache organizes GPU memory as L1, host memory as L2, and distributed storage as L3. It integrates distributed cache systems such as **Mooncake, 3FS, NIXL, and AIBrix KVCache**.

见：`D:\workspace\sglang\docs\docs\advanced_features\hicache_design.mdx`

| 层级 | 介质 | 范围 | 跨实例共享 |
|---|---|---|---|
| L1 | GPU HBM | 单个推理实例 | 否 |
| L2 | Host DRAM | 单个实例，节点本地 | 否 |
| L3 | 外部存储后端 | 由后端决定 | 取决于后端 |

关键点：

- L1/L2 是实例私有的；**L2 不能跨实例共享**。
- 跨实例复用必须走 L3。
- L3 后端由 `--hicache-storage-backend` 选择，Mooncake 是其中一个选项。

启动方式：

```bash
--enable-hierarchical-cache \
--hicache-storage-backend mooncake
```

---

## 2. Mooncake 和 HiCache 的关系

### Mooncake Store 是 HiCache 的 L3 后端

代码：

```python
class MooncakeStore(HiCacheStorage, MooncakeBaseStore):
```

见：`python/sglang/srt/mem_cache/storage/mooncake_store/mooncake_store.py:470`

`HiCacheStorage` 是抽象接口：

> HiCacheStorage is a class that provides a generic key-value interface for storing and retrieving KV cache.

见：`python/sglang/srt/mem_cache/hicache_storage.py:374-378`

所以：

- HiCache 负责 L1/L2/L3 的调度、命中、预取、回写；
- 具体 L3 读写由 `HiCacheStorage` 的实现负责；
- `MooncakeStore` 就是其中一个实现，背后是 Mooncake Store（对象存储 + master）。

### Mooncake 在 SGLang 里还有另外两条路径

| 路径 | 配置 | 作用 |
|---|---|---|
| **HiCache L3** | `--enable-hierarchical-cache --hicache-storage-backend mooncake` | HBM → CPU → Mooncake，做 L3 前缀缓存 |
| **Direct Linker** | `--enable-unified-cache-external-linker --unified-cache-external-linker-backend mooncake` | HBM → Mooncake → KVClient，外部统一缓存直连 |
| **Mooncake P2P** | `MooncakeConnector` / `MooncakeLayerwiseConnector` | P/D 节点之间直接搬 KV，不走 HiCache |

也就是说：

- **HiCache 使用 Mooncake Store** 作为 L3；
- **Direct Linker 也使用 Mooncake**，但不是 HiCache 的三级缓存路径；
- **Mooncake P2P** 和 HiCache 无关，它只是 Transfer Engine 直传。

---

## 3. 三者的关系图

```text
SGLang Runtime
│
├─ RadixAttention / HiRadixTree
│
├─ HiCache（三级缓存）
│  ├─ L1: GPU HBM
│  ├─ L2: CPU DRAM（实例私有）
│  └─ L3: HiCacheStorage 接口
│        └─ MooncakeStore
│             └─ Mooncake Store（分布式对象存储）
│
├─ Unified Cache External Linker
│  └─ mooncake_direct_linker
│       └─ Mooncake Store
│
└─ P/D Disaggregation
   └─ MooncakeConnector / MooncakeLayerwiseConnector
        └─ Mooncake Transfer Engine（点对点，不是 Store）
```

---

## 4. 和 vLLM-Ascend 的区别

vLLM-Ascend **没有 HiCache 这个名词**。对应关系：

| SGLang | vLLM-Ascend 对应 |
|---|---|
| HiCache L3 backend = mooncake | `AscendStoreConnector + backend=mooncake` |
| HiCache L3 backend = memcache | `AscendStoreConnector + backend=memcache` |
| HiCache 的 L1/L2/L3 分层 | vLLM-Ascend 没有公开的 HiCache 分层；用 Store connector + layerwise/offload |
| Mooncake P2P | `MooncakeConnector` / `MooncakeLayerwiseConnector` |

所以不要看到 “mooncake” 就以为是 HiCache；要看配置和代码路径。

---

## 5. 一句话总结

- **HiCache 是 SGLang 的功能**，负责 GPU/CPU/外部存储三级 KV 缓存。
- **Mooncake 是 HiCache 的 L3 后端之一**，通过 `MooncakeStore(HiCacheStorage)` 接入。
- **Mooncake 还有 Direct Linker 和 P2P 两种用法**，它们不是 HiCache。
- **vLLM-Ascend 没有 HiCache**，对应的是 `AscendStoreConnector + backend=mooncake/memcache`。

---

## 6. 证据索引

| 内容 | 文件:行号 |
|---|---|
| HiCache 三级设计、L3 后端列表 | `sglang/docs/docs/advanced_features/hicache_design.mdx` |
| `HiCacheStorage` 抽象接口 | `sglang/python/sglang/srt/mem_cache/hicache_storage.py:374-378` |
| `MooncakeStore` 实现 | `sglang/python/sglang/srt/mem_cache/storage/mooncake_store/mooncake_store.py:470` |
| `HiCacheStorage` 配置/扩展信息 | `hicache_storage.py:28、99` |
| Direct Linker | `sglang/python/sglang/srt/mem_cache/storage/mooncake_store/mooncake_direct_linker.py` |
| Mooncake P2P | `vllm-ascend/.../kv_p2p/mooncake_connector.py` |
