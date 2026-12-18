# vLLM-Ascend Mooncake Layerwise：Range 返回值如何驱动 Revoke / End

更新时间：2026-11-16

分析对象：`AscendStoreConnector + backend=mooncake + use_layerwise=true` 的 block-key range session 路径。

---

## 0. 代码基线

- 官方仓：`vllm-project/vllm-ascend`
- 本地 HEAD：

```text
faa43c37d  2026-11-16 09:31:38 +0800
[Feature][KV Pool] Support DCP for Mooncake layerwise KV pooling (#21254)
```

- 远程 SSH fetch 失败（Host key verification），改用 HTTPS fetch 成功。
- 本地分支显示 `ahead 45` 是因为 `origin/main` 引用仍旧；工作区实际已在最新 `FETCH_HEAD`。
- 未跟踪文件 `docs/vllm-dp-process-model.md` 保留。

最新提交正好是 layerwise 支持 DCP，以下分析基于该 HEAD。

---

## 1. 涉及的代码路径

| 内容 | 文件:行号 |
|---|---|
| range 写 / commit / revoke 的 backend 封装 | `backend/mooncake_backend.py:665-685` |
| 返回结果数量/类型校验 | `backend/base.py:42-57` |
| range 批切分 | `kv_transfer.py:244-306` |
| range 结果处理、commit、revoke | `layerwise/kv_transfer.py:898-951` |
| revoke 实现 | `layerwise/kv_transfer.py:883-896` |
| fatal 异常清理 | `layerwise/kv_transfer.py:953-986` |
| 异步 revoke 任务 | `layerwise/kv_transfer.py:96-97、874-877、991-995` |
| `batch_put_start` 失败处理 | `layerwise/pool_worker.py:970-981` |
| hybrid `batch_put_start` 失败处理 | `backend/mooncake_layerwise.py:344-364` |
| session tracker commit/revoke | `backend/session_tracker.py:40-58` |
| DCP 校验 | `backend/mooncake_backend.py:329-357` |

---

## 2. 整体调用链

```text
KVCacheStoreLayerSendingThread._handle_range_layer_tasks
  → _handle_range_request
    → _range_transfer_batches                  # 按 key 数/字节切批
    → batch_copy_put
        → batch_put_from_multi_buffer_ranges   # range 写
    → 失败 result < 0
        → _revoke_range_keys
            → batch_revoke
                → batch_put_session_revoke
    → 最后一层
        → batch_commit
            → batch_put_session_end
        → 失败 result != 0
            → _revoke_range_keys
        → 成功 result == 0
            → session_tracker.commit_put_keys
```

---

## 3. 返回码语义

| 阶段 | backend 方法 | Mooncake API | 成功 | 失败判定 | 失败动作 |
|---|---|---|---|---|---|
| 开 session | `batch_put_start` | `batch_put_session_start` | `0` | 非 0 | **不 revoke**（session 未开） |
| range 写 | `batch_copy_put` | `batch_put_from_multi_buffer_ranges` | `>= 0` | `result < 0` | 立即 revoke 该 key |
| 提交 | `batch_commit` | `batch_put_session_end` | `0` | `result != 0` | revoke 该 key |
| 撤销 | `batch_revoke` | `batch_put_session_revoke` | `0` | 非 0 只记录日志 | 本地状态仍清理 |

**不对称点：**

- range 失败用 **`< 0`** 判断：`layerwise/kv_transfer.py:927`
- commit 失败用 **`!= 0`** 判断：`layerwise/kv_transfer.py:944`

即：range 返回正数不算失败；commit 返回正数算失败。

---

## 4. Range 阶段：失败的 key 立即 revoke

### 4.1 维护 active key 集合

```python
if self._active_put_keys is None or layer_id == 0:
    self._active_put_keys = set(req_meta.keys)

active_indices = [index for index, key in enumerate(req_meta.keys)
                  if key in self._active_put_keys]
active_keys = [req_meta.keys[index] for index in active_indices]
```

见 `layerwise/kv_transfer.py:900-904`。

- `_active_put_keys` 是该 group 当前“还活着”的 key 集合。
- 前面层失败并 revoke 的 key 会被过滤，后续层不再写。

### 4.2 按批写 range

```python
for keys, buffers, sizes, offsets in self._range_transfer_batches(...):
    results.extend(
        require_aligned_batch_results(
            "batch_copy_put",
            keys,
            self.m_store.batch_copy_put(keys, buffers, sizes, offsets),
        )
    )
```

见 `layerwise/kv_transfer.py:910-925`。

