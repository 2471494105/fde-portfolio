"""数据面判据的**读侧**：把 `gov_check_run` 的最近一行翻成页面能直接显示的形态。

为什么单独一层
--------------
K-19（2026-12-12）：中控台从来只显示「诊断跑了几轮」，`gov_check_run` 一行都没上过页面。
结果是这一整条数据面判据链的对内价值为零——K-14 加了第五态 `skipped`、K-16 把红黄分列、
K-18 加了 `reason` 正交、K-13 让语料成为身份的一维，**页面一个都不显示**。
`runlog.STATUSES` 的注释里早就写下这句失效条件：

    若下游（中控台、告警、报表）一处都不显示 skipped，它就是只进不出的死状态。

页面就是那个「一处」。这一层只做三件事：读、翻、标；不改任何写侧。

三条显示规矩（都有一手依据，见 `docs/20261212_163`）
---------------------------------------------------
1. **`ok` 不等于「都看过了」。** 一轮 `ok` 里可能夹着 `not_judged`（这一项没判）
   与 `notes`（这条判据的观察比结论多）。页面必须把这三样分开说，
   否则「全绿」等于把「没判」整段藏起来。
2. **「没有记录」不是 0。** 台账里查不到这个 `check_id`，说明它**没跑过**，
   不是「跑了且没问题」。Prometheus 为此专门有 `absent()`
   （「returns an empty vector if the vector passed to it has any elements …
   and a 1-element vector with the value 1 if the vector passed to it has no
   elements. This is useful for alerting on when no time series exist」）。
3. **静默是一个独立维度。** 昨天 `ok`、今天没跑，页面不许合起来显示成绿。
   `runlog` 的模块注释已经规定「最近一次运行超过 24 小时就报红」，
   这里沿用同一个数，不另立口径。
4. **`red_count` 在不同判据里不是一个单位，跨判据不许求和。**
   真样本（2026-12-12 真库）：`alert_sweep` 的 `details.red_metric = "pushed_events"`，
   它写的是「这一轮推了几条」——2 条推送、状态 `ok`；而 `source_values` 的
   `red_count` 是「越界的件数」。第一版把 14 条判据的 `red_count` 加成 442，
   那个数什么都不是：10 条推送 + 362 个工单契约违约 + 30 个跨库错位堆在一起。
   所以这里只给**违约族**算 `violations`（认 `details.violation_count` 这个显式标记，
   K-16 起由 `collect_issues` 写入），其余判据如实回传它自己的 `red` 与 `red_metric`。

失效条件
--------
- 这份读侧只在「每个 `check_id` 只有一份语料」时成立（K-13 的闸在守）。
  真接第二份语料的那天，`latest_per_check` 必须改成按 `(check_id, dataset)` 取，
  否则页面显示的仍是「谁最后跑谁的说法」。
- `STALE_HOURS` 是「巡检 30 分钟一轮 + `data_health` 日跑」这套班次下的数。
  班次改了（例如日跑判据变周跑），这个阈值必须跟着改，否则一条周跑的判据
  会有 6 天显示「静默」——那是假红，人会学会无视它。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import runlog

# 与 `runlog` 模块注释里的「超过 24 小时就报红」同一个数：两处口径必须一致，
# 否则页面说绿、告警说静默。依据是巡检 30 分钟一轮（48 轮 ≈ 24 h）与
# `data_health` 每日 09:00（外部计划任务，带 StartWhenAvailable 会补跑）。
# 失效条件见模块注释最后一条。
STALE_HOURS = 24.0

# 显示排序：坏得越狠越靠上。「没有记录」排在 ok 之上——它是「不知道」，
# 不是「好」。`skipped` 同样不是好：它只表示这一轮没下结论。
_RANK = {"fail": 0, "error": 0, "warn": 1, "skipped": 2, None: 3, "ok": 4}

_LABEL = {None: "未跑过", "ok": "通过", "warn": "有黄", "fail": "拒跑",
          "error": "没跑成", "skipped": "没判"}


def _details(row: dict) -> dict:
    d = row.get("details")
    if d is None:
        return {}
    if isinstance(d, str):
        try:
            return json.loads(d)
        except ValueError:
            # 解析不了就是「读不出细节」：返回空 dict，但**不许**当成「没有细节」，
            # 调用方看 `details_ok` 区分。
            return {}
    return d if isinstance(d, dict) else {}


def _count(v) -> int:
    return len(v) if isinstance(v, (list, tuple)) else 0


def _age_hours(stamp, now: datetime) -> float | None:
    if stamp is None:
        return None
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(stamp, datetime):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (now - stamp).total_seconds() / 3600.0


def check_view(row: dict, now: datetime | None = None,
               stale_hours: float = STALE_HOURS) -> dict:
    """一行台账 → 页面要的字段。`status` 原样透传，不改写、不合并。"""
    status = row.get("status")
    status = str(status) if status is not None else None
    if status is not None and status not in runlog.STATUSES:
        raise ValueError(f"未知档位 {status!r}（runlog.STATUSES = {runlog.STATUSES}）")

    d = _details(row)
    now = now or datetime.now(timezone.utc)
    age = _age_hours(row.get("ran_at"), now)
    stale = age is not None and age > stale_hours

    red = int(row.get("red_count") or 0)
    yellow = int(row.get("yellow_count") or 0)
    # 违约族才谈得上「件」。`violation_count` 是写侧自报的显式标记（K-16 起
    # `collect_issues.from_values` 会写），没有它就说明这个 check 的 red 是别的单位。
    violations = d.get("violation_count")
    violations = int(violations) if isinstance(violations, (int, float)) else None
    return {
        "check_id": row.get("check_id") or "?",
        "run_id": row.get("run_id"),
        "status": status,
        "status_label": _LABEL.get(status, status),
        "red": red,
        # 红 + 黄都是违约（K-16）——但**只有违约族**能相加。其余判据为 None，
        # 页面据此显示它自己的口径（`red_metric`），不显示一个假的「件数」。
        "issues": (violations if violations is not None
                   else (runlog.issue_count(row) if yellow else None)),
        "violations": violations,
        "red_metric": str(d.get("red_metric") or ""),
        "yellow": yellow,
        "not_judged": _count(d.get("not_judged")),
        "notes": _count(d.get("notes")),
        "judged": int(d.get("judged") or 0),
        "considered": int(d.get("considered") or 0),
        "dataset": row.get("dataset") or "",
        "ran_at": row.get("ran_at").isoformat() if isinstance(row.get("ran_at"), datetime) else row.get("ran_at"),
        "age_hours": None if age is None else round(age, 1),
        "stale": bool(stale),
        "details_ok": bool(d),
    }


def summarize(rows: list[dict], expected=None,
              now: datetime | None = None, stale_hours: float = STALE_HOURS) -> dict:
    """台账行 → `{generated_at, checks[], totals}`。

    `expected`：应当有记录的 `check_id` 集合（页面默认传 `coverage` 的那张班次表）。
    名单里有、台账里没有的，补一行 `status=None` 的「未跑过」——**它不是 0**。
    """
    now = now or datetime.now(timezone.utc)
    have = {}
    for row in rows:
        cid = row.get("check_id")
        if not cid:
            continue
        # 同一 check_id 多行时取最近一行（按 ran_at）。K-13 的闸保证只有一份语料；
        # 真接第二份那天这里必须改成 (check_id, dataset)，见模块注释。
        old = have.get(cid)
        if old is None or _newer(row, old):
            have[cid] = row

    checks = [check_view(r, now=now, stale_hours=stale_hours) for r in have.values()]
    for cid in sorted(set(expected or ()) - set(have)):
        checks.append({
            "check_id": cid, "run_id": None, "status": None, "status_label": _LABEL[None],
            "red": 0, "issues": None, "violations": None, "red_metric": "",
            "yellow": 0, "not_judged": 0, "notes": 0,
            "judged": 0, "considered": 0, "dataset": "",
            "ran_at": None, "age_hours": None, "stale": False, "details_ok": False,
        })

    checks.sort(key=lambda c: (_RANK.get(c["status"], 9),
                               0 if c["stale"] else 1,
                               -int(c["issues"] or 0), c["check_id"]))
    totals = {
        "checks": len(checks),
        "by_status": {s: sum(1 for c in checks if c["status"] == s)
                      for s in list(runlog.STATUSES) + [None]},
        "stale": sum(1 for c in checks if c["stale"]),
        # 「这一轮没判的项」与「说明」分开数：前者是能力缺口，后者是观察富余。
        # 这两样只来自值域判据族（`collect_issues`），合计有明确单位。
        "not_judged": sum(int(c["not_judged"] or 0) for c in checks),
        "notes": sum(int(c["notes"] or 0) for c in checks),
        # 违约件数只加**违约族**，并给出参与相加的判据数——单独一个数会让人
        # 以为跨判据可比。K-16 的注释早就写了「其余 check 恒为 0」，
        # 但 `alert_sweep` 的 red 是推送条数，不是 0 也不是件（见模块注释第 4 条）。
        "violations": sum(int(c["violations"] or 0) for c in checks
                          if c.get("violations") is not None),
        "violations_checks": sum(1 for c in checks if c.get("violations") is not None),
        "missing": sum(1 for c in checks if c["status"] is None),
        "stale_hours": stale_hours,
    }
    return {"generated_at": now.isoformat(), "checks": checks, "totals": totals}


def _newer(a: dict, b: dict) -> bool:
    def key(r):
        t = r.get("ran_at")
        if isinstance(t, str):
            try:
                t = datetime.fromisoformat(t.replace("Z", "+00:00"))
            except ValueError:
                t = None
        if t is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    ra, rb = key(a), key(b)
    if ra == rb:
        return int(a.get("run_id") or 0) > int(b.get("run_id") or 0)
    return ra > rb


def fetch_rows(dsn: str = runlog.CLIENT_DSN, limit: int = 5000) -> list[dict]:
    """每个 `check_id` 取最近一行。

    为什么用 `DISTINCT ON` 而不是「取最近 N 行再在 Python 里归约」：后者在判据
    数量增长后会把老判据挤出窗口——页面于是显示「未跑过」，而它其实在跑。
    `limit` 只兜住「check_id 数量爆炸」这种事故，正常远用不到。
    """
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (check_id) run_id, check_id, ran_at, duration_ms, status,"
            " red_count, yellow_count, dataset, code_hash, details"
            " FROM gov_check_run ORDER BY check_id, ran_at DESC, run_id DESC LIMIT %s",
            (int(limit),),
        )
        return [dict(r) for r in cur.fetchall()]


def expected_checks() -> set[str]:
    """页面默认关心哪些判据：班次表 + 按需 + 无班次 + 外部班次，四张名单并集。

    为什么要并上「无班次」那两张：它们**也在跑**（手工或外部任务），只是不排班。
    页面若只显示有班次的，`time_alignment` 的红就永远看不见——那是另一种盲。
    """
    from . import coverage

    return set(coverage.SCHEDULED_CHECK_IDS) | set(coverage.ON_DEMAND_CHECK_IDS) \
        | set(coverage.UNMANNED_CHECK_IDS) | set(coverage.EXTERNAL_SCHEDULED_CHECK_IDS)


def board(dsn: str = runlog.CLIENT_DSN, now: datetime | None = None,
          stale_hours: float = STALE_HOURS) -> dict:
    """页面用的完整数据：`summarize(fetch_rows(), expected)`。"""
    return summarize(fetch_rows(dsn), expected=expected_checks(), now=now,
                     stale_hours=stale_hours)
