# PR #4 架构图

比较基线：`4d40d435f4f93cc858616f5dad1432742037119b`。
PR head：`14f9b507394366b58340fcb61154a82a41a84aae`。

这组图从 Git 提交对象读取代码，不包含本地工作区未提交修改。图描述当前代码，不代表 ASU 硬件能力或聚合完整发布已经通过验证。

## 阅读入口

- [类与接口改动图](01-pr4-class-architecture-v2.excalidraw)：主图，原有类及其修改 / 新增方法。
- [后端内部调用图](02-pr4-backend-detail-v2.excalidraw)：key、offset、SDK 与任务完成机制。
- 每张均提供同名 PNG 和 SVG 预览；Excalidraw 文件可编辑。

灰色：Mooncake 原有未改；蓝色：同事基线提供并复用；橙色：本 PR 修改已有实现；绿色：本 PR 新增。

## 精确源码依据

- Python 配置递归展开：修改：[源码 mooncake-integration/store/store_py.cpp:2457](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-integration/store/store_py.cpp#L2457)。
- Client 写入 / 删除汇合辅助：新增：[源码 mooncake-store/src/client_service.cpp:2027](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/client_service.cpp#L2027)。
- Client Put / Upsert / Batch / Remove：修改：[源码 mooncake-store/src/client_service.cpp:2061](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/client_service.cpp#L2061)。
- ExternalStoreBackend：五个新增虚方法：[源码 mooncake-store/include/storage/external_store_backend.h:38](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/include/storage/external_store_backend.h#L38)。
- RealClient 范围写：修改；start/end/revoke 不新增外部处理：[源码 mooncake-store/src/real_client.cpp:7400](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/real_client.cpp#L7400)。
- KvClientBackend key 身份：修改：[源码 mooncake-store/src/storage/kvclient_backend.cpp:213](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/storage/kvclient_backend.cpp#L213)。
- KvClientBackend 配置解析：新增：[源码 mooncake-store/src/storage/kvclient_backend.cpp:287](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/storage/kvclient_backend.cpp#L287)。
- KvClientBackend 外部查询：修改：[源码 mooncake-store/src/storage/kvclient_backend.cpp:398](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/storage/kvclient_backend.cpp#L398)。
- KvClientBackend 读偏移：修改：[源码 mooncake-store/src/storage/kvclient_backend.cpp:481](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/storage/kvclient_backend.cpp#L481)。
- KvClientBackend 描述符构建：新增：[源码 mooncake-store/src/storage/kvclient_backend.cpp:628](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/storage/kvclient_backend.cpp#L628)。
- KvClientBackend 逐 key 结果归并：新增：[源码 mooncake-store/src/storage/kvclient_backend.cpp:707](https://github.com/yumingyue624/Mooncake/blob/14f9b507394366b58340fcb61154a82a41a84aae/mooncake-store/src/storage/kvclient_backend.cpp#L707)。

## 语义边界

- Put / Upsert：先提交外部，执行原生，等待外部；按 key 任一端成功则成功。
- Remove：外部先提交，原生按 force 删除，等待外部并记录失败；最终返回原生删除结果。
- 范围写：在 RealClient 取得原生 put session 校验后的 slices / replicas 后新增外部提交，不是独立的 external-only session 实现。
- 聚合：配置、编码及读写基址已接入；成员就绪、整对象可见性、ASU 容量与并发能力须另行验证。
