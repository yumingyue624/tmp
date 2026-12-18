# SGLang Direct linker 与普通 Host/HiCache 路径

**Direct linker 是 SGLang 将设备内存中的缓存直接对接外部存储的模块。** 对 Mooncake 而言，它使用 GPU/NPU 设备 buffer，不经过 CPU Host 缓存中转。

```text
普通 Host/HiCache 路径：
HBM ↔ CPU Host 内存 ↔ Mooncake

Direct linker 路径：
HBM ↔ Mooncake
```

| 对比 | 普通 Host/HiCache 路径 | Direct linker 路径 |
|---|---|---|
| Mooncake 使用的 buffer | CPU Host 内存地址 | GPU/NPU 设备内存地址 |
| CPU Host 缓存中转 | 需要 | 不需要 |
| 写入 | 先备份到 Host，再写外存 | 直接提交设备 buffer |
| 读回 | 先读到 Host，再搬回设备 | 直接读入设备 buffer，支持按层范围读取 |
| Key 构造 | Host 路径的规则 | Direct linker 的规则，当前位置后缀包含 `cp<rank>_pp<stage>` |

Direct linker 仍复用部分存储适配代码，因此源码中可能出现 `HiCacheStorageConfig`、`mem_pool_host` 等名字；这些名字本身不代表实际经过 CPU Host 内存。判断是否中转，应看实际注册和传输的 buffer 来自 Host pool 还是设备内存的 `DevicePoolEntry`。

以上路径描述的是缓存数据流，不表示完全不使用 CPU 控制逻辑。具体 GPU/NPU、传输协议和模型组合是否可用，还取决于对应 backend 的支持。

核查基线：SGLang `main@ab0a701fbc0907497c66abae78cb63f9880f4ac2`。

- [Direct linker：从设备缓存构建 pool，并对接 MooncakeStore](https://github.com/sgl-project/sglang/blob/ab0a701fbc0907497c66abae78cb63f9880f4ac2/python/sglang/srt/mem_cache/storage/mooncake_store/mooncake_direct_linker.py#L126)
- [DevicePoolEntry：设备 buffer 描述及对象内 offset](https://github.com/sgl-project/sglang/blob/ab0a701fbc0907497c66abae78cb63f9880f4ac2/python/sglang/srt/mem_cache/hybrid_cache/linker_pool_assembler.py#L23)
