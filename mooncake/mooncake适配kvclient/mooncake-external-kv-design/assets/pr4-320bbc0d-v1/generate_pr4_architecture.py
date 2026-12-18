from pathlib import Path
import json
import subprocess

HERE = Path(__file__).resolve().parent
BASE = '4d40d435f4f93cc858616f5dad1432742037119b'
HEAD = '320bbc0d1b053dbc36da75798c92658eab5fdc2b'
REPO = Path('D:/workspace/Mooncake')

# Reuse only the existing renderer definitions, without running its old figures.
renderer = (HERE.parent / 'generate_figures.py').read_text(encoding='utf-8')
exec(compile(renderer.split("f=Figure('01-architecture'")[0], 'figure_renderer', 'exec'))
ROOT = HERE
C.update(gray='#64748b', gray_bg='#f1f5f9', blue='#2563a6', blue_bg='#edf5ff',
         amber='#a65c00', amber_bg='#fff3dc', green='#13734a', green_bg='#eaf8ef',
         ink='#172b43')


def label(f, x, y, w, text, size=20, color='ink', h=None):
    # Allow enough width for Excalidraw's monospace Latin glyphs as well as CJK fallback.
    units = max(sum(1 if ord(c) > 127 else .61 for c in line) for line in text.splitlines())
    size = min(size, int((w-8) / max(1, units)))
    f.text(x, y, w, h or (text.count('\n') + 1) * size * 1.3,
           text, size, C[color], align='left')


def panel(f, x, y, w, h, title, color='gray'):
    f.rect(x, y, w, h, 'gray')
    f.rect(x, y, w, 66, color)
    label(f, x+20, y+16, w-40, title, 24, color)


def row(f, x, y, w, h, text, color, size=21):
    f.rect(x, y, w, h, color)
    label(f, x+16, y+10, w-32, text, size, color)


def legend(f):
    items = [('gray', '原有 · Mooncake 原生，未改动'),
             ('blue', '基线 · 同事已提供，直接复用'),
             ('amber', '修改 · 本 PR 改了已有实现'),
             ('green', '新增 · 本 PR 新增方法 / 结构')]
    for i, (color, text) in enumerate(items):
        x = 80 + i * 540
        f.rect(x, 148, 510, 52, color)
        label(f, x+14, 159, 482, text, 20, color)


def finish(f):
    # Never replace a previously delivered or user-edited scene.
    assert not (ROOT / (f.name + '.excalidraw')).exists()
    f.export()
    raw = (ROOT / (f.name + '.excalidraw')).read_text(encoding='utf-8')
    scene = json.loads(raw)
    assert scene['type'] == 'excalidraw' and scene['version'] == 2
    assert '???' not in raw and '\ufffd' not in raw
    assert any('新增' in e.get('text', '') for e in scene['elements'])


f = Figure('01-pr4-class-architecture-v2', 2360, 1760,
           'PR #4  /  写入、范围写与删除：类与接口改动图',
           '精确比较：同事基线 4d40d435 → PR head 320bbc0d；仅展示关键方法，不是完整类声明。')
legend(f)
label(f, 80, 222, 2180,
      '阅读方向：上游入口 → Client 双路编排 / RealClient 范围写 → 外部接口 → KVClient 实现 → SDK / ASU', 23)
f.rect(40, 300, 2280, 1060, 'gray', True)
label(f, 65, 313, 690, 'Mooncake Store：已有原生路径 + 同事外存基线', 23)

# Relationships are drawn first so class contents remain unobstructed.
f.arrow([(730, 510), (850, 510)], 'amber')
label(f, 744, 473, 105, '委托', 19, 'amber')
f.arrow([(1510, 510), (1630, 510)], 'green')
label(f, 1520, 473, 106, '新增调用', 17, 'green')
f.arrow([(730, 620), (790, 620), (790, 350), (1570, 350), (1570, 620), (1630, 620)], 'amber', True)
label(f, 1010, 314, 500, '范围写：RealClient 直接调用外部接口', 20, 'amber')
f.arrow([(1180, 990), (1180, 1080)], 'gray')
label(f, 1200, 1013, 280, '继续执行原生路径', 19, 'gray')
f.arrow([(1955, 950), (1955, 800)], 'blue', True)
label(f, 1765, 846, 175, '实现接口\nimplements', 20, 'blue')
f.arrow([(405, 1040), (405, 900)], 'gray')
label(f, 425, 946, 270, '调用 / HBM 地址与长度', 19, 'gray')
f.arrow([(1955, 1300), (1955, 1430)], 'green')
label(f, 1976, 1380, 285, 'SDK 请求 / 完成等待', 19, 'green')

