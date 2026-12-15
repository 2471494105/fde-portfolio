"""判据运行台账：每次跑判据落一行，供观测页与趋势使用。

为什么要落库而不是打印到终端
--------------------------
判据红一次是屏幕上的十几行字，下一次运行就把它覆盖了。没有台账时，
「昨天是不是红的」「这道判据多久没跑过」只能靠人回忆——而可观测性最先
要回答的恰恰是「这件事发生过吗、什么时候、结果如何」。

写入失败不许静默
----------------
`record()` 写不进去会抛异常，调用方要把这件事**说出来**（打 stderr 并继续
跑判据）：观测缺一条不能把结论变绿，但也不能假装写成功了。页面那头还有
一层兜底——最近一次运行超过 24 小时就报红，监控自己静默比数据静默更危险。
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
from pgdsn import admin  # noqa: E402

import json
import os
from datetime import datetime

CLIENT_DSN = admin(db="fde_client")
# 台账写入单独一条：判据读客户库走只读账号，写台账走治理表账号，两者不得共用同一条连接
WRITE_DSN = os.getenv("FDE_CLIENT_GOV_DSN", admin(db="fde_client"))

# 展示层专用只读连接（2026-12-12 补，A-10）。
#
# 为什么要它：`CLIENT_DSN` 是**超级用户**（postgres），而 `board.board()` →
# `GET /api/data-health` 整条读路径默认就用它——「只读接口」四个字当时靠的是
# 每条 SQL 都写 SELECT，账号那一层零约束。真出事的形状很具体：有人在读路径上
# 顺手加一句写、或者把 details 回写，机器不拦，而页面还叫「只读」。
#
# 依据（PostgreSQL 21.5 Predefined Roles）：
#   "`pg_read_all_data` allows reading all data (tables, views, sequences, large
#    objects), as if having `SELECT` rights on those objects and `USAGE` rights on
#    all schemas."——PG 自己把「只读」做成了一个角色，那就该用角色，而不是用约定。
#
# 失效条件：① 只读账号在别的机器上不存在 → 页面直接连不上（宁可报错，不要静默降级回
# 超级用户）；② 只读账号没有某张表的 SELECT → 报 `permission denied`，补授权而不是换账号；
# ③ 走的是 `pg_read_all_data` 角色而不是逐表 GRANT 时，新增表会自动可读——这不是漏洞，
# 但若将来要「某张表不许给展示层」，必须改成逐表授权。
# 口令不许进源码（2026-12-12，B-4）：这个仓是 PUBLIC，原来的默认值里硬编码了
# `ro_reader:<口令>`——等于把口令写进公开 Git 历史，改代码也撤不回来。
# 依据（The Twelve-Factor App, III. Config）：“Apps sometimes store config as constants
# in the code. This is a violation of twelve-factor, which requires **strict separation
# of config from code**.” 同节给的判据更直接：“A litmus test for whether an app has all
# config correctly factored out of the code is whether the codebase could be made open
# source at any moment, without compromising any credentials.”——本仓就是 open source，
# 所以这条不是风格问题，是判据本身。
#
# 取值顺序：环境变量 `FDE_CLIENT_RO_DSN` → 本机私密文件 `<repo>/data/raw_secrets/ro_dsn.txt`
# （整文件一行，已 gitignore）→ 不含口令的 `ro_reader@localhost` 兜底（连不上就报错，
# 不静默降级回超级用户）。
# 失效条件：① 换了机器却没有 `data/raw_secrets/ro_dsn.txt` 也没设环境变量 → 页面连不上，
# 报 `password authentication failed`，那是**正确行为**（说明配置没到位，不是代码坏了）；
# ② 已有公开历史里的旧口令必须在库侧轮换（本文件只能保证「以后不再写进去」，撤不回历史）。
_SECRET_RO = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "data", "raw_secrets", "ro_dsn.txt")


def _read_secret(path: str) -> str:
    """读一行私密配置；读不到返回空串（**不抛**：文件不存在是常见部署形态）。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


RO_DSN = (os.getenv("FDE_CLIENT_RO_DSN")
          or _read_secret(_SECRET_RO)
          or "postgresql://ro_reader@localhost:5432/fde_client")

# 台账的五态（2026-12-12 加第五态，K-14）。
#   ok      这一轮判过，没发现越界
#   warn    有越界但没到拒跑
#   fail    到了拒跑档
#   error   判据自己没跑成（崩了/连不上）
#   skipped 判据跑完了，但**这一轮一条结论都没下**——能说的只有「我没判」
# 依据：DataHub `AssertionResultType` 除 SUCCESS/FAILURE/ERROR 外还有 INIT（"assertion
# 尚未完整求值"），`AssertionResultErrorType` 有 INSUFFICIENT_DATA（"数据不足，无法评估"）；
# Soda 把「判据自己跑不成」记 error、与 warn/fail 分开。三家都不把「没判」写成成功。
# 本项目原先只有四态，于是「全空转/只有 note」的一轮落到 ok，读的人以为「都过了一遍」。
# 失效条件：若下游（中控台、告警、报表）一处都不显示 skipped，它就是只进不出的死状态——
# 那时应当撤回这一态，而不是留在枚举里显得完整。判据：`grep -r '"skipped"' app scripts`
# 的消费点数 ≥ 2（页面 + 告警），少于 2 就视为没人看。
STATUSES = ("ok", "warn", "fail", "error", "skipped")


