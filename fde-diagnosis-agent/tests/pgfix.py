# -*- coding: utf-8 -*-
"""测试用的临时 schema 夹具：让「必须有库才能判」的那几节，被造出来的数据钉住。

为什么是临时 schema，不是建库
------------------------------
这些判据里的表名不带 schema 前缀（`biz_alarm`、`biz_defect_record`），由 PostgreSQL 按
`search_path` 解析。依据（PostgreSQL 18，5.10.3 The Schema Search Path）：

    "The first schema named in the search path is called the current schema. Aside from
     being the first schema searched, it is also the schema in which new tables will be
     created if the CREATE TABLE command does not specify a schema name."

所以把连接串的 `search_path` 指到一个空 schema，判据读的就是这个 schema 里的表，
而不是「这台机器上恰好有的客户库」。同一条依据的另一面也写在这里：

    "adding a schema to search_path effectively trusts all users having CREATE privilege
     on that schema."

本夹具的 schema 名随机、只给当前测试进程用、退出即 `DROP ... CASCADE`，不涉及多用户互信，
但这也说明它**不能**拿来跑多用户共享的库——那是另一种东西。

为什么库名要白名单
------------------
这是测试。DSN 一旦指到客户库，`CREATE SCHEMA` / `DROP SCHEMA` 就是在往真实库里写东西。
所以只认 `fde_test*`。指错不是「跳过」，是配置错误——必须当场炸，不能静默放行
（静默放行的形状是：测试在客户库上建了一堆 `t_*` schema，然后全绿）。

什么时候 Skip
-------------
`FDE_TEST_PG_DSN` 没设、`fde_test` 库不存在、连不上 → `unittest.SkipTest`。
本机没有这个库时可以跳过；CI 的 `postgres` job 会建它，并且那条 job 对 `skipped=`
一律判红（`ci.yml` 里的 grep），所以「有库之后仍然跳过」不会发生——两个答案分开看。

失效条件
--------
① 判据将来改成写全限定名（`public.biz_alarm`）→ 本节夹具失效，search_path 不再起作用，
   那时要在测试里注入 schema 参数，而不是改这里；
② 库里没有 `CREATE` 权限的账号被配成测试 DSN → 建 schema 就失败，报的是 `permission denied`，
   那是配置问题，不是判据坏了；
③ 有人在测试里直接 `psycopg.connect` 绕过本模块 → 白名单与清理都失效，这条只靠人读，
   目前没有闸盯着（是否加闸见 DOC-187 的待拍板）。
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg                                    # noqa: E402
from psycopg import conninfo                      # noqa: E402
from urllib.parse import quote, urlencode         # noqa: E402

from pgdsn import admin                           # noqa: E402

# 白名单前缀。依据见模块注释「为什么库名要白名单」：夹具会 CREATE/DROP schema，
# 只许落在测试库上。改这个常量等于放宽安全边界，必须先改文档再改这里。
DB_PREFIX = "fde_test"

# schema 名的形状：`t_<hint>_<8 位十六进制>`。hint 只允许小写字母数字下划线，
# 因为它会被拼进标识符；其余字符一律拒绝，不做转义猜测。
HINT_RE = re.compile(r"^[a-z][a-z0-9_]{0,9}$")


def _uri_with_schema(dsn: str, schema: str) -> str:
    """把 DSN 变成「URI + options=search_path」的形式。

    为什么不用 `make_conninfo`：它输出 `k=v` 形式，而各节把串尾打出来当「观测面」
    （`dsn.rsplit('/', 1)[-1]`）——`k=v` 里没有 `/`，打出来的会是整串，连口令一起进日志。
    URI 形式同时让「观测面」只剩库名与选项，失败信息里不会出现口令。
    """
    parts = conninfo.conninfo_to_dict(dsn)
    options = f"-csearch_path={schema}"
    if parts.get("options"):
        options = f"{parts['options']} {options}"      # 调用方自带的选项不丢
    parts["options"] = options
    user = parts.pop("user", "") or ""
    password = parts.pop("password", "") or ""
    host = parts.pop("host", "") or "localhost"
    port = parts.pop("port", "") or "5432"
    dbname = parts.pop("dbname", "") or ""
    query = urlencode({k: v for k, v in parts.items() if v not in (None, "")})
    auth = f"{quote(user, safe='')}"
    if password:
        auth += f":{quote(password, safe='')}"
    if auth:
        auth += "@"
    return f"postgresql://{auth}{host}:{port}/{dbname}" + (f"?{query}" if query else "")


class Fixture:
    """一个临时 schema 的句柄：`dsn` 给判据，`execute` / `rows` 造数据和查结果。"""

    def __init__(self, base_dsn: str, schema: str):
        self.base_dsn = base_dsn
        self.schema = schema
        self.dsn = _uri_with_schema(base_dsn, schema)
        self._conn = None

    @property
    def conn(self):
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.dsn, autocommit=True)
        return self._conn

    def execute(self, sql: str, params=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur

    def rows(self, sql: str, params=None) -> list:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def one(self, sql: str, params=None):
        rows = self.rows(sql, params)
        return rows[0] if rows else None

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            self._conn.close()
        self._conn = None


# 连接结论按「环境里那串 DSN」缓存：没有库的机器上，每条用例都去撞一次 3 s 超时，
# 14 条就是一分半的纯等待（实测 18 s / 3 条）。键用环境值本身，
# 于是换 DSN 的用例（见 test_pg_harness）不会被上一次的结论污染。
_RESOLVED: dict[str, tuple[str, str] | str] = {}


def _resolve() -> tuple[str, str]:
    """确定测试库的连接串。返回 (dsn, 来源)；没有库就 Skip。"""
    env = os.environ.get("FDE_TEST_PG_DSN", "").strip()
    key = env or "<default>"
    cached = _RESOLVED.get(key)
    if isinstance(cached, str):
        raise unittest.SkipTest(cached)
    if isinstance(cached, tuple):
        return cached

    dsn, source = (env, "FDE_TEST_PG_DSN") if env else (admin(db=DB_PREFIX), "pgdsn 默认 fde_test")
    dbname = conninfo.conninfo_to_dict(dsn).get("dbname") or ""
    if not dbname.startswith(DB_PREFIX):
        raise RuntimeError(
            f"{source} 指向的库是 {dbname!r}，不是 {DB_PREFIX}*：夹具要在库里建/删 schema，"
            f"只许指向测试库。要么改 DSN，要么别用夹具（见 tests/pgfix.py 顶部）。")
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("select 1")
    except Exception as exc:                      # 库不存在 / 没起 / 口令不对 → 跳过
        msg = f"{source} 连不上 {dbname}：{type(exc).__name__}: {exc}"
        _RESOLVED[key] = msg
        raise unittest.SkipTest(msg)
    _RESOLVED[key] = (dsn, source)
    return dsn, source


@contextlib.contextmanager
def make_schema(hint: str = "t"):
    """开一个临时 schema，退出时连同里面的表一起删掉。"""
    if not HINT_RE.match(hint):
        raise ValueError(f"hint={hint!r} 不是合法标识符片段（{HINT_RE.pattern}）")
    base_dsn, _source = _resolve()
    schema = f"t_{hint}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    fixture = Fixture(base_dsn, schema)
    try:
        yield fixture
    finally:
        fixture.close()
        with psycopg.connect(base_dsn, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def call(main, *argv) -> tuple[int, str]:
    """跑一个节的入口，返回 (退出码, 屏幕输出)。

    输出要留着给断言用：「退了 1」只说明它红了，红在**哪一行、哪条引用**才是判据的内容。
    """
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main(list(argv))
    return code, buf.getvalue()