- `require_aligned_batch_results` 强制每个 key 一个 int 结果；数量不匹配或非整数抛 `BatchResultShapeError`（`backend/base.py:42-57`）。
- `_range_transfer_batches` 按 `layerwise_max_transfer_blocks`、`layerwise_max_transfer_bytes` 切批；每批结果按 key 顺序拼回。
- 返回的是**每个 key 一个结果**，不是每段 range 一个结果。

### 4.3 失败立即 revoke

```python
failed_keys = [key for key, result in zip(active_keys, results, strict=True)
               if result < 0]
if failed_keys:
    self._revoke_range_keys(failed_keys)
    self._active_put_keys.difference_update(failed_keys)
```

见 `layerwise/kv_transfer.py:927-930`。

- 任意一层 range 写失败（`result < 0`）→ 立即 `batch_put_session_revoke`。
- 从 `_active_put_keys` 移除，后续层不再写它，最终也不会 commit。

---

## 5. 最后一层：只 commit 活着的 key

```python
if not (layer_id == self.final_layer_id if final_group_layer is None
        else final_group_layer):
    return

active_keys = [key for key in req_meta.keys if key in self._active_put_keys]
```

见 `layerwise/kv_transfer.py:932-934`。

- 单 group：`layer_id == final_layer_id` 时 commit。
- 多 group：`task.final_group_layer` 为 True 时提交该 group。
- `active_keys` 已排除之前 range 失败的 key。

### 5.1 commit 抛异常

```python
try:
    commit_results = require_aligned_batch_results(
        "batch_commit", active_keys, self.m_store.batch_commit(active_keys)
    )
except Exception:
    self._revoke_range_keys(active_keys)
    raise
```

见 `layerwise/kv_transfer.py:936-943`。

- `batch_put_session_end` 抛异常 → **所有 active key 都 revoke**，再向上抛。
- 上层 `_handle_range_layer_tasks` 会设置 `_fatal_error` 并 revoke 所有 started key。

### 5.2 commit 返回结果

```python
failed_keys = [key for key, result in zip(active_keys, commit_results, strict=True)
               if result != 0]
if failed_keys:
    self._revoke_range_keys(failed_keys)

committed_keys = [key for key, result in zip(active_keys, commit_results, strict=True)
                  if result == 0]
if self._session_tracker is not None:
    self._session_tracker.commit_put_keys(committed_keys)

self._remove_started_keys(active_keys)
```

见 `layerwise/kv_transfer.py:944-950`。

- `result != 0` → revoke。
- `result == 0` → `session_tracker.commit_put_keys`，让同一请求后续 chunk 能 load 这些 key。
- 最后 `_remove_started_keys(active_keys)` 清理 `_put_started_keys`。
- `_active_put_keys = None`，准备下一个 group/step。

---

## 6. Revoke 实现

```python
def _revoke_range_keys(self, keys: list[str]) -> None:
    keys = list(dict.fromkeys(keys))
    if not keys:
        return
    try:
        results = require_aligned_batch_results(
            "batch_revoke", keys, self.m_store.batch_revoke(keys)
        )
        if any(result != 0 for result in results):
            logger.error("Layerwise backend revoke failed keys=%s results=%s", keys, results)
    except Exception as exc:
        logger.error("Layerwise backend revoke raised keys=%s error=%s", keys, exc)
    finally:
        self._remove_started_keys(keys)
        if self._session_tracker is not None:
            self._session_tracker.revoke_put_keys(keys)
```

见 `layerwise/kv_transfer.py:883-896`。

要点：

- `batch_put_session_revoke` 的结果**只记录日志**，不改变控制流。
- 无论 revoke 成功还是失败，都会：
  - 从 `_put_started_keys` 移除；
  - 从 `_session_tracker` 删除 pending owners。
- 即：**本地状态一定清理；远端对象是否真的被撤销不保证，只记录错误。**

### 异步 revoke

```python
def add_revoke_request(self, keys: list[str]) -> None:
    deduplicated_keys = tuple(dict.fromkeys(keys))
    if deduplicated_keys:
        self.add_request(_LayerRevokeTask(deduplicated_keys))
```

见 `layerwise/kv_transfer.py:874-877`。

用于：

- `batch_put_start` 异常时排队 revoke；
- hybrid 路径的 revoke；
- 失败 step 的兜底清理。

`_LayerRevokeTask` 在 `_handle_request` 里调用 `_revoke_range_keys`（`:991-995`）。

---

## 7. Fatal 异常：revoke 所有 started key

```python
except Exception as exc:
    self._fatal_error = exc
    # All started objects belong to the failed forward step, including
    # groups whose first physical layer has not been visited yet.
    with self._put_started_keys_lock:
        keys_to_revoke = list(self._put_started_keys)
    self._revoke_range_keys(keys_to_revoke)
    self._group_put_keys.clear()
    raise
```

