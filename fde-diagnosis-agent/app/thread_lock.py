"""会话级并发闸：同一个 thread_id 同时只允许一轮诊断在跑。

为什么闸放在 PostgreSQL，而不是 threading.Lock / asyncio.Semaphore：

1. 进程内锁管不住第二个进程。评测脚本（workers>1）、CLI、Web 都可能对同一个
   thread_id 发起运行，而 checkpoint 是**跨进程共享**的：两路同时读同一份快照、
   各写一份新快照，最后谁覆盖谁不确定。LangGraph 官方也明说 per-thread 并行会
   产生 checkpoint 冲突。
2. 状态和互斥落在同一个库：checkpointer 存快照、advisory lock 挡并发。进程崩了
   由 PG 在会话结束时自动释放，不需要给锁加 TTL，也不需要写补偿任务。
3. pg_try_advisory_lock 不等待，抢不到立刻返回 false——正好是"快速失败"，
   而不是让第二个请求在队列里等满 120 秒。

局限（答辩必须说得出来）：
- 会话级 advisory lock 不遵守事务语义，必须显式 unlock；所以这里用一条专用连接
  从头持有到释放，不能让它在 `with conn:` 里被提前 commit/rollback。
- 锁的粒度是 thread_id，不是租户：它只保证"同一会话不并发"，不保证公平性
  （A 用户把 B 用户挤掉这件事它管不了）。
- 真交付形态是"入队 + 去重"（DBOS / Temporal），这里是单机最小落点。
"""

import os
import re
from typing import Optional

import psycopg

from app.ds.pg import DSN

# 和 server.py 的白名单同一口径：非法 id 不加锁，交给路由回 400
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))"
_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtextextended(%s, 0))"


def enabled() -> bool:
    """FDE_THREAD_LOCK=off 才关。默认开——闸默认必须是"忘不掉"，不是"忘了就放行"。"""
    return os.environ.get("FDE_THREAD_LOCK", "on").strip().lower() not in (
        "off",
        "0",
        "false",
    )


class ThreadLock:
    """一次占位结果。ok=False 表示这个会话已经有人在跑。"""

    __slots__ = ("thread_id", "ok", "reason", "_conn", "_held")

    def __init__(self, thread_id: Optional[str]) -> None:
        self.thread_id = thread_id
        self.ok = True
        self.reason = "acquired"
        self._conn = None
        self._held = False

    def release(self) -> None:
        if self._held and self._conn is not None:
            try:
                with self._conn.cursor() as cur:
                    cur.execute(_UNLOCK_SQL, (self.thread_id,))
                    cur.fetchone()
            except Exception:
                # 连接已断也不用补偿：会话一结束 PG 自己清锁
                pass
        self._held = False
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


def try_lock(thread_id: Optional[str]) -> ThreadLock:
    """尝试占住这个会话。

    一次性会话（thread_id 为空）、非法 id、或闸被显式关掉时直接放行——
    这几种情况下没有"第二个跑者"要防。
    """
    lock = ThreadLock(thread_id)
    if not thread_id or not _ID_RE.match(thread_id):
        lock.reason = "no-thread"
        return lock
    if not enabled():
        lock.reason = "disabled"
        return lock

    conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    try:
        with conn.cursor() as cur:
            cur.execute(_LOCK_SQL, (thread_id,))
            row = cur.fetchone()
        lock.ok = bool(row and row[0])
    except Exception:
        conn.close()
        raise

    if not lock.ok:
        conn.close()
        lock.reason = "busy"
        return lock

    lock._conn = conn
    lock._held = True
    return lock
