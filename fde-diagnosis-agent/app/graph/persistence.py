"""会话持久化：把图状态存进 PostgreSQL。

为什么把 state 交给 checkpointer，而不是自己建一张 sessions 表：
1. 状态本身就是 LangGraph 的 State，自己再维护一份必然和它不同步
2. checkpointer 顺带把"进程挂了重启还能接着跑"补上了——同一个 thread_id 重新
   invoke，会从这个 thread 最后一次 checkpoint 恢复，不用重跑前面几轮

thread_id 就是会话 id。Web 端由前端生成并存 localStorage，CLI 用 --thread 指定。
"""

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
from pgdsn import admin  # noqa: E402

import os
import uuid

from langgraph.checkpoint.postgres import PostgresSaver

DSN = os.getenv("FDE_PG_DSN", admin(db="fde_rag"))

# checkpointer 走的是同一条 libpq 连接串，超时也只设一处：
# `from_conn_string` 把整串交给 psycopg，所以补在 query 里即可。
# 这个文件不在 BEHAVIOR_FILES，改它不动 code_hash。
CONNECT_TIMEOUT = os.getenv("FDE_CONNECT_TIMEOUT", "5")


def _with_timeout(dsn: str) -> str:
    """把 connect_timeout 拼进连接串；调用方自己写了就不覆盖。

    为什么不用 kwargs：`PostgresSaver.from_conn_string` 只收一个 conn_string，
    没有透传 psycopg 参数的口子。所以这里做一次字符串归一，
    并且在测试里断言「拼出来的串能被 psycopg 解析且真的生效」——
    只在字符串里加个参数不算数，得看黑洞地址几秒返回。
    """
    if "connect_timeout" in dsn:
        return dsn
    return dsn + ("&" if "?" in dsn else "?") + f"connect_timeout={CONNECT_TIMEOUT}"


_saver = None
_cm = None


def get_saver() -> PostgresSaver:
    """进程内单例。

    from_conn_string 是个 context manager，这里手动 enter 并保持到进程结束：
    Web 服务是长驻的，每轮都新建连接会很快把 PG 的连接数打满。
    """
    global _saver, _cm
    if _saver is None:
        _cm = PostgresSaver.from_conn_string(_with_timeout(DSN))
        _saver = _cm.__enter__()
        _saver.setup()          # 建表，可重复调用（内部是 IF NOT EXISTS）
    return _saver


def close():
    global _saver, _cm
    if _cm is not None:
        try:
            _cm.__exit__(None, None, None)
        except Exception:
            pass
    _saver, _cm = None, None


def new_thread_id() -> str:
    """一次性会话（评测、单次 CLI 用）。用完就没必要再读了。"""
    return f"tmp-{uuid.uuid4().hex[:12]}"
