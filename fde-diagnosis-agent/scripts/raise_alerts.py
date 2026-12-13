#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""中控台：把判据的运行台账变成事件，并把「需要人动手的那几条」推出去。

用法
----
    python -X utf8 scripts/raise_alerts.py                # 扫最近两次运行，开/关事件
    python -X utf8 scripts/raise_alerts.py --dry-run      # 只打印将要发生什么，不写库
    python -X utf8 scripts/raise_alerts.py --list         # 看还开着的事件
    python -X utf8 scripts/raise_alerts.py --ack=3 --by=张工
    python -X utf8 scripts/raise_alerts.py --close=3 --reason="复跑已归零，2026-12-01 验收"
    python -X utf8 scripts/raise_alerts.py --webhook=https://... --channel=feishu

为什么「推送」必须从这个脚本走，而不是让判据自己发消息
--------------------------------------------------
判据的职责是判定，发消息是运营动作。混在一起会有两个后果：判据跑一次就推一次
（刷屏），以及判据脚本要持有外部凭证（凭据进了代码库）。这里只做搬运：
判据 → 台账 → 事件 → 通道，任何一环失败都能单独重跑。

退出码：0 无事 / 1 有新增需要处理 / 2 自身出错（不能当「今天没事」）
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import json
import os
import re
import sys
import traceback
import urllib.request
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import alerts as al  # noqa: E402
from app.ds import runlog  # noqa: E402
from app.ds import series  # noqa: E402
from app.ds import red_items as dsred  # noqa: E402
from app.ds.coverage import (  # noqa: E402
    SCHEDULED_CHECK_IDS, UNMANNED_CHECK_IDS,
)
from app.autodiag import schedule  # noqa: E402
from app.autodiag.schedule import modes as schedule_modes  # noqa: E402

CLIENT_DSN = admin(db="fde_client")
QUIET_ENV = "FDE_ALERT_QUIET"


def parse_quiet(spec: str) -> tuple[dtime, dtime] | None:
    """把 `22:00-08:00` 解析成 (关, 开)。空串 = 不静默；跨午夜允许（关 > 开）。

    要求 `HH:MM` 严格两位：`time.fromisoformat` 太宽容（`2200`、`22.00` 都收），
    而「窗口写错了却看着跑通了」是最坏的失败——它把消息悄悄吞掉。所以先卡格式再解析。
    """
    s = (spec or "").strip()
    if not s:
        return None
    if "-" not in s:
        raise ValueError(f"静默窗口要写成 22:00-08:00 这种（当前 {spec!r}）")
    a, b = (x.strip() for x in s.split("-", 1))
    for x in (a, b):
        if not re.fullmatch(r"\d{2}:\d{2}", x):
            raise ValueError(f"静默窗口时间要写成 HH:MM（当前 {x!r}，出处 {spec!r}）")
    try:
        t0, t1 = dtime.fromisoformat(a), dtime.fromisoformat(b)
    except ValueError as e:
        raise ValueError(f"静默窗口时间不存在（{spec!r}）：{e}") from e
    return t0, t1


def in_quiet(now: datetime, spec) -> bool:
    """(关, 开) 半开区间内为静默；零长度窗口不算静默——别把「24h 不打扰」伪装成配置。"""
    w = parse_quiet(spec) if isinstance(spec, str) else spec
    if not w:
        return False
    t0, t1 = w
    if t0 == t1:
        return False
    cur = now.time()
    return (t0 <= cur < t1) if t0 < t1 else (cur >= t0 or cur < t1)