panel(f, 80, 380, 650, 520, 'RealClient  ·  原有类')
row(f, 100, 466, 610, 76, '原有  put_from / batch_put_from\nbatch_put_from_multi_buffers → Client', 'gray', 20)
row(f, 100, 556, 610, 118,
    '修改  batch_put_from_multi_buffer_ranges()\n原生 session 校验后新增 PutRangesAsync 调用\n再执行原生范围传输，并汇合外部结果', 'amber', 20)
row(f, 100, 688, 610, 86,
    '原有  batch_put_session_start / end / revoke\n这三个方法未新增 KVClient 外部处理', 'gray', 20)
row(f, 100, 788, 610, 88,
    '基线  get session / 范围读 / 多 buffer 读\n同事已经接入，本 PR 未修改 RealClient 读路径', 'blue', 20)

panel(f, 850, 380, 660, 610, 'Client  ·  原有类，修改公共写 / 删入口')
row(f, 870, 466, 620, 104,
    '修改  Put / BatchPut\n修改  Upsert / BatchUpsert\n先提交外部写，再执行原生写', 'amber', 21)
row(f, 870, 584, 620, 78,
    '修改  Remove / BatchRemove\n先外部删除，再原生删除，最后等待外部', 'amber', 21)
row(f, 870, 676, 620, 112,
    '新增  FinishExternalPut() × 2 重载\n新增  FinishExternalRemove()\n封装等待、日志与逐 key 结果处理', 'green', 21)
row(f, 870, 802, 620, 160,
    '基线  external_store_backend_\n基线  WaitExternal / LoadExternalAsync\n基线  LoadExternalRangesAsync / QueryExternalAsync\n基线  内存注册 / 注销到外部后端', 'blue', 20)

panel(f, 1630, 380, 650, 420, '«interface» ExternalStoreBackend  ·  基线已有', 'blue')
row(f, 1650, 466, 610, 190,
    '新增  PutAsync(key, slices, tenant)\n新增  BatchPutAsync(keys, slices, tenant)\n新增  PutRangesAsync(keys, sources, dst_offsets, tenant)\n新增  RemoveAsync(key, tenant)\n新增  BatchRemoveAsync(keys, tenant)', 'green', 19)
row(f, 1650, 684, 610, 94,
    '基线  GetBatchAsync / GetRangesAsync\n基线  BatchExistsAsync / Wait\n基线  Init / Shutdown / 注册 / 注销', 'blue', 20)

panel(f, 1630, 950, 650, 350, 'KvClientBackend  ·  基线已有，实现上述接口', 'blue')
row(f, 1650, 1034, 610, 88,
    '新增  三种写方法 + 两种删除方法\n新增  布局解析、描述符构建与结果归并辅助方法', 'green', 20)
row(f, 1650, 1136, 610, 64,
    '修改  Init / EncodeKey\n修改  BatchExistsAsync / SubmitLoads', 'amber', 20)
row(f, 1650, 1214, 610, 64,
    '基线复用  SaveTask / Wait / WaitForCompletion\n基线复用  注册表 regions_ 与注册 / 注销', 'blue', 19)

panel(f, 850, 1080, 660, 220, '原生对象路径  ·  本 PR 保留已有机制')
label(f, 875, 1160, 610,
      'Master：PutStart / PutEnd / PutRevoke / Remove\nTE：原生副本数据传输\n原生副本状态与租约不等于 ASU 对象状态', 21, 'gray')

f.box(80, 1040, 650, 160,
      '上游 connector / 应用\n原始 key + Slice 列表 + 可选范围偏移\n无新增 payload gather / padding', 'gray', 23)
