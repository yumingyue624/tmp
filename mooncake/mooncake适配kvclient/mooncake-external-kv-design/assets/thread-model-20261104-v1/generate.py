from pathlib import Path
import json
import subprocess
import hashlib

HERE = Path(__file__).resolve().parent
renderer = (HERE.parent / 'generate_figures.py').read_text(encoding='utf-8')
exec(compile(renderer.split("f=Figure('01-architecture'")[0], 'figure_renderer', 'exec'))
ROOT = HERE

def box(f, x, y, w, h, text, color='blue', size=23):
    units = max(sum(1 if ord(c) > 127 else .61 for c in line) for line in text.splitlines())
    size = min(size, int((w-30)/max(1, units)))
    f.box(x,y,w,h,text,color,size)

f = Figure('01-overall-architecture', 1780, 1110,
           '同步 Mooncake 接口，怎样接到异步推理引擎',
           '蓝：计算侧 CPU 调用路径；绿：后台传输线程；黄：同步等待；灰：队列、设备与存储。')
f.rect(35,140,1710,685,'gray',True)
f.text(65,155,1580,34,'推理 worker 进程内：普通直连部署；未展开 Dummy / Real 跨进程模式',22,align='left')
box(f,75,235,365,100,'计算侧 CPU 线程\n提交 KV 传输任务','blue')
box(f,550,235,275,100,'任务队列\n只存任务描述','gray')
box(f,935,235,350,100,'后台读 / 写线程\n调用同步 Mooncake API','green')
f.arrow([(440,285),(550,285)],'blue')
f.arrow([(825,285),(935,285)],'green')
box(f,75,440,365,115,'设备计算流 / HBM\nCPU 线程负责提交算子\n设备流本身不是 Python 线程','gray',22)
box(f,550,440,275,115,'写：等源数据就绪\n读：完成后通知','gray',22)
f.arrow([(257,335),(257,440)],'blue')
f.arrow([(440,495),(550,495)],'gray')
f.arrow([(825,495),(880,495),(880,335),(935,335)],'green')
box(f,935,440,350,115,'Python → C++ 绑定\n释放 GIL\n本调用仍同步等待','amber',22)
f.arrow([(1110,335),(1110,440)],'green')
box(f,1400,440,285,115,'其他 Python 线程\n仍可获得 GIL\n不等于传输已完成','blue',21)
f.arrow([(1285,497),(1400,497)],'gray',True)
box(f,935,650,350,105,'RealClient / Client\n提交并等待底层操作\n结果返回后继续后台循环','amber',22)
f.arrow([(1110,555),(1110,650)],'amber')
box(f,75,650,750,105,'计算侧的等待点仍存在\nSGLang：某层 KV 未到时等待 Future\nvLLM-Ascend：普通同步读 / 分层读等待','blue',23)
f.arrow([(935,702),(825,702)],'green',True)
box(f,70,905,440,110,'Mooncake 原生存储路径\nMaster 元数据 + TE 等\n内部任务细节本图不展开','gray',23)
box(f,650,905,460,110,'当前接入的外部存储路径\nKvClientBackend → SDK Async\nWaitExternal → SDK Wait','amber',23)
box(f,1280,905,400,110,'KVClient SDK / ASU\n传输与完成机制由 SDK 实现\n不凭接口名推定线程数量','gray',22)
f.arrow([(1020,755),(1020,855),(290,855),(290,905)],'gray')
f.arrow([(1190,755),(1190,855),(880,855),(880,905)],'amber')
f.arrow([(1110,960),(1280,960)],'amber')
f.text(60,1050,1650,34,'同步：调用线程等结果；异步：计算侧提交后返回。两者描述的是不同层次，可同时成立。',24,align='left')
f.export()

f = Figure('02-sglang-direct-linker-threads', 1900, 1480,
           'SGLang Direct linker：两个后台线程，读写各一条队列',
           '每个 linker 实例各有一个 load_thread 和 offload_thread；本图主路径不展开 MLA 去重广播分支。')
for x,w,title,color in [(40,400,'计算 / 缓存管理调用侧','blue'),(490,320,'共享队列与完成状态','gray'),(860,460,'后台线程','green'),(1370,490,'Mooncake 同步调用','amber')]:
    box(f,x,145,w,65,title,color,23)
f.text(50,235,1770,34,'PUT：排队返回 → 后台等设备事件 → 整页多 buffer 写 → 回收完成结果',24,align='left')
box(f,60,300,360,100,'offload(transfers)\n记录 ready_events\n放入队列，返回 True','blue',22)
box(f,510,300,280,100,'offload_queue\n任务不等于完成','gray',22)
box(f,885,300,410,100,'offload_thread_func\nqueue.get()\nevent.synchronize()','green',22)
box(f,1395,300,440,100,'batch_set_v2\n→ batch_put_from_multi_buffers\n同步等待本次结果','amber',21)
for a,b in [(420,510),(790,885),(1295,1395)]:
    f.arrow([(a,350),(b,350)],'green')