def _load_dotenv(path: Path) -> None:
    """把 .env 里尚未存在的键补进环境；显式导出的环境变量优先。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v



# 每个判据只读最新两行：`plan()` 只用 `runs[0]`（本轮）和 `runs[1]`（上一轮），
# 第三行往后一行都没被用过。
#
# 上一版是全表 `SELECT ... FROM gov_check_run ORDER BY ran_at DESC` 拉进内存：
# 台账 2026-12-11 已 4900+ 行，每 30 分钟涨 8 行，`details` 里还存着每轮的
# `patrol_items` 全量——读的量随时间线性长，而巡检自己有 180 s 的 check_timeout，
# 长到最后会变成「巡检超时 → 巡检自己红」，比它要看的那些问题更吵。
#
# 为什么不用 `LIMIT`：`ORDER BY ran_at DESC LIMIT N` 砍掉的是**最老的判据**。
# 被砍掉的判据从 `last` 里消失，静默检测就悄悄少报一条，而且不报错——
# 和 F-26 是同一个坏法，只是入口换成了"读多少"。
#
# `run_id DESC` 是必须的：两行 `ran_at` 相同时（同一秒里跑完两个 check）
# 不加破平键，返回顺序不定，`cur`/`prev` 会随机颠倒——红变绿会被读成绿变红。
#
# 失效条件：`plan()` 开始用到 `runs[2]` 或更早的行（比如要算「连续几轮红」），
# 那时把 `rn <= 2` 改成常量 N，并由 plan 侧断言用的是同一年的 N。
LATEST_TWO_SQL = (
    "SELECT check_id, run_id, ran_at, status, red_count, yellow_count, details, dataset"
    " FROM ("
    # 语料身份是两列（K-13 后半截，2026-12-13）：只按 check_id 分区，第二份语料进来后
    # 「上一轮」会取到另一份语料的行，红变绿/绿变红会被读成真的翻转（Prometheus 数据模型：
    # 任一 label 值变了就是另一条序列，dataset 就是那个 label）。
    "   SELECT *, row_number() OVER ("
    "     PARTITION BY check_id, coalesce(dataset, '')"
    "     ORDER BY ran_at DESC, run_id DESC) AS rn"
    "   FROM gov_check_run"
    " ) t"
    " WHERE rn <= 2"
    " ORDER BY check_id, rn"
)


def load_rows(dsn: str) -> list[dict]:
    """读每个判据最新的两行。全表拉取是上一版的写法，见 `LATEST_TWO_SQL` 的注释。"""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(LATEST_TWO_SQL)
        return [dict(r) for r in cur.fetchall()]


def load_orders(dsn: str) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM gov_remediation_order ORDER BY rm_no")
        return [dict(r) for r in cur.fetchall()]


def load_open_keys(dsn: str) -> list[str]:
    """库里当前**开着**（非 closed）的全部事件 dedup_key。

    与 `load_open_order_keys` 的分工：那个回答「上一轮开着的整改单还在不在」，
    用来判「单子消失了没有」；这个回答「这条关闭指令打不打得到东西」，用来保证
    `plan()` 说出口的就是 `apply` 会做的。

    连不上库要往外抛，不许退化成空集：空集会让所有关闭指令被过滤掉，
    页面看起来「本轮无事」，而实际上是一条都没关——比多打几行字坏得多。
    """
    import psycopg

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT dedup_key FROM gov_alert WHERE state <> 'closed'"
                    " ORDER BY dedup_key")
        return [r[0] for r in cur.fetchall()]


def load_open_order_keys(dsn: str) -> list[str]:
    """当前开着的逾期事件 dedup_key。

    逾期事件的关闭需要「上一轮开着什么」，而这不能从 `gov_remediation_order`
    推出来：单子被删掉之后，`orders` 里根本没有它，看起来就像「一直没开过」。
    只有库里的 `gov_alert` 记得它曾经开着。
    """
    import psycopg

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT dedup_key FROM gov_alert"
                    " WHERE kind = 'order_overdue' AND state <> 'closed'"
                    " ORDER BY dedup_key")
        return [r[0] for r in cur.fetchall()]


def _run_order(row: dict) -> tuple:
    """告警侧的「谁更新」排序键：`(ran_at, run_id)`。

    为什么要显式排序（2026-12-13）：SQL 已按 `(check_id, dataset)` 分区，同一个
    `check_id` 会拿到至多 2×语料数 行，而 `ORDER BY check_id, rn` 会把不同语料的
    rn=1 混在一起。不排序就取 `runs[0]/runs[1]`，等于让「上一轮」来自另一份语料。
    `run_id DESC` 是破平键：同一秒跑完两个 check 时，不破平会让红变绿读成绿变红。

    失效条件：`plan()` 开始用到第三行（如「连续几轮红」），那时要改 SQL 的 `rn <= 2`
    与这里一起加常量 N，别只改一边。
    """
    t = row.get("ran_at")
    ts = t.timestamp() if hasattr(t, "timestamp") else float("-inf")
    return (ts, int(row.get("run_id") or 0))


def as_run(row: dict) -> dict:
    d = row.get("details") or {}
    return {
        "run_id": row["run_id"],
        "ran_at": row["ran_at"],
        "status": row["status"],
        "red_count": row["red_count"],
        # 黄单列（K-16）：`plan()` 里的「件数」是红+黄（`runlog.issue_count`）。
        # 这里不带过去，`issue_count` 会把只有黄的一轮读成零件。
        "yellow_count": row.get("yellow_count") or 0,
        # 没有 ids 键就留 None：老台账只存了条数，不能当成「空集合」参与比对
        "ids": d["ids"] if "ids" in d else None,
        "error": d.get("error"),
    }


def plan(rows: list[dict], orders: list[dict], now: datetime,
         open_order_keys: Iterable[str] = (),
         open_keys: Iterable[str] | None = None,
         on_demand: Iterable[str] | None = None,
         external: Iterable[str] | None = None) -> tuple[list[dict], list[dict], dict]:
    """纯函数部分全在 app/ds/alerts.py；这里只负责把库里的形状喂进去。

    `open_order_keys` 是库里当前开着的逾期事件（见 `load_open_order_keys`）；
    不给就是空集，行为与旧版一致（只产不关）。

    `open_keys` 是库里当前**所有**开着的事件（见 `load_open_keys`），用来把
    「按推导该关、但其实没开着」的那些从结果里剔掉。不给就不过滤。
    这两个不能合并：前者判「单子消失了没有」，后者判「关闭指令打不打得到东西」。

    `on_demand` / `external` 是「哪些判据属于按需 / 班次在外部任务」，默认由
    `app.autodiag.schedule.modes()` 从环境变量现算。**显式传参是为了可重放**：
    plan 被当成规格用（"它说出口的就是 apply 会做的"），而读环境变量意味着
    同一份 rows 在不同环境里给出不同结果——重放旧账本时会得到另一份事件清单。
    `main()` 传这一份，测试也能钉住"传进来的就是唯一真相"。
    """
    by_key = series.group_rows(rows)

    events: list[dict] = []
    closes: list[dict] = []
    for key in by_key:
        check_id = key.check_id
        # 扫描自己的 red_count 是「本次新增推送数」，不是违约行；拿它做红事件会自指造噪音
        if check_id == "alert_sweep":
            continue
        # 外部自检（沙箱库 / 源端样本）：结果留在台账里当自检证据，但不进客户事件流。
        # 上一轮把这两类硬接成客户事件（#6/#7），客户点进去会发现那条脏行不在自己库里；
        # 这里顺手把已经开着的旧事件关掉，理由写清楚是口径问题、不是数据修好了。
        if al.is_external(check_id):
            closes.append({"dedup_key": f"{key.label()}:red",
                           "reason": "口径更正：外部自检（fde_sandbox / 源端样本）不计入客户库事件"})
            continue
        if check_id not in al.RED_FROM_LEDGER:
            continue
        runs = sorted(by_key[key], key=_run_order, reverse=True)
        cur = as_run(runs[0])
        prev = as_run(runs[1]) if len(runs) > 1 else None
        # 身份用 `key.label()`：未知语料保持 `check_id`（旧 key 逐字不变），
        # 其他语料 `check_id@dataset`——两份语料的同一条红挤在同一个 key 上会互相关闭。
        out = al.plan_transition(key.label(), prev, cur, owner=al.OWNERS.get(check_id))
        events.extend(out["events"])
        closes.extend(out["closes"])

    # 判据自己跑挂了：单独扫一遍，不看它在不在红通道里。
    #
    # 上面那个循环看不见三种情况：`freshness` / `ref_integrity` 这类**故意不进
    # 事件流**的判据；`alert_sweep`（它的红是自指的，被显式跳过）；以及任何还没
    # 登记进 `RED_FROM_LEDGER` 的新判据。而这三种恰恰最需要「自己跑挂了」这条
    # ——它们平时不吭声，崩了更没人知道。
    #
    # 这里不排除任何一道：`self_error` 的 dedup_key 与 `:red` 不同，撞不上；
    # 万一被两遍都产出，最后那道 `seen` 会去重。
    # 这里也**不筛 `is_external`**，和静默同一个理由：`external` 说的是「这条判据
    # 的结果算不算客户库的数据」，而「它崩了」是运行健康。`source_values` 崩了
    # 既不在红通道、又会被 external 排除，那就是彻底沉默。
    # 报出来也不会被误读成客户数据问题——`plan_transition` 给它固定的是
    # 「判据自己跑挂了 / amber」，不是数据红。
    # 下面两支（「判据自己跑挂了」与「哨兵发不出消息」/静默）按 `check_id` 合起来看：
    # 运行健康和「多久没跑」是判据的全局属性，不是某一份语料的属性——按语料拆开会让
    # 一份语料崩了、另一份正常时被算成「已恢复」，也会让静默题面拼出 `check_id@dataset`，
    # 与清单里的 `check_id` 对不上而假报「从没跑过」。
    by_cid: dict[str, list] = {}
    for key, grp in by_key.items():
        by_cid.setdefault(key.check_id, []).extend(grp)

    for cid, runs in by_cid.items():
        cur = as_run(sorted(runs, key=_run_order, reverse=True)[0])
        if cur.get("status") != "error":
            continue
        events.extend(al.plan_transition(cid, None, cur)["events"])

    # 哨兵自己发不出消息：单独一支。它既不是数据红（`red_count` 的口径是推送数）、
    # 也不是 error（那表示脚本崩了）——它表示「跑完了，但没送到人手上」。
    # 上面那个循环对它整条 continue，`status='fail'` 因此曾经零事件。
    delivery = al.delivery_events(by_cid.get("alert_sweep") or [])
    events.extend(delivery["events"])
    closes.extend(delivery["closes"])

    # `last` 只喂静默判定，所以**不按 `is_external` 过滤**：那个过滤是给 `:red`
    # 事件用的（外部自检的结果不进客户库事件流），跟「它多久没跑」是两件事。
    # 剔了会有个很难看的假事件：source_values 明明刚跑过，因为被剔出 last，
    # 题面里找不到它的 ran_at，于是被报成「从没跑过」。
    last = {cid: as_run(sorted(rs, key=_run_order, reverse=True)[0]) for cid, rs in by_cid.items() if rs}
    # 静默的题面 = 「清单里该跑的全部」∪「台账里跑过的」。
    #
    # 用清单当权威、历史只作补充。只用历史的话，一个**从没写过台账**的判据
    # （新加的、库重建后的第一轮、check_id 拼错了的）永远进不了题面：
    # 它停一辈子也不会有人知道，而这正是 F-26 那一类坏法换个入口。
    #
    # 这里**故意不剔 `is_external`**，与上面 `last` 的过滤不一致，是有意的：
    # external 说的是「这条判据的结果算不算客户库的数据」，而静默问的是
    # 「有没有人在跑它」。`source_values` 跑的是源端样本、结果不进客户事件流，
    # 但它仍然是巡检的一步，停了照样得报——只是报成「没人复跑」这一类
    # （`silent_events` 的 issue_fields 固定归 alert_sweep），不混进数据类。
    #
    # 五档都进题面，靠 `_mode_of` 分说法：
    #   - SCHEDULED / EXTERNAL 要报（后者班次在别的计划任务里，停了同样是事故）；
    #   - ON_DEMAND 认识它但不报（`silent_events` 里直接跳过）——并进来是为了让
    #     「按需触发」那条分支真的可执行；以前 autodiag 从不进题面，那段代码一行都没跑过；
    #   - `last` 里冒出来的陌生 id → unregistered，必须报。
    #
    # `autodiag_patrol` 归哪一档**跟着开关走**（`app.autodiag.schedule.modes`）：
    # 开关 off（常态）→ 按需，不报；开关 on（计划任务已挂）→ external，判静默。
    # 不这么切的话，任务挂上后它仍算「按需」，停摆就没人知道——刚接上的监测自己摘掉。
    on_demand_ids, external_ids = (
        schedule_modes() if on_demand is None or external is None
        else (set(on_demand), set(external)))
    expected = sorted(set(last) | set(SCHEDULED_CHECK_IDS)
                      | set(external_ids) | set(on_demand_ids))
    # 剩下的两种说法靠 scheduled/on_demand 传下去：在清单里是「迟到了」，
    # 不在清单里是「没有班次」——后者等多久都不会绿（time_alignment 挂在页面上 163 小时那次）。
    #
    # 它同时负责关 `:silent`（2026-12-11）：一场判据在跑，就是「静默不成立」的全部证据。
    # 这个判断必须留在这里——上面那个按 check_id 循环有两处 `continue`（`alert_sweep`
    # 自指的 `:red`、外部自检），它们跳过的是整条 `plan_transition`，曾经把
    # `:silent` 的关闭一起跳掉，`#12 alert_sweep:silent` 因此挂了 12 天。
    silent = al.silent_events(last, now, expected=expected,
                              scheduled=SCHEDULED_CHECK_IDS,
                              external=external_ids,
                              on_demand=on_demand_ids,
                              unmanned=UNMANNED_CHECK_IDS)
    events.extend(silent["events"])
    closes.extend(silent["closes"])
    # 谁都没登记班次：汇总成一条。`unmanned` 那档不报（设计如此），这一档必须报——
    # 否则漏登记的判据停了永远不会有人知道（N-12 换了个入口）。
    if silent["unregistered"]:
        events.append(al.unregistered_event(silent["unregistered"]))
    else:
        closes.append({"dedup_key": al.UNREGISTERED_KEY,
                       "reason": "所有判据都已登记班次"})
    over = al.overdue_events(orders, now.date(), previous=open_order_keys)
    events.extend(over["events"])
    closes.extend(over["closes"])

    # 同一个 dedup_key 一次只能出一条，去重放在最后一道
    seen: dict[str, dict] = {}
    for e in events:
        if e["dedup_key"] in seen:
            continue
        seen[e["dedup_key"]] = e
    # 汇总必须用去重后的那份：`events` 里同一条可能来两遍（`:self_error` 会被
    # 红通道和下面的 error 扫描各产一次，注释里就写了「靠 seen 去重」），
    # 用它统计会把「事件 6 条」说成 7 条，而真正写进库的只有 6 条。
    final = list(seen.values())

    # 只留「真的开着」的那几条关闭指令。
    #
    # 为什么必须过这一道：`plan()` 是纯函数，它不知道库里现在是开是关，于是把
    # 「按推导该关」的全列了出来。`--dry-run` 因此每次都打「待关 20+ 条」，
    # 而真正执行时 `UPDATE ... WHERE state<>'closed'` 只命中一两行——**计划说的
    # 和做的事不是一件事**。这种偏差最坏的地方不是多打几行字：它会让人以为
    # 「这一轮关掉了十几条」，于是下次真有一批事件该关而没关时，没人会注意。
    #
    # 一手对照 terraform：`plan` 的第一步就是 "Reads the current state of any
    # already-existing remote objects to make sure that the Terraform state is
    # up-to-date"，然后才 compare / propose；文档还专门写了 `-refresh=false`
    # 会让 plan **"incomplete or incorrect"**。我改之前那版就是 `-refresh=false` 的效果。
    #   https://developer.hashicorp.com/terraform/cli/commands/plan
    # 不给 `open_keys` = 不断言当前状态（老调用点、纯逻辑测试），行为与旧版一致。
    if open_keys is not None:
        live = set(open_keys)
        closes = [c for c in closes if c["dedup_key"] in live]

    return final, closes, al.summarize([{"state": "open", **e} for e in final])


def needs_redelivery(old_dl: dict | None) -> bool:
    """上轮**建了事件但没送到人手上**的那条，这一轮要补推。

    两种没送到：撞上静默窗口被压住（`deferred`），或者真的推了但失败（`ok is False`）。
    原先只认 `deferred`——那等于说「被压住的不许丢，推失败的可以丢」。而推失败更常见：
    通道抖动一次、webhook 换了个错的、飞书限流，都会走到这一支。

    只认 `deferred` 的后果不是「少推一条」，是**那条消息永久消失**：下一轮 `is_new=False`、
    `new_ids` 空 → 不推；红消了 → 事件被关，更不会推。页面上事件还在、`delivery.ok=false`
    也留着，但通知链路断了就断了，页面没人盯的时候没人知道。

    成功那一轮由 `_mark_delivery` 写 `ok: True`，所以补推一次成功后就不再重复。
    """
    d = old_dl or {}
    return bool(d.get("deferred")) or d.get("ok") is False


def upsert(dsn: str, events: list[dict], closes: list[dict], now: datetime) -> dict:
    """开/更新事件，关掉已归零的事件。返回本次真正推出去的条数与级联关掉的条数。

    更新也涨 seen_count：它回答的是「这件事存在了几轮」，不是「推了几次」。

    `cascaded` 是「跟着目标一起归档的自动诊断结论」条数。单独计数是因为它
    和 `closes` 不是一回事：`closes` 是计划要关的，`cascaded` 是库里真有的——
    多数时候是 0（那条红从没被诊断过），打印出来能看出差别，不必猜。
    """
    import psycopg
    from psycopg.rows import dict_row

    pushed: list[dict] = []
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        for e in events:
            cur.execute(
                "SELECT alert_id, state, seen_count, detail FROM gov_alert"
                " WHERE dedup_key = %s AND state <> 'closed'",
                (e["dedup_key"],),
            )
            hit = cur.fetchone()
            # 投递痕迹（delivery）是运营状态，不属于判据结论：更新时并进来，
            # 否则每轮扫一遍就把上轮的「被静默压住 / 推失败」擦掉，欠推永远补不出来。
            old_dl = ((hit or {}).get("detail") or {}).get("delivery")
            merged = dict(e.get("detail") or {})
            if old_dl:
                merged["delivery"] = old_dl
            payload = json.dumps(merged, ensure_ascii=False, default=str)
            if hit:
                # owner 也要跟着刷。原来只在 INSERT 时写，于是「登记表补了责任人」
                # 对已经存在的事件无效——#15 的 owner 改完代码还是「待指派」，
                # 页面上看起来像改了没生效。用 COALESCE 而不是直接覆盖：
                # 算出「待指派」时不写（保留库里可能已经人工指过的值），
                # 算出了具体人时才纠正。
                cur.execute(
                    "UPDATE gov_alert SET last_seen = %s, seen_count = seen_count + 1,"
                    " title = %s, severity = %s, detail = %s::jsonb,"
                    " owner = COALESCE(%s, owner)"
                    " WHERE alert_id = %s",
                    (now, e["title"], e["severity"], payload,
                     None if (e.get("owner") or "待指派") == "待指派" else e["owner"],
                     hit["alert_id"]),
                )
                alert_id = hit["alert_id"]
                is_new = False
            else:
                cur.execute(
                    "INSERT INTO gov_alert (dedup_key, check_id, kind, severity, title, detail, owner, first_seen, last_seen)"
                    " VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s) RETURNING alert_id",
                    (
                        e["dedup_key"], e["check_id"], e["kind"], e["severity"],
                        e["title"], payload, e.get("owner"), now, now,
                    ),
                )
                alert_id = cur.fetchone()["alert_id"]
                is_new = True
            # 只有两类值得叫醒人：第一次出现，或红行里出现了新增编号。
            # 「同一批红再跑一次」只涨 seen_count，不推——刷屏等于没有告警。
            # 第三类：上轮撞上静默窗口、被压住的那条。不补推，静默就变成丢消息。
            new_ids = (e.get("detail") or {}).get("new_ids") or []
            owed = needs_redelivery(old_dl)
            if (e.get("notify") and (is_new or new_ids)) or owed:
                pushed.append({**e, "alert_id": alert_id, "is_new": is_new, "owed": owed})
        cascaded = 0
        # 级联（2026-12-11）：被诊断的那条红关了，诊断结论要跟着归档。
        # 不关的后果不是「结论多留一会儿」，是**重诊断被永久挡住**：
        # `source.PICK_SQL` 用 NOT EXISTS(autodiag:<key> 未关) 排候选，
        # 那条红修好再坏也不会再被看第二眼。挑哪些键见 al.cascade_keys。
        # 关的是**结论**不是问题——问题为什么关，下面第一条的 reason 写在它自己身上。
        for c in closes:
            cur.execute(
                "UPDATE gov_alert SET state = 'closed', closed_at = %s, closed_reason = %s"
                " WHERE dedup_key = %s AND state <> 'closed'",
                (now, c["reason"], c["dedup_key"]),
            )
        for k in al.cascade_keys(closes):
            # 第二道锁：`cascade_keys` 已经只产 `autodiag:` 前缀的键，但前缀匹配
            # 写错一个字符就会关到别人。SQL 上再钉一次 check_id，见
            # 《定时自动诊断》7.1「能关的只有自己」。
            cur.execute(
                "UPDATE gov_alert SET state = 'closed', closed_at = %s, closed_reason = %s"
                " WHERE dedup_key = %s AND check_id = %s AND state <> 'closed'",
                (now, "目标红已关闭，诊断结论随之归档", k, al.AUTODIAG_CHECK_ID),
            )
            cascaded += cur.rowcount
    return {"pushed": pushed, "cascaded": cascaded}


def deliver(pushed: list[dict], webhook: str, channel: str, dsn: str,
            deferred: str = "") -> list[str]:
    """外发。没配 webhook 就不外发，但打印出来——「没通道」不能变成「没发生」。

    `deferred` 非空表示撞上静默窗口（如 `22:00-08:00`）：**不推**，但在事件上留
    `delivery.deferred`，下一轮窗口外的扫描会看到它并补推一次——静默不该等于丢消息。
    """
    errs: list[str] = []
    if not pushed:
        return errs  # 没有要推的，就别发一个空包出去，也别把它记成「外发失败」
    if deferred:
        _mark_deferred(dsn, pushed, deferred)
        print(f"（静默窗口 {deferred}：{len(pushed)} 条已建事件留在投递箱，等窗口结束后的下一轮补推）")
        return errs
    if not webhook:
        print(f"（未配置外部通道，{len(pushed)} 条已落投递箱）")
        return errs

    def body(items: list[dict]) -> dict:
        lines = [f"[{i+1}] {e['title']}（{e['severity']} · {e.get('owner')}）" for i, e in enumerate(items)]
        text = "数据治理中控台 · 判据告警\n" + "\n".join(lines)
        if channel == "feishu":
            return {"msg_type": "text", "content": {"text": text}}
        if channel == "dingtalk":
            return {"text": {"content": text}}
        return {"text": text, "items": items}

    try:
        req = urllib.request.Request(
            webhook,
            data=json.dumps(body(pushed), ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"HTTP {resp.status}")
        _mark_delivery(dsn, pushed, channel, None)
        print(f"已外发 {len(pushed)} 条 → {channel}")
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        errs.append(err)
        print(f"[warn] 外发失败（事件仍在投递箱里，不算推过）：{err}", file=sys.stderr)
        _mark_delivery(dsn, pushed, channel, err)
    return errs


def _mark_deferred(dsn: str, pushed: list[dict], window: str) -> None:
    """静默窗口压住的那批：在事件上留痕，下一轮才补推得出来。"""
    import psycopg

    note = json.dumps({"deferred": window, "ok": False}, ensure_ascii=False)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        for e in pushed:
            cur.execute(
                "UPDATE gov_alert SET detail = detail || jsonb_build_object('delivery', %s::jsonb)"
                " WHERE alert_id = %s",
                (note, e["alert_id"]),
            )


def _mark_delivery(dsn: str, pushed: list[dict], channel: str, err: str | None) -> None:
    """外发结果要留在事件上：失败时否则第二天没人知道这条其实没送达；成功时清掉 deferred。"""
    import psycopg

    note = json.dumps({"channel": channel, "ok": err is None, "error": err},
                      ensure_ascii=False)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        for e in pushed:
            cur.execute(
                "UPDATE gov_alert SET detail = detail || jsonb_build_object('delivery', %s::jsonb)"
                " WHERE alert_id = %s",
                (note, e["alert_id"]),
            )


def record_sweep(dsn: str, t0: float, events: list[dict], closes: list[dict],
                 pushed: list[dict], errs: list[str], channel: str,
                 quiet: str | None = None) -> int | None:
    """把「扫描自己跑过没有」写进同一张运行台账。

    没有这一行，中控台就有一个无法回答的问题：页面上的数字是「现在」还是「上周」？
    扫描的 check_id 是 `alert_sweep`，它的 red_count 口径是**本次新增推送条数**
    （不是违约行数）——两种量混成一个数，趋势线又会失去意义。
    """
    import time

    import psycopg

    with psycopg.connect(dsn) as conn:
        open_n = conn.execute("select count(*) from gov_alert where state <> 'closed'").fetchone()[0]
    details = {
        "red_metric": "pushed_events",
        "events": len(events),
        "closes": len(closes),
        "pushed": len(pushed),
        "channel": channel or "inbox",
        "quiet": quiet,
        "error": errs[0] if errs else None,
        "open": int(open_n),
        # 逐项身份（K-20）：这一道的红单位是**推送事件**，身份就是 `alert_id`。
        # 于是「这一轮新推了哪几条」可以和上一轮比：推过的不会重复推，
        # 差集里的 `new` 只可能是新事件，`cleared` 只可能是被关掉的。
        **dsred.payload([dsred.key("alert", e["alert_id"]) for e in pushed
                         if e.get("alert_id") is not None], total=len(pushed)),
    }
    try:
        return runlog.record(
            "alert_sweep",
            "fail" if errs else "ok",
            len(pushed),
            int((time.perf_counter() - t0) * 1000),
            dataset="fde_client @ gov_alert",
            details=details,
            dsn=dsn,
        )
    except Exception as e:  # 写不进去要说出来：自检缺一条，不能当扫描成功
        print(f"[warn] 扫描自检没写进台账：{type(e).__name__}: {e}", file=sys.stderr)
        return None


def cmd_list(dsn: str) -> int:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT alert_id, severity, state, check_id, title, owner, first_seen, last_seen, seen_count"
            " FROM gov_alert WHERE state <> 'closed' ORDER BY severity DESC, last_seen DESC"
        )
        rows = [dict(r) for r in cur.fetchall()]
    if not rows:
        print("没有未关闭的事件")
        return 0
    for r in rows:
        print(
            f"#{r['alert_id']:<3} [{r['severity']:5s}] {r['state']:5s} {r['seen_count']}轮 "
            f"{r['title']}（{r['owner'] or '待指派'}，最近 {r['last_seen']:%m-%d %H:%M}）"
        )
    return 0


def cmd_state(dsn: str, alert_id: int, state: str, by: str | None, reason: str | None, now: datetime) -> int:
    import psycopg

    if state == "acked" and not by:
        print("[error] 认领要写 who：没有责任人的 ack 等于没认领", file=sys.stderr)
        return 2
    if state == "closed" and not reason:
        print("[error] 关闭要写原因；且不能写「已修复」，修复由复跑归零证明", file=sys.stderr)
        return 2
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        # 先取 dedup_key：关闭时要靠它算出「这条红的诊断结论是哪个键」。
        # 不取就只能按 alert_id 关自己，人工关掉红之后结论还 open，
        # 重诊断继续被 `NOT EXISTS` 挡着——巡检那条路径修了，人工这条没修。
        cur.execute("SELECT dedup_key FROM gov_alert WHERE alert_id = %s", (alert_id,))
        row = cur.fetchone()
        if row is None:
            print(f"[warn] #{alert_id} 不存在（没有改动）", file=sys.stderr)
            return 2
        key = row[0]

        own = 0
        if state == "acked":
            cur.execute(
                "UPDATE gov_alert SET state = 'acked', acked_by = %s, acked_at = %s"
                " WHERE alert_id = %s AND state = 'open'",
                (by, now, alert_id),
            )
            own = cur.rowcount
        else:
            # 自己 + 级联结论。第一条用人的 reason，级联用固定说法——
            # 「谁为什么关的」只有人说得清；结论那条只是跟着归档。
            # 只拿第一条的 rowcount 判断「这次到底改了没有」：后面几条是顺手
            # 归档，它们不存在也不该把这次操作说成失败。
            for i, k in enumerate(al.close_targets(key)):
                # i==0 是用户点的那条（check_id 是判据名，不能钉）；
                # i>0 是跟着归档的诊断结论，SQL 上钉死 check_id —— 同 upsert 的理由。
                if i == 0:
                    cur.execute(
                        "UPDATE gov_alert SET state = 'closed', closed_at = %s, closed_reason = %s"
                        " WHERE dedup_key = %s AND state <> 'closed'",
                        (now, reason, k),
                    )
                else:
                    cur.execute(
                        "UPDATE gov_alert SET state = 'closed', closed_at = %s, closed_reason = %s"
                        " WHERE dedup_key = %s AND check_id = %s AND state <> 'closed'",
                        (now, "目标红已手动关闭，诊断结论随之归档", k, al.AUTODIAG_CHECK_ID),
                    )
                if i == 0:
                    own = cur.rowcount
        got = own
    if not got:
        print(f"[warn] #{alert_id} 不存在或状态已不是预期（没有改动）", file=sys.stderr)
        return 2
    print(f"#{alert_id} → {state}")
    return 0


def main(argv: list[str]) -> int:
    import time

    _load_dotenv(ROOT / ".env")
    t0 = time.perf_counter()
    dsn = os.environ.get("FDE_CLIENT_DSN", CLIENT_DSN)
    webhook = os.environ.get("FDE_ALERT_WEBHOOK", "")
    channel = os.environ.get("FDE_ALERT_CHANNEL", "json")
    quiet_spec = os.environ.get(QUIET_ENV, "")
    dry = False
    record = True
    mode = "scan"
    alert_id = None
    by = reason = None
    now = datetime.now(timezone.utc).astimezone()

    for a in argv:
        if a == "--dry-run":
            dry = True
        elif a == "--no-sweep":
            record = False
        elif a == "--list":
            mode = "list"
        elif a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--webhook="):
            webhook = a.split("=", 1)[1]
        elif a.startswith("--channel="):
            channel = a.split("=", 1)[1]
        elif a.startswith("--quiet="):
            quiet_spec = a.split("=", 1)[1]
        elif a == "--quiet-off":
            quiet_spec = ""
        elif a.startswith("--ack="):
            mode, alert_id = "acked", int(a.split("=", 1)[1])
        elif a.startswith("--close="):
            mode, alert_id = "closed", int(a.split("=", 1)[1])
        elif a.startswith("--by="):
            by = a.split("=", 1)[1]
        elif a.startswith("--reason="):
            reason = a.split("=", 1)[1]
        elif a.startswith("--now="):
            now = datetime.fromisoformat(a.split("=", 1)[1]).astimezone()
        elif a == "--no-notify":
            webhook = ""
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    if mode == "list":
        return cmd_list(dsn)
    if mode in ("acked", "closed"):
        return cmd_state(dsn, alert_id, mode, by, reason, now)

    try:
        deferred = quiet_spec if in_quiet(now, quiet_spec) else ""
    except ValueError as e:
        print(f"[配置错] {e}", file=sys.stderr)
        return 2

    # 开关值写错时**不能把整条扫描打掉**（2026-12-12 实测：=true 时整份脚本
    # 崩在 `modes()` 的 ValueError 上，走"中控台自身崩了"分支，全部判据的告警
    # 一起停摆一轮）。按 off 继续 + 把原因打出来；定时入口那边仍会 exit 2 拒跑。
    #
    # 这段话留在 `main()` 而不是 `plan()`：`plan()` 是纯函数（同样的入参给同样的
    # 出参、不碰 stdout），审计时它被当成可重放的规格用。往纯函数里塞 print，
    # 重放时会重复打日志，测试里也得 redirect_stdout 才敢调。
    sw_state, sw_problem = schedule.state()
    print(f"  定时开关 {schedule.ENV_KEY}={os.environ.get(schedule.ENV_KEY) or '（未设=off）'}"
          f" → 生效 {sw_state}：autodiag_patrol 归 "
          f"{'有班次（判静默）' if sw_state == 'on' else '按需（不报静默）'}")
    if sw_problem:
        print(f"  [!] {sw_problem}；中控台按 off 继续跑（定时入口那边会 exit 2）。"
              f"写错的值不该让整条扫描停摆。")

    rows = load_rows(dsn)
    sw_modes = schedule_modes()
    events, closes, summary = plan(rows, load_orders(dsn), now,
                                   open_order_keys=load_open_order_keys(dsn),
                                   open_keys=load_open_keys(dsn),
                                   on_demand=sw_modes[0], external=sw_modes[1])
    print(f"判据运行 {len(rows)} 条 · 事件 {len(events)} 条（红 {summary['red']} / 黄 {summary['amber']}）· 待关 {len(closes)} 条")
    if quiet_spec:
        print(f"静默窗口 {quiet_spec} · 现在{'在' if deferred else '不在'}窗口内（门口 {now.strftime('%H:%M')}）")
    for e in events:
        flag = "推" if e.get("notify") else "记"
        print(f"[{flag}] [{e['severity']:5s}] {e['title']}（{e.get('owner')}）")
    for c in closes:
        print(f"[关] {c['dedup_key']}：{c['reason']}")

    if dry:
        return 0

    res = upsert(dsn, events, closes, now)
    if res["cascaded"]:
        print(f"级联归档 {res['cascaded']} 条自动诊断结论（目标红已关闭，见 upsert 注释）")
    errs = deliver(res["pushed"], webhook, channel, dsn, deferred=deferred)
    if record:
        run_id = record_sweep(dsn, t0, events, closes, res["pushed"], errs, channel,
                              quiet=deferred or None)
        if run_id:
            print(f"扫描自检 → run_id={run_id}（新增推送 {len(res['pushed'])} 条，"
                  f"通道 {'inbox(静默)' if deferred else (channel if webhook else 'inbox')}）")
    if errs:
        return 2
    return 1 if res["pushed"] else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except Exception:
        print("中控台脚本自身崩了（这一轮不能当「今天没事」）：", file=sys.stderr)
        traceback.print_exc()
        raise SystemExit(2)