row(f, 80, 1230, 650, 90,
    '修改  Python setup 配置展开（store_py.cpp）\n支持嵌套 external_store_options → 点分配置项', 'amber', 20)
f.box(1630, 1430, 650, 130,
      'kv::KvClient SDK  ·  复用已有组件\nStoreAsync / BatchStoreAsync / DeleteAsync\nSDK transport → ASU', 'gray', 22)
label(f, 80, 1430, 1410,
      '颜色标的是相对同事基线的变化：\nClient、RealClient 不是新增类；ExternalStoreBackend、KvClientBackend 也已在基线存在。\n最新 head 的“范围写接入”位于 RealClient，未改 Client::BatchTransferWriteRanges。', 23)
row(f, 80, 1600, 1040, 112,
    '写入结果：按原始 key 汇合，原生 / 外部任一成功即可成功。\n删除结果：等待外部并记录失败，接口仍返回原生删除结果。\n两者均复用同事基线的任务句柄与 Wait。', 'green', 21)
row(f, 1160, 1600, 1120, 112,
    '范围写 ≠ 完整外部 put session：start / end / revoke 尚未联动 ASU。\n未画成已完成能力：跨 writer 的整对象就绪、ASU 并发写 / 容量验证。\n本图描述实际代码，不代表硬件验证已通过。', 'amber', 21)
finish(f)

f = Figure('02-pr4-backend-detail-v2', 2360, 1620,
           'PR #4  /  KVClientBackend：新增方法如何复用基线能力',
           '4d40d435 → 320bbc0d  |  key 编码、字节偏移、SDK 提交与逐 key 完成结果')
legend(f)
label(f, 80, 225, 2190, '同一个 KvClientBackend 中的内部步骤；这里的步骤框不是额外新增的类。', 23)

panel(f, 80, 300, 650, 220, '聚合配置  ·  新增结构与解析', 'green')
label(f, 105, 383, 600,
      'LayoutConfig / layout_\nParseLayoutConfig(options)\naggregation.dimensions.* / aggregation.shard_bytes\nPython 配置递归展开 → Init（修改）保存布局', 21, 'green')
panel(f, 850, 300, 650, 220, '对象身份  ·  EncodeKey 修改', 'amber')
label(f, 875, 383, 600,
      'ParseVllmKey / ValidateKeyLayout（新增）\n选中维度从身份移出，保留其余字段及原顺序\ntenant.MakeScopedKey(identity) → canonical XXH64\n未配置聚合：使用原始 key 身份', 21, 'amber')
panel(f, 1630, 300, 650, 220, '查询与删除共用同一 key 编码', 'amber')
row(f, 1650, 378, 610, 54,
    '修改  BatchExistsAsync：编码失败按原下标返回', 'amber', 19)
row(f, 1650, 444, 610, 60,
    '新增  RemoveAsync / BatchRemoveAsync\n使用 EncodeKey 后的 SDK key', 'green', 19)
f.arrow([(730, 410), (850, 410)], 'green')
f.arrow([(1500, 410), (1630, 410)], 'amber')

panel(f, 80, 650, 650, 245, '写入入口  ·  本 PR 新增', 'green')
label(f, 105, 733, 600,
      'PutAsync → StoreAsync\nBatchPutAsync → BatchStoreAsync\nPutRangesAsync → BatchStoreAsync\n调用方保留源数据至 Wait 返回', 23, 'green')
panel(f, 850, 650, 650, 245, 'SDK 描述符  ·  本 PR 新增', 'green')
label(f, 875, 733, 600,
      'BuildStoreEntries / AppendStoreEntries\nResolveBaseOffset / FindRegisteredMemory\n同一 key 的 Slice 顺序与显式 dst_offsets\n校验源注册区域、512 B 对齐与协议分段', 22, 'green')
panel(f, 1630, 650, 650, 245, 'kv::KvClient  ·  复用 SDK')
label(f, 1655, 733, 600,
      '写：StoreAsync / BatchStoreAsync\n删：DeleteAsync\n查：QueryAsync；读：BatchLoadAsync\n返回 SDK TaskId，完成由 Wait 获取', 22, 'gray')