box(f,885,485,410,95,'拿到返回值并检查\noffload_results.put(success)','green',22)
f.arrow([(1615,400),(1615,530),(1295,530)],'amber')
box(f,510,485,280,95,'offload_results\n成功 / 失败','gray',22)
f.arrow([(885,532),(790,532)],'green')
box(f,60,485,360,95,'轮询并取出完成结果\ncommit 后释放节点锁\n此时才能结束该次保留','blue',22)
f.arrow([(510,532),(420,532)],'blue')
f.text(65,625,1740,38,'写线程卡在同步 put 时，计算侧可继续其他工作；源 HBM 页仍需保持有效。',24,align='left')
f.text(50,715,1770,34,'GET：先记 pending → batch 启动时入队 → 后台逐层范围读 → 逐层唤醒计算侧',24,align='left')
box(f,60,785,360,115,'load(rid, transfers)\n仅写 pending_loads\nstart_layer_wise_loading\n才真正放入 load_queue','blue',21)
box(f,510,785,280,115,'load_queue\nindex + pending\n+ ready_event','gray',22)
box(f,885,785,410,115,'load_thread_func\n等 ready_event\n调用 load_layer_wise','green',22)
box(f,1395,785,440,115,'batch_get_session_start(keys)\n准备后续范围读会话\n不是把所有层读回 HBM','amber',21)
for a,b in [(420,510),(790,885),(1295,1395)]:
    f.arrow([(a,840),(b,840)],'green')
box(f,1395,995,440,120,'for layer：for pool\nbatch_get_into_multi_buffer_ranges\n同一对象 key + 当前层 offset\n本层所有 pool 读完并检查返回值','amber',21)
f.arrow([(1615,900),(1615,995)],'amber')
box(f,885,995,410,120,'complete(index, layer)\n给该层 Future 设置结果\n随后处理下一层','green',22)
f.arrow([(1395,1055),(1295,1055)],'green')
box(f,510,995,280,120,'每层一个 Future\n未完成 → 等待\n已完成 → 继续','gray',22)
f.arrow([(885,1055),(790,1055)],'green')
box(f,60,995,360,120,'取第 i 层 KV buffer\nwait_until(i)\n成功路径：到齐后提交该层计算','blue',22)
f.arrow([(420,1055),(510,1055)],'blue')
box(f,60,1235,730,100,'计算第 i 层时，可与后台读取后续层重叠\n但单个读线程内，各次同步范围读按循环串行执行','blue',23)
box(f,885,1235,950,100,'所有层循环后 session_end；批次结束 finish 检查读取是否失败\n失败会解除 Future 等待；调度侧随后中止受影响请求','green',23)
f.arrow([(265,1115),(265,1235)],'blue')
f.arrow([(1090,1115),(1090,1235)],'green')
f.text(65,1400,1760,34,'设备 Event 是“此前排入该流的操作已完成”的标记；它本身不携带“所有模型层已完成”的语义。',23,align='left')
f.export()

f = Figure('03-vllm-ascend-threads',1900,1630,
           'vLLM-Ascend AscendStoreConnector：读线程取决于配置',
           '下面是代码中真实存在的分支。不是所有 get 都走后台线程；每个传输线程消费自己的任务队列。')
for x,w,title,color in [(40,420,'计算侧 / worker hook','blue'),(510,340,'队列 / 完成状态','gray'),(900,450,'后台传输线程','green'),(1400,450,'同步后端调用','amber')]:
    box(f,x,145,w,65,title,color,22)
f.text(50,235,1780,34,'普通 PUT：wait_for_save 这个名字容易误导，它在这里记录事件并提交任务',24,align='left')
box(f,60,290,380,100,'wait_for_save\n记录 NPU Event\nadd_stored_request / add_request','blue',20)
box(f,530,290,300,100,'发送 request_queue\n逐任务处理','gray',22)
box(f,920,290,410,100,'KVCacheStoreSendingThread\n等 current_event\nm_store.put(...)','green',21)
box(f,1420,290,410,100,'MooncakeBackend.put\nbatch_put_from_multi_buffers\n等待完成后才返回','amber',20)
for a,b in [(440,530),(830,920),(1330,1420)]:
    f.arrow([(a,340),(b,340)],'green')
