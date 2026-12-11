"""env 探测：这一轮到底能不能跑。**唯一**能判 `env` 的地方。

只回答一个问题：环境在不在。不在就拒跑（`ExitCode.REFUSED` = 3），
不把「库连不上 / 服务没起」记成「模型退化」——那是两条完全不同的信号：

- `env` 没起：这一轮什么都没测到，台账留一行 `error + verdict=env`，**不推事件**；
- `model` 退化：环境好的，模型给了空回答或反问，那才是被测对象的问题。

为什么只探库、不探 HTTP：autodiag 是在同一进程里调 `app.graph.run`，
不经过任何 HTTP 服务。硬加一条 `/ping` 探测，会在「服务正常但 autodiag 该跑」
的时候把整轮拒掉——那是把没依赖的东西写成依赖。

探 HTTP 的口子留着（`ping_url` 非空才探），将来真改成调远程服务时再开。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class EnvReport:
    """一次探测的结果。`failed` 里是给人看的中文原因，不带堆栈。"""

    ok: bool
    failed: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


def _probe_db(dsn: str, connect=None) -> str:
    """连一下库并 `SELECT 1`。返回空字符串表示通过，否则返回原因。"""
    if connect is None:
        import psycopg

        connect = psycopg.connect
    conn = None
    try:
        conn = connect(dsn)
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return ""
    except Exception as exc:  # noqa: BLE001 — 探测失败只归因，不抛出
        return f"数据库连不上：{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _probe_http(url: str, get=None) -> str:
    """GET 一下探测地址。返回空字符串表示通过。"""
    if get is None:
        import urllib.request

        def get(u):
            with urllib.request.urlopen(u, timeout=3) as r:  # noqa: S310 — 只探本机固定地址
                return r.status

    try:
        code = get(url)
        return "" if int(code) < 500 else f"服务返回 {code}：{url}"
    except Exception as exc:  # noqa: BLE001
        return f"服务不通：{type(exc).__name__}: {exc}"


def probe(dsn: str, ping_url: str = "", connect=None, get=None) -> EnvReport:
    """探一轮所需的环境。任一失败即 `ok=False`。

    `connect` / `get` 可注入，单测不需要真库和真服务。
    """
    failed: list[str] = []
    detail: dict = {}

    why = _probe_db(dsn, connect=connect)
    detail["db"] = "ok" if not why else why
    if why:
        failed.append(why)

    if ping_url:
        why = _probe_http(ping_url, get=get)
        detail["http"] = "ok" if not why else why
        if why:
            failed.append(why)

    return EnvReport(ok=not failed, failed=failed, detail=detail)