f.arrow([(1175, 520), (1175, 650)], 'amber')
label(f, 1200, 565, 290, '编码 key / 提取 rank', 20, 'amber')
f.arrow([(405, 520), (405, 650)], 'green')
label(f, 430, 565, 290, '可选布局配置', 20, 'green')
f.arrow([(730, 775), (850, 775)], 'green')
f.arrow([(1500, 775), (1630, 775)], 'green')
f.arrow([(1955, 520), (1955, 650)], 'green')
label(f, 1980, 565, 285, '编码后的查询 / 删除', 19, 'green')

panel(f, 80, 1050, 650, 260, '读路径  ·  基线接口，内部实现部分修改', 'blue')
row(f, 100, 1132, 610, 62,
    '基线  GetBatchAsync / GetRangesAsync\nRealClient 已有 get session 继续复用', 'blue', 20)
row(f, 100, 1210, 610, 78,
    '修改  SubmitLoads：复用 EncodeKey / base_offset\nSDK offset = base_offset + source_offset', 'amber', 20)
panel(f, 850, 1050, 650, 260, '任务生命周期  ·  复用基线', 'blue')
label(f, 875, 1133, 600,
      'SaveTask(lambda) → TaskHandle\nClient / RealClient → WaitExternal → Wait\nWaitForCompletion → SDK Wait', 20, 'blue')
row(f, 870, 1220, 610, 69,
    '新增  WaitForKeyResults：还原逐 key 状态\n同 key 任意 descriptor 失败则该项失败', 'green', 19)
panel(f, 1630, 1050, 650, 260, '内存与连接  ·  复用基线', 'blue')
label(f, 1655, 1133, 600,
      'RegisterMemory / UnregisterMemory / regions_\nSupportsMemory：当前仅支持 device memory\n复用 SDK 初始化调用 / Shutdown / SDK context\n写入查已有 MR；不新增 payload 暂存池', 21, 'blue')
f.arrow([(1955, 895), (1955, 975), (1175, 975), (1175, 1050)], 'blue')
label(f, 1250, 933, 550, 'SDK TaskId → 保存任务 → 后续 Wait', 20, 'blue')
f.arrow([(405, 1050), (405, 975), (790, 975), (790, 590), (1570, 590), (1570, 835), (1630, 835)], 'blue', True)
label(f, 885, 546, 230, '读请求', 18, 'blue')
f.arrow([(1955, 1050), (1955, 1020), (1540, 1020), (1540, 925), (1175, 925), (1175, 895)], 'blue', True)
label(f, 1660, 982, 280, '注册信息供写入校验', 18, 'blue')

row(f, 80, 1380, 1040, 160,
    '偏移契约\n写：base_offset + 累计 Slice 偏移 / 显式 dst_offset\n读：base_offset + 调用方 source_offset\n聚合维度顺序：PP → PCP → DCP → layer → head/TP', 'green', 22)
row(f, 1160, 1380, 1120, 160,
    '评审边界\n① Init、EncodeKey、BatchExistsAsync、SubmitLoads 均有改动。\n② GetBatchAsync / GetRangesAsync、注册与任务机制来自基线。\n③ 不将“已提交范围写”画成“聚合对象已完整发布”。', 'amber', 22)
finish(f)

files = subprocess.check_output(
    ['git', '-C', str(REPO), 'diff', '--name-only', BASE, HEAD], text=True).splitlines()
assert len(files) == 7
sources = {}
for path in files:
    sources[path] = subprocess.check_output(
        ['git', '-C', str(REPO), 'show', f'{HEAD}:{path}'], encoding='utf-8')
assert 'PutRangesAsync' in sources['mooncake-store/src/real_client.cpp']
assert 'FinishExternalRemove' in sources['mooncake-store/src/client_service.cpp']
assert 'SubmitLoads' in sources['mooncake-store/src/storage/kvclient_backend.cpp']
manifest = {'pr': 'https://github.com/yumingyue624/Mooncake/pull/4',
            'base': BASE, 'head': HEAD, 'changed_files': files,
            'source': 'git object snapshots; dirty working tree excluded',
            'views': ['01-pr4-class-architecture-v2', '02-pr4-backend-detail-v2']}