f.text(75,420,1730,34,'写返回 → dec_stored_request；get_finished 查询任务计数，供上层结束发送生命周期。',23,align='left')
f.text(50,510,1780,34,'普通 GET，load_async = false（默认）：直接阻塞调用侧',24,align='left')
box(f,60,565,380,90,'start_load_kv\n当前 CPU 调用线程','blue',22)
box(f,1420,565,410,90,'m_store.get(...)\nbatch_get_into_multi_buffers','amber',20)
f.arrow([(440,610),(1420,610)],'amber')
f.text(530,563,790,34,'无读线程队列；等 get 返回后 hook 才返回',23,C['amber'])
f.text(50,725,1780,34,'普通 GET，load_async = true：放入读队列，上层跟踪异步完成',24,align='left')
box(f,60,780,380,100,'start_load_kv\nadd_request(request)\n提交后返回','blue',22)
box(f,530,780,300,100,'接收 request_queue\nfinished_requests','gray',22)
box(f,920,780,410,100,'KVCacheStoreRecvingThread\nm_store.get(...)\n返回后登记完成 req_id','green',21)
box(f,1420,780,410,100,'MooncakeBackend.get\nbatch_get_into_multi_buffers\n阻塞读线程','amber',20)
for a,b in [(440,530),(830,920),(1330,1420)]:
    f.arrow([(a,830),(b,830)],'green')
f.text(75,910,1730,34,'get_finished 取回完成 ID；scheduler 仅在 load_async 且非 layerwise 时申报普通异步加载。',23,align='left')
f.text(50,1005,1780,34,'use_layerwise = true：分层接收线程 + CPU Event 握手；不复用上面的普通异步完成协议',24,align='left')
box(f,60,1065,380,115,'retrieve_layer 生成器\n先提交首层\nhook 推进生成器时等前次 Event','blue',21)
box(f,530,1065,300,115,'分层 request_queue\nget_event\nthreading.Event','gray',22)
box(f,920,1065,410,115,'LayerRecvingThread\n同步 get 返回后\nget_event.set()','green',22)
box(f,1420,1065,410,115,'同样调用同步 get\n分层 key / 本层 HBM 地址\n不等同 SGLang 范围读会话','amber',21)
for a,b in [(440,530),(830,920),(1330,1420)]:
    f.arrow([(a,1122),(b,1122)],'green')
box(f,60,1280,770,105,'分层写：save_kv_layer → store_layer → 分层发送队列\nLayerSendingThread 等事件，再调用同步 put','blue',23)
box(f,920,1280,910,105,'代码事实：线程 run() 直接调用 _handle_request\n虽然创建了 32-worker executor，此传输链没有 submit 调用\n不能据此画成“32 个 put/get 线程”','green',22)
f.text(65,1440,1740,75,'分层读的 wait(timeout=3) 超时后只记录日志；末层等待和共享 Event 的正确性需要单独审查。\n分层写复用首层 hook 记录的 current_event；不能把它画成每层都新建一个就绪事件。',23,align='left')
f.export()

S = Path('D:/workspace/sglang/python/sglang/srt')
V = Path('D:/workspace/vllm-ascend/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store')
M = Path('D:/workspace/Mooncake')
paths = {
 'linker':S/'mem_cache/storage/mooncake_store/mooncake_direct_linker.py',
 'counter':S/'mem_cache/unified_cache/unified_cache_linker.py',
 'pool':S/'mem_cache/memory_pool.py',
 'store':S/'mem_cache/storage/mooncake_store/mooncake_store.py',
 'worker':V/'pool_worker.py', 'thread':V/'kv_transfer.py',
 'backend':V/'backend/mooncake_backend.py', 'scheduler':V/'pool_scheduler.py',
 'connector':V/'ascend_store_connector.py',
 'binding':M/'mooncake-integration/store/store_py.cpp',
 'client':M/'mooncake-store/src/client_service.cpp',
 'real':M/'mooncake-store/src/real_client.cpp',
 'kvclient':M/'mooncake-store/src/storage/kvclient_backend.cpp',
}
parts=[]
def prose(s): parts.append(s.strip()+'\n\n')
def link(key,line,label=None):
    p=paths[key]
    return f'[{label or p.name}]({p.as_posix()}:{line})'
def code(key,start,end,notes,title=None):
    if title: prose('### '+title)
    prose(f'源码：{link(key,start)}，第 {start}–{end} 行。下面左侧数字是原文件行号。')
    lines=paths[key].read_text(encoding='utf-8').splitlines()
    lang='cpp' if paths[key].suffix=='.cpp' else 'python'
    prose('```'+lang+'\n'+'\n'.join(f'{i:4}  {lines[i-1]}' for i in range(start,end+1))+'\n```')
    prose('\n'.join(f'- **{num} 行**：{text}' for num,text in notes))

