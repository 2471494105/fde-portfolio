"""PostgreSQL 数据源：当前唯一实现。

内容就是从原 app/tools/db.py 搬过来的两行（DSN + psycopg.connect）。
行为刻意保持逐字节等价：同样的 DSN 来源、同样的 row_factory=dict_row。
"""

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
from pgdsn import admin  # noqa: E402

import os
from typing import Optional

import psycopg
from psycopg.rows import dict_row

DSN = os.environ.get("FDE_PG_DSN", admin(db="fde_rag"))

# 连接超时（秒）。不设的话 libpq 会按系统默认一直等——本机拒绝会立刻失败，
# 所以这个洞一直没暴露；但跨网段或防火墙半开（SYN 有去无回）时会挂到默认
# 放弃，期间线程池的位置被白白占住。2026-11-29 实测：黑洞地址不设时挂 130 s+，
# 设 5 s 后 5.0 s 返回 OperationalError。
# 为什么不做成无穷大等：这是「建连」超时，和查询超时、请求预算是三件事
# （见 DOC-91 的十层表），改这里不影响任何跑得通的路径。
CONNECT_TIMEOUT = int(os.environ.get("FDE_CONNECT_TIMEOUT", "5"))


class PgSource:
    name = "pg"

    def __init__(self, dsn: Optional[str] = None) -> None:
        self.dsn = dsn or DSN

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row,
                               connect_timeout=CONNECT_TIMEOUT)

    def health(self) -> dict:
        try:
            with self.connect() as conn, conn.cursor() as cur:
                cur.execute("select 1")
                cur.fetchone()
            return {"ok": True, "name": self.name}
        except Exception as exc:  # 健康探测不该把调用方炸掉
            return {"ok": False, "name": self.name, "reason": str(exc)}

    def capabilities(self) -> list:
        # read_only：本项目的读工具只做 select；写工单走 QMS HTTP，不走这里。
        return ["sql", "read_only"]