(HERE / 'source-audit.json').write_text(json.dumps(manifest, ensure_ascii=True, indent=2), encoding='utf-8')
readme = '''# PR #4 架构图

比较基线：`4d40d435f4f93cc858616f5dad1432742037119b`。
PR head：`320bbc0d1b053dbc36da75798c92658eab5fdc2b`。

这组图从 Git 提交对象读取代码，不包含本地工作区未提交修改。图描述当前代码，不代表 ASU 硬件能力或聚合完整发布已经通过验证。

## 阅读入口

- [类与接口改动图](01-pr4-class-architecture-v2.excalidraw)：主图，原有类及其修改 / 新增方法。
- [后端内部调用图](02-pr4-backend-detail-v2.excalidraw)：key、offset、SDK 与任务完成机制。
- 每张均提供同名 PNG 和 SVG 预览；Excalidraw 文件可编辑。

灰色：Mooncake 原有未改；蓝色：同事基线提供并复用；橙色：本 PR 修改已有实现；绿色：本 PR 新增。

## 精确源码依据

'''
checks = [
    ('Python 配置递归展开：修改', 'mooncake-integration/store/store_py.cpp', 'flatten_options;'),
    ('Client 写入 / 删除汇合辅助：新增', 'mooncake-store/src/client_service.cpp', 'Client::FinishExternalPut('),
    ('Client Put / Upsert / Batch / Remove：修改', 'mooncake-store/src/client_service.cpp', 'Client::Put(const ObjectKey&'),
    ('ExternalStoreBackend：五个新增虚方法', 'mooncake-store/include/storage/external_store_backend.h', 'PutRangesAsync('),
    ('RealClient 范围写：修改；start/end/revoke 不新增外部处理', 'mooncake-store/src/real_client.cpp', 'external = client_->external_store_backend_->PutRangesAsync('),
    ('KvClientBackend key 身份：修改', 'mooncake-store/src/storage/kvclient_backend.cpp', 'KvClientBackend::EncodeKey('),
    ('KvClientBackend 配置解析：新增', 'mooncake-store/src/storage/kvclient_backend.cpp', 'KvClientBackend::ParseLayoutConfig('),
    ('KvClientBackend 外部查询：修改', 'mooncake-store/src/storage/kvclient_backend.cpp', 'KvClientBackend::BatchExistsAsync('),
    ('KvClientBackend 读偏移：修改', 'mooncake-store/src/storage/kvclient_backend.cpp', 'KvClientBackend::SubmitLoads('),
    ('KvClientBackend 描述符构建：新增', 'mooncake-store/src/storage/kvclient_backend.cpp', 'KvClientBackend::AppendStoreEntries('),
    ('KvClientBackend 逐 key 结果归并：新增', 'mooncake-store/src/storage/kvclient_backend.cpp', 'KvClientBackend::WaitForKeyResults('),
]
for desc, path, needle in checks:
    line = next(i for i, text in enumerate(sources[path].splitlines(), 1) if needle in text)
    url = f'https://github.com/yumingyue624/Mooncake/blob/{HEAD}/{path}#L{line}'
    readme += f'- {desc}：[源码 {path}:{line}]({url})。\n'
readme += '\n## 语义边界\n\n'
readme += '- Put / Upsert：先提交外部，执行原生，等待外部；按 key 任一端成功则成功。\n'
readme += '- Remove：外部先提交，原生按 force 删除，等待外部并记录失败；最终返回原生删除结果。\n'
readme += '- 范围写：在 RealClient 取得原生 put session 校验后的 slices / replicas 后新增外部提交，不是独立的 external-only session 实现。\n'
readme += '- 聚合：配置、编码及读写基址已接入；成员就绪、整对象可见性、ASU 容量与并发能力须另行验证。\n'
(HERE / 'README.md').write_text(readme, encoding='utf-8')
print('Source audit: 7 changed files; exact PR commits; working tree untouched.')