prose('''# Mooncake 同步接口上层的线程模型与代码讲解

**同步 put/get 阻塞的是“调用它的 CPU 线程”。推理引擎可以让后台线程调用它，从而让计算侧先返回；计算真正依赖待读数据时，仍然需要等待。**

这里以你本地的 SGLang **MooncakeDirectLinker（HBM 直连）**、vLLM-Ascend **AscendStoreConnector + MooncakeBackend** 为准，不混入普通 HiCache 的 CPU 中转链。

源码快照：SGLang `5b0be031e7`，vLLM-Ascend `6961e480`，Mooncake `c4a69028`。内容按当前工作区文件生成，HEAD 只用于标识仓库版本；文末有源码文件哈希，后续改动可能导致行号移动。本文为静态代码分析，未在设备上验证传输行为。

## 1. 先看三张图

- [整体架构（可编辑 Excalidraw）](01-overall-architecture.excalidraw) · [PNG](01-overall-architecture.png)
- [SGLang 读写线程（可编辑 Excalidraw）](02-sglang-direct-linker-threads.excalidraw) · [PNG](02-sglang-direct-linker-threads.png)
- [vLLM-Ascend 各种模式（可编辑 Excalidraw）](03-vllm-ascend-threads.excalidraw) · [PNG](03-vllm-ascend-threads.png)

![整体架构](01-overall-architecture.png)

| 路径 | 谁调用同步 Mooncake API | 计算侧何时等待 |
|---|---|---|
| SGLang Direct linker 写 | `offload_thread` | 提交本身不等传输完成；完成结果到达前保留相关节点 |
| SGLang Direct linker 读 | `load_thread` | 使用第 i 层 KV 时等该层 Future；批次结束检查加载结果 |
| vLLM-Ascend 普通写 | `KVCacheStoreSendingThread` | hook 负责排队；上层通过完成计数管理发送生命周期 |
| vLLM-Ascend 普通读，默认 `load_async=false` | `start_load_kv` 的调用线程 | 直接在同步 get 等待 |
| vLLM-Ascend 普通读，`load_async=true` | `KVCacheStoreRecvingThread` | 按完成 ID 管理请求，待读取的请求不能提前使用数据 |
| vLLM-Ascend 分层读写 | `LayerRecvingThread` / `LayerSendingThread` | 读路径生成器用 Event 握手；具体实现的边界见后文 |

CPU 线程、设备 stream 和存储传输不是一回事。CPU 可以提交设备算子后返回，设备继续执行；后台线程也可以等待设备 Event，再读取同一批 HBM 地址。后台线程等待不自动阻塞别的 CPU 线程，但如果计算侧接下来依赖其结果，就会在自己的等待点停住。

## 2. SGLang：写入到底怎么跑

![SGLang 线程模型](02-sglang-direct-linker-threads.png)

把一次写理解成：**调用侧锁住待卸载节点 → 记录设备事件 → 入队 → 写线程等事件 → 同步 put → 完成队列 → 调用侧收尾解锁。**

### 2.1 真正创建两个后台线程的地方''')
code('linker',142,163,[('142','读任务先放在 pending_loads；它与 load_queue 是两个不同的容器。'),('144–149','创建读、写任务队列，任务带元数据和设备事件；传输数据本身仍在 HBM。'),('150','完成队列只保存本次写成功还是失败。'),('152–157','创建并启动读线程；target 决定它执行 load_thread_func。'),('158–163','独立创建并启动写线程。daemon=True 只影响进程退出行为，不使同步 API 变成异步 API。')])
code('linker',375,387,[('375–378','补齐本次涉及的 pool；没有实际传输则返回 False。'),('379','本轮冻结相关 GC；完整源数据生命周期还依赖调用侧节点锁。'),('380–382','非 offload_owner 的 rank 不实际写入，而是直接发布本 rank 的成功结果。不能据此认定每个 TP rank 都会 put。'),('383–384','找到 KV transfer，计算 token 数用于统计。'),('385','记录设备就绪事件；只是记录，此处没有 synchronize。'),('386','将 transfers、统计量和事件交给写线程。Queue 是无界默认队列，不等待存储传输。'),('387','True 表示已经接受这次 offload，不代表外存已经写完。')], '2.2 调用侧：offload 只提交任务')
code('counter',149,163,[('156–158','在当前设备流记录 indices_ready，用于保证此前的索引准备已完成。'),('159–162','如果另有 forward_stream，再记录它此前的 KV 写入操作。'),('163','把事件列表交给写线程稍后等待。Event 的覆盖范围由 record 所在流及插入位置决定，并不根据 num_layers 自动判断。')], '2.3 为什么写线程要等 Event')
code('linker',389,409,[('390–391','写线程循环取任务；没任务时阻塞在 queue.get，不占着 CPU 忙等。'),('393–394','None 是这里的退出信号。'),('395','解包本次任务。'),('396–397','等待每一个设备就绪事件；阻塞的是写线程。'),('398','调用存储适配层的同步 batch_set_v2；直到本次调用完成才继续下一行。这里 v2 是方法名，不表示改走 CPU 中转。'),('399','把所有 pool 的返回布尔值合并为本次成功标记。'),('400–403','只更新统计和日志。'),('404','将完成结果入队，供调用侧消费。'),('405–407','异常也必须发布失败结果。'),('408–409','维护队列的未完成任务计数；task_done 本身不是设备传输的完成检测。')], '2.4 写线程：同步 put 阻塞在这里')
prose(f'''同步调用继续经过 {link('store',1120,'batch_set_v2')} → `_batch_io_v2(is_set=True)`。`_batch_io_v2` 在 {link('store',1006)} 附近先查询存在性，为缺失对象构造地址和长度，再调用 `_put_batch_zero_copy_impl`。在 {link('store',1501)}，多 buffer 情况最终进入 `store.batch_put_from_multi_buffers(...)`。这一段全由当前写线程执行，没有再自动创建一个 Python 写线程。

源 HBM 页不能在排队后立即复用。调用侧 {link('counter',505,'_offload_node')} 先 `inc_lock_ref`，提交后登记 pending；完成结果被 {link('counter',547,'commit_completed_offloads')} 消费，才调用 `dec_lock_ref`。这才是异步卸载必须配套的生命周期管理。

## 3. SGLang：读回后如何逐层通知计算

读是：**load 先登记 → batch 启动时入队 → 读线程建立会话 → 逐层同步范围读 → 本层所有 pool 完成 → 设置本层 Future → 计算侧继续。**''')
code('linker',201,213,[('205–207','解析并补齐本请求需要的 pool。'),('208–211','空传输返回 False；相同 rid 重复排队报错。'),('212','只记录到 pending_loads，此处还没有 Mooncake get。'),('213','返回的是登记成功。')], '3.1 load 不是立即发起远端读')
code('linker',247,273,[('247–248','没有 pending 请求，就没有本批次读任务。'),('249–251','冻结本轮 GC，并把 pending 字典移交给当前 batch；新请求进入新的字典。'),('253','分配该 batch 的 counter_index，同时为每层创建一个 Future。'),('254–265','可选 MLA 去重广播分支：只有 source 去远端读，其他 rank 后续靠广播取得数据。主图未展开它。'),('266–267','记录当前流的准备完成事件。'),('268–269','启用广播时保存广播准备信息。'),('270–271','普通路径或广播 source 才真正把任务放进 load_queue。'),('272–273','更新统计并返回 batch 索引；不等待所有层读完。')], '3.2 batch 启动时才进入读队列')
code('linker',295,309,[('296–297','读线程等待队列任务，与写线程独立。'),('299–300','None 表示退出。'),('301','取得 batch 索引、请求集合和设备事件。'),('303','先等目的 slot / 索引等此前的设备准备工作。'),('304','在当前读线程里执行逐层读取。'),('305–307','异常写入该批次 Future，避免消费者永久等待。'),('308–309','为 queue.join 等待维护任务计数。')], '3.3 后台读线程入口')
code('linker',311,373,[('314–328','按 pool 汇总不同请求的 keys 和目的 locations。key 决定远端对象，locations 决定目的 HBM slot；不是把 key 改成某个“线程专属 key”。'),('329–336','每个 pool 的 keys 建立会话，并校验所有返回码为 0；把成功建立的 keys 记录下来以便清理。start 是元数据/会话准备，不等于数据已经读完。'),('338','外层逐层循环，因此单个 load_thread 内本层执行完才进入下一层。'),('339','内层是遍历本层涉及的 KV、indexer 等 pool，并非额外创建线程。'),('340–345','取得该层目的 HBM 地址 ptrs、各段长度 sizes 和对象内源偏移 offsets。该 pool 不包含这一层则跳过。'),('346–351','同步范围读；只读取当前层所需片段。这几行执行完，才有返回值可检查。'),('352–362','每个 key 的预期读取量是该 key 各段 size 之和；必须与返回量匹配，否则按失败处理。'),('363','此行位于内层 pool 循环外、外层 layer 循环内：本层的所有 pool 读完并检查通过后，通知本层完成。不是等全部层才通知。'),('364–366','异常使尚未完成的层 Future 带上错误，消费者可以解除等待。'),('367–373','最后关闭已成功建立的所有会话；关闭失败也报告到 counter。')], '3.4 核心：每一层读完就 complete')
code('counter',88,125,[('88–91','每个 batch 分配一个独立编号；Future 列表长度等于 num_layers。'),('93–94','计算侧把自己正在消费的 batch 编号设进来。实际桥接入口在 tp_worker.set_hicache_consumer。'),('96–97','读线程设置第 layer 个 Future 的结果，这就是完成通知。'),('99–102','失败时设置还没有结束的 Future 的异常，防止一直等不到。'),('104–109','定位计算侧当前 batch；无对应任务就无需等待。'),('110','Future.exception() 默认会阻塞，直到该层 Future 结束。成功返回 None，失败返回异常对象；这里没有直接 raise。'),('113–114','可选回调负责 MLA 去重情况下的广播。'),('116–125','batch 结束检查层 Future 的结果并清理；失败由调度侧处理。注意 all 有短路语义，不能说这一行在失败时仍逐个等待所有 Future。')], '3.5 Future 如何真正阻塞/唤醒计算侧')
code('pool',2834,2840,[('2834–2838','attention 要拿这一层 KV 时，先检查是否绑定了层传输计数器。'),('2839','等待的层号是 layer_id-start_layer，也就是当前 PP stage 内的局部层号。'),('2840','等待结束后才把这一层的 K buffer 交给 attention。')], '3.6 计算侧的等待点就在取 KV buffer 时')
prose(f'''消费者索引由 {link('pool',2839,'KV pool 的 wait_until')} 配合 `tp_worker.set_hicache_consumer` 设置；入口见 [tp_worker.py](D:/workspace/sglang/python/sglang/srt/managers/tp_worker.py:543)。`finish_loads` 在 {link('counter',561)} 取得加载结果，跨 rank 汇总失败后返回需要中止的请求。

成功路径可以重叠：读线程读完第 0 层 → 计算侧提交第 0 层计算 → 读线程继续读第 1 层。是否实际重叠、重叠多少，取决于计算/传输耗时与设备能力。这个结构不代表同一个 load_thread 同时发出 40 个同步 get。

## 4. vLLM-Ascend：不要默认所有 get 都异步

![vLLM-Ascend 线程模型](03-vllm-ascend-threads.png)

配置来自 `kv_connector_extra_config`：`use_layerwise` 默认 False，`load_async` 默认 False。普通模式与分层模式有不同线程类。写线程还取决于 producer/both 角色或 `consumer_is_to_put` 条件。''')
code('worker',204,253,[('204–230','use_layerwise=True：按角色创建分层发送线程；创建分层接收线程，共享 get_event。'),('231','ready_event.wait 是初始化等待，表示接收线程已设置设备，不是“本次 KV 已经读完”。'),('233–246','非分层：按角色条件创建普通发送线程。'),('247–253','非分层且 load_async=True，才创建普通接收线程；默认 False 时不会创建它。')], '4.1 选择线程类的 if 就在这里')
code('thread',34,83,[('34','当前类本身就是 threading.Thread，daemon=True。'),('35–42','保存后端和元数据，建立完成状态锁及任务队列。'),('44','创建 ThreadPoolExecutor(max_workers=32)，但本文件这条传输链没有 executor.submit；线程数量不能按 32 来画。'),('45–47','完成请求集合、KV 事件列表等共享状态。'),('49–53','add_request 只把请求放进队列，不调用 put/get。'),('55–64','调用侧在锁内取走并清空完成请求 ID。'),('66–68','后台线程在锁内登记完成 ID。'),('70–73','线程启动后设置当前设备，再触发启动用的 CPU Event。'),('74–81','循环出队，直接调用 self._handle_request；每个传输线程内按任务顺序处理，没有在这里投递到 executor。'),('77–80','这里收到 None 是记录警告后 continue，不是 SGLang 的退出协议。'),('82–83','处理失败时写日志。')], '4.2 后台线程的通用循环')
code('worker',333,354,[('334–341','找到可保存的请求，在当前 NPU stream 记录 Event；不是 synchronize，不等设备计算结束。'),('343–348','为每个可保存请求附上本批共用的事件。'),('349–351','增加该请求未完成存储任务计数，便于结束请求时判断是否可以释放相关资源。'),('352–354','把请求交给发送线程；这里没有 queue.join 或 put 等待。')], '4.3 普通写：wait_for_save 其实是排队')
code('thread',237,246,[('237–238','事件存在就等待设备就绪；这里阻塞发送线程。'),('239','同步写，直到后端 put 返回才继续。key/地址/size 之前已在此线程构造好，并已做存在性筛选。'),('241–243','可选地发布存储事件。'),('245–246','减少请求的未完成存储计数，并标记队列任务完成。')], '4.4 普通写：真正等待的三行')
code('worker',270,298,[('270–273','分层模式先启动 retrieve_layer 生成器，提交首层任务。'),('275–278','普通 load_async=True：仅入接收线程队列，调用侧先返回。'),('279–297','普通 load_async=False：在当前调用侧组装 keys、目的地址和长度。'),('298','同步调用 m_store.get；这条分支没有后台读线程替它等待。')], '4.5 普通读：同一个函数内就有同步/异步两个分支')
code('thread',276,284,[('276–278','生成每个 key 的目的地址与长度列表。'),('279–281','按 TP rank 旋转此次批量读取顺序。'),('282','后台接收线程同步 get，阻塞当前接收线程。'),('283','只有 get 调用返回之后才登记请求已完成。注意后端异常处理的限制见下文。'),('284','标记队列任务完成。')], '4.6 普通异步读：完成 ID 从哪里来')
prose(f'''调用侧通过 {link('worker',476,'get_finished')} 取回完成 ID。调度侧 {link('scheduler',111)} 返回 `self.load_async and not self.use_layerwise`，说明普通异步加载与分层加载采用不同协议。

### 4.7 分层读：生成器不是另一个线程

`retrieve_layer` 是在调用它的计算侧执行的 Python 生成器；实际 get 才交给后台线程。`next(generator)` 会继续执行到下一个 yield，并可能在途中等待 Event。''')
code('worker',398,413,[('398–400','把 [chunk][layer] 的 key 矩阵转成 [layer][chunk]，按层发任务。'),('401–404','从第二次循环起等前一次 get_event，最多 3 秒；超时只写日志。'),('405','清除 Event，准备新的完成通知。'),('406–408','组装本层 key、目的块和层号。'),('409–411','交给分层接收线程。'),('412–413','下一次恢复生成器时再继续；yield 是交回执行权，不是创建线程。')])
code('thread',411,414,[('411','同步读本层数据；它用 batch_get_into_multi_buffers，不是 SGLang 的 session 范围读接口。'),('413','维护队列计数。'),('414','给计算侧设置 CPU Event，解除其 wait。')])
prose('''这份实现存在需要单独核实的边界：`get_event` 由多个生成器共享；最后一次 yield 后没有明确的最后一层 `get_event.wait`；超时后也未停止推进。因此这里只能说“代码采用了这样的握手结构”，不能声称它已经严格保证每个请求、每一层都被正确等待。

分层写则是 `save_kv_layer` → `store_layer` → 分层发送队列 → `LayerSendingThread` 等事件并同步 put。当前 `save_kv_layer` 在 `current_layer==0` 时记录一个 `current_event`，之后各层任务复用它，**不是每层新记录一个事件**。仅凭这个事件不能证明后续层的设备写入也已被覆盖；需结合实际 stream 调用时序另行检查。

### 4.8 两个后端函数：调用的是同一套同步 Mooncake API''')
code('backend',82,99,[('82','put 的输入是 keys、各 key 的源地址列表、长度列表。'),('83–85','同步调用 batch_put_from_multi_buffers，拿到返回值后才开始逐个检查。'),('86–90','负返回码和异常都只记录日志，函数没有返回传输成功标记。'),('92–94','get 同步调用 batch_get_into_multi_buffers，目的地址和长度由引擎提供。'),('95–99','读取失败同样只记录错误，没有重新抛出异常。')])
prose('''注意：当前 Backend 的 put/get 不向上层返回失败状态，捕获异常后也不重新抛出。因此发送计数下降、完成 ID 登记和 Event.set 严格说只证明“后端调用返回”，不能单独证明数据传输成功。这与 SGLang Direct linker 显式检查字节数/布尔结果不同。

## 5. 进入 Mooncake 后：同步等待如何接到 KVClient Async

这里按你当前接入代码解释。SDK 自己使用多少线程、回调线程是什么名字，不能从这些适配函数推断；图中把 SDK 当作内部传输模块。

### 5.1 释放 GIL，为什么仍然叫同步
''')
code('binding',3235,3237,[('3235','在调用 C++ 期间释放 Python GIL，让其他 Python 线程有机会运行。'),('3236–3237','当前线程仍进入 C++ 函数并等它返回；释放 GIL 没有产生后台任务或提前返回 Future。')])
prose(f'''普通 get 和范围 get 也分别在 {link('binding',3251)}、{link('binding',3285)} 释放 GIL。调用链可以是：

```text
SGLang offload_thread / vLLM SendingThread
  → Python Mooncake binding（释放 GIL）
  → RealClient.batch_put_from_multi_buffers
  → Client.BatchPut
      → 外部 BatchPutAsync：提交 KVClient 任务
      → 原生 Mooncake 存储流程：提交、等待、收尾
      → FinishExternalPut → WaitExternal → KvClientBackend.Wait
          → completion() → SDK Wait
  ← 本次结果返回给原来的调用线程
```

这条普通 put 在当前代码中包含原生与外部两条存储路径，不能画成绕过所有原生逻辑、只调 SDK 的结构。外部任务可先发起，然后与原生处理存在时间重叠。''')
code('client',3753,3803,[('3757–3760','先验证 keys 和数据列表长度。'),('3761–3766','有外部后端就先 BatchPutAsync 提交，得到任务句柄；此时不等于写完。'),('3767–3784','准备原生存储配置与操作；特殊配置分支也会在返回前调用 FinishExternalPut。'),('3786–3792','普通原生路径：申请/准备副本，提交传输，再 WaitForTransfers。'),('3793–3799','统计及原生存储收尾。'),('3800–3803','收集原生结果，然后 FinishExternalPut 等外部任务并合并结果，最后才返回。')])
code('kvclient',608,615,[('608','准备 SDK task ID。'),('609–610','异步提交 SDK 批量存储；提交失败直接返回错误。'),('611–614','保存任务上下文和完成闭包；闭包执行 WaitForKeyResults，真正等完成由之后 Wait 触发，不是在此函数新建工作线程。'),('615','结束函数，前面的 return 返回保存好的任务句柄。')])
code('kvclient',146,154,[('146–148','取回并接管任务上下文。'),('149–152','加锁，从待处理任务集合移除句柄；离开局部作用域即释放这把锁。'),('153','在当前调用线程执行 completion 闭包，等待并返回它的结果。'),('154','闭包完成后本函数才返回。')])
code('kvclient',250,261,[('250–253','SDK Wait 在此阻塞当前调用线程；0 使用 SDK 默认超时。'),('254–259','保存整体状态；整体失败时清掉不可靠的临时子结果。'),('260–261','返回最终 SDK 任务结果。')])
prose(f'''`FinishExternalPut` 的等待入口在 {link('client',2045)}；`WaitExternal` 在 {link('client',1207)} 直接转发到后端 Wait。特别注意当前代码的成功语义：原生或外部路径有一条成功就可把该 key 视为成功。因此 put 成功返回也不能直接等同于“ASU 一定写入成功”。

SGLang 的范围 get 对应 {link('real',7094)}。它先 `LoadExternalRangesAsync(...)`，再在 {link('real',7159)} 调用 `WaitExternal`，之后才返回读取结果。所以 **SGLang load_thread 等同步范围 get** 与 **Mooncake 内部用 SDK 异步读** 并不冲突。

`sdk_->Wait` 周围注释要求超时返回前排空任务，这是这里对 SDK 的契约要求；仅阅读适配层无法验证 SDK 超时后是否真的不再访问源/目的 HBM。

## 6. 对你接入 KVClient 的直接含义

1. 上游已经有的后台线程可以调用现有同步 Mooncake API；无需仅因 SDK 有 Async 就先改一遍引擎接口。
2. Mooncake 内部的 Async + Wait 能把原生/外部操作分开发起，但等待结果之前必须保留数据地址及相关任务元数据。
3. 写要在源设备计算完成后才开始读 HBM；读要在数据真正落到目的 HBM 后才通知计算侧。队列 task_done、SDK 提交成功、完成 ID 都不能自动替代这两个条件。
4. 一个 load_thread 与一个 offload_thread 可以分别处于读/写等待，但单条线程里的同步调用按任务顺序执行。进一步增加并发度需要同时考虑源页保留、设备上下文、SDK 线程安全和完成通知匹配。
5. 如果你要求“成功就代表 ASU 已经持久化”，还需要检查并明确当前双路径结果合并策略；仅把 SDK 接进去、等它返回，并不足以赋予这个语义。

## 7. 源码索引与可复核信息
''')
for key,p in paths.items(): prose(f'- {link(key,1)}')
(HERE/'线程模型与逐行代码讲解.md').write_text(''.join(parts),encoding='utf-8')
audit={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths.values()}
(HERE/'source-sha256.json').write_text(json.dumps(audit,ensure_ascii=True,indent=2),encoding='utf-8')
for p in HERE.glob('*.excalidraw'):
    raw=p.read_text(encoding='utf-8'); scene=json.loads(raw)
    assert scene['type']=='excalidraw' and scene['version']==2 and '???' not in raw
    assert any(any(ord(c)>127 for c in e.get('text','')) for e in scene['elements'])
print('Markdown and source audit written; Excalidraw JSON and Chinese checks passed.')