def record(
    check_id: str,
    status: str,
    red_count: int,
    duration_ms: int,
    dataset: str | None = None,
    details: dict | None = None,
    dsn: str = WRITE_DSN,
    code_hash: str | None = None,
    yellow_count: int = 0,
) -> int:
    """写一行运行记录，返回 run_id。status 只认 STATUSES 里的五态（见常量注）。

    `red_count` / `yellow_count` 分开（K-16，2026-12-12）：原先红和黄挤在
    `red_count` 一个列里，444 行逐行比 `red_count` 与 `details->>'red'`，相等的
    0 行——列名说的是一件事，装的是两件事。要「这一轮报了多少件问题」请用
    `issue_count(row)`，不要把两个列名当成两种严重度。

    表结构以 `data/schema_gov_check_run.sql` 为准（那份文件里写了为什么这张表
    一直没有建表语句、以及 `skipped` 曾被库约束挡在门外的事）。改 STATUSES
    必须同时改那份 SQL，`tests/test_runlog.py` 有测试逐个比对。
    """
    if status not in STATUSES:
        raise ValueError(f"status 只认 {'/'.join(STATUSES)}，收到 {status!r}")
    if red_count < 0:
        raise ValueError("red_count 不能为负")
    if yellow_count < 0:
        raise ValueError("yellow_count 不能为负")
    if code_hash is None:
        try:
            from app import meta

            code_hash = meta.code_hash()
        except Exception:
            code_hash = None

    import psycopg

    payload = json.dumps(details or {}, ensure_ascii=False)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO gov_check_run (check_id, duration_ms, status, red_count, yellow_count,"
            " dataset, code_hash, details)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb) RETURNING run_id",
            (check_id, int(duration_ms), status, int(red_count), int(yellow_count),
             dataset, code_hash, payload),
        )
        run_id = cur.fetchone()[0]
    return int(run_id)


def issue_count(row: dict) -> int:
    """这一轮报出来多少**件**问题 = 红 + 黄（两者都是违约）。

    为什么不让调用方直接读 `red_count`：K-16 之后 `red_count` 只数红，只读它会
    把「只有黄」的一轮读成「零问题」——那正是 `warn` 被当成没事的老毛病。
    为什么不让它叫 `total`：`red_count` 在别的 check 里是各自口径（推送条数、
    `len(issues)`、漂移项数），只有红黄这一族需要相加；名字写成「件」才不误导。

    局限：本表里 `yellow_count` 只有 `source_values` 会写；其余 check 恒为 0，
    相加 == `red_count`，行为不变。失效条件：若某个 check 的黄不是违约而是
    「没判成」，它必须走 `details.not_judged`，不许进 `yellow_count`。
    """
    return int(row.get("red_count") or 0) + int(row.get("yellow_count") or 0)



def latest(check_id: str, dsn: str = CLIENT_DSN, dataset: str | None = None) -> dict | None:
    """最近一行。带 `dataset` 时按 **(check_id, dataset)** 取，不带时保持旧口径。

    为什么加这个参数（2026-12-13，K-13 的后半截）
    -------------------------------------------
    `check_ids_contract` 的 K-13 判的是「同一个 check_id 挂了两份 dataset」——一旦
    真要接第二条语料，读侧只按 `check_id` 取最近一行，页面上的红数就会在两次运行
    之间交替，而两边说的都不是「现在」。那张闸的 docstring 里写着接第二条语料前
    必须先改读侧，这里就是那个改法：**读取口径由调用方明说**，不猜。

    为什么是「参数」不是「全局改成两列」：现在全仓只有一份语料，全局改等于让所有
    调用点都传一个永远相同的值——那是假抽象。等真有第二条语料，要变的只是调用点
    多传一个 `dataset`，SQL 已经在下面等着。

    一手对照：Prometheus 数据模型——"Every time series is uniquely identified by its
    metric name and optional key-value pairs called labels"，且「任一 label 值变了
    就是另一条序列」。`dataset` 就是那个 label：它的值一变，身份就变了。
    """
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        if dataset is None:
            cur.execute(
                "SELECT run_id, check_id, ran_at, duration_ms, status, red_count, yellow_count,"
                " dataset, code_hash"
                " FROM gov_check_run WHERE check_id = %s ORDER BY ran_at DESC LIMIT 1",
                (check_id,),
            )
        else:
            cur.execute(
                "SELECT run_id, check_id, ran_at, duration_ms, status, red_count, yellow_count,"
                " dataset, code_hash"
                " FROM gov_check_run"
                " WHERE check_id = %s AND coalesce(dataset, '') = %s"
                " ORDER BY ran_at DESC LIMIT 1",
                (check_id, dataset),
            )
        row = cur.fetchone()
    return dict(row) if row else None


def staleness_hours(check_id: str, dsn: str = CLIENT_DSN, now: datetime | None = None) -> float | None:
    """距最近一次运行多少小时；从没跑过返回 None（调用方要当红处理，不是当 0）。"""
    row = latest(check_id, dsn)
    if not row:
        return None
    now = now or datetime.now(row["ran_at"].tzinfo)
    return (now - row["ran_at"]).total_seconds() / 3600.0