见 `layerwise/kv_transfer.py:974-982`。

含义：

- 只要这一层任务里任何异常，**当前 step 所有已经 start 的 key 都 revoke**。
- 包括还没访问到的 group 的 key。
- 避免留下“部分写、未 commit”的对象。

---

## 8. `batch_put_start` 失败

### 8.1 非 hybrid

```python
try:
    results = self._start_layerwise_put_keys(new_keys, self._layerwise_object_size_bytes())
except Exception as exc:
    logger.error(...)
    with self._put_started_keys_lock:
        self._put_started_keys.update(new_keys)
    self._queue_layerwise_revoke_keys(new_keys)
else:
    newly_started = {key for key, result in zip(new_keys, results, strict=True)
                     if result == 0}
    ...
```

见 `layerwise/pool_worker.py:970-981`。

- 异常：不确定远端是否开了 session → 所有 new key 加入 started 并排队 revoke。
- 正常返回：只有 `result == 0` 的 key 才算 started；非 0 不加入。

### 8.2 hybrid

```python
codes = worker._start_layerwise_put_keys(new, sum(worker.group_block_len[group]))
started_now = {name for name, code in zip(new, codes, strict=True) if code == 0}
rejected = [name for name, code in zip(new, codes, strict=True) if code != 0]
if rejected:
    # Non-zero means the session was never opened, so this rank
    # owns nothing to revoke — and revoking a key another rank
    # committed would discard its object. Report instead of acting.
    logger.warning(...)
```

见 `backend/mooncake_layerwise.py:344-364`。

- `batch_put_start` 非 0 = session 未开 → **不 revoke**，只警告。
- 避免 revoke 别的 rank 已 commit 的 key。

---

## 9. 多 group / DCP

- `_group_put_keys` 按 group 保存 active key 集合。
- `_handle_range_layer_tasks` 每个 task 切换 `_active_put_keys = self._group_put_keys.get(task.group_id)`（`:965`）。
- `final_group_layer` 为 True 时，该 group 单独 commit（`:967`）。
- 最新 HEAD 支持 DCP：
  - `mooncake_backend.py:329-357` 允许 DCP，但：
    - PCP 和 DCP 不能同时 > 1；
    - 不能和 `enable_kvpp` 组合；
    - 要求 `put_step >= dcp_size`；
    - 不支持 `prefix_match_unit`。
  - `LayerwiseKeyBuilder(..., dcp_size)`（`:390、395`）。
  - **DCP 只影响 key/布局，不改变 range 结果 → revoke/end 的逻辑。**

---

## 10. Session tracker 的作用

- `commit_put_keys(keys)`：把 pending owners 提升为该请求的 load entries，后续 chunk 可以 load 这些 key（`backend/session_tracker.py:46-53`）。
- `revoke_put_keys(keys)`：删除 pending owners，失败 key 不会被后续 load 使用（`:55-58`）。

所以 commit/revoke 不只影响远端对象，也影响本进程后续 chunk 能加载哪些 key。

---

## 11. 审计日志

- `_emit_range_debug_event("save", layer_id, sizes, offsets, results)`：`layerwise/kv_transfer.py:926`
- `_emit_commit_debug_event(layer_id, key_count, commit_results)`：`:940`
- 需要 `VLLM_ASCEND_KVPOOL_RANGE_DEBUG` / `kv_pool_range_debug` 打开。

---

## 12. 注意点

1. **range 用 `< 0`，commit 用 `!= 0`**：正数在 range 阶段不算失败，在 commit 阶段算失败。
2. **revoke 失败不会重试**：只记录日志，本地状态仍删除；远端可能残留未 commit 对象。
3. **commit 抛异常会 revoke 所有 active key**，然后向上抛。
4. **range 失败的 key 会被提前移出 active**，后续层不会再写，最终也不会 commit。
5. **`batch_put_start` 非 0 不 revoke**（session 未开）；异常才排队 revoke。
6. **fatal 异常会 revoke 所有 `_put_started_keys`**，包括尚未访问的 group。
7. **多 group 每个 group 独立 commit**，失败只影响该 group 的 key。
8. **DCP 最新支持**，但只影响 key/布局，不改变 revoke/end 逻辑。

---

## 13. 一句话总结

**Range 返回值按 key 判定：`< 0` 立即 revoke 并从 active 集合移除；最后一层对仍存活的 key 调 `batch_put_session_end`，`!= 0` 的再 revoke，`== 0` 的交给 session tracker。Revoke 是尽力而为，结果只记日志，但本地 started/tracker 状态一定会清理。**
