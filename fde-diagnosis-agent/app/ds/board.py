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

第五条：红是「新翻出来的」还是「本来就有的」（K-15）
------------------------------------------------
判据一旦看得见，历史红会成批翻出来。`defect_logs:captured_at = 2027/01/01 08:00`
在 CSV 里躺了 15 天（440 轮 `warn`、红 0），判据换输入形状后当天 4 轮 `fail`——
数据没变，变的是判据。这时若只报「有一条红」，改判据的人会以为是自己弄坏的，
而真正的问题（源端写错了日期）反而被当成自己造的。

所以每行多一个**归因维**：`red_state ∈ {new, persisting, cleared, none,
no_history, unknown}`，取的是「这一行」与「同一个 `check_id` 的上一行」的比较。
判据改过（`code_hash` 不同）时，`new` 一律带 `possibly_from_check_change`——
这正是 dbt 的做法：`state:modified` 只检测代码/配置/manifest 元数据的变化，
「not changes to the data itself」，两条通道分开报，不合并成一个红数。

两条不许省的边界：
- **上一行取不到就写 `no_history`**，不默认成 0（那是「上次没红」，我们没有这个证据）。
  依据同 dbt：「If a seed file is >1 MiB in size, dbt cannot compare its contents and
  will raise a warning as such」——比不了就说比不了。
- **「有没有红」按档位判（`status == "fail"`），不按 `red_count > 0` 判。**
  真库反证：`alert_sweep` 上一轮 `ok / red_count=2`（推了两条），按计数算会判成
  「上一轮有红、这一轮清了」——而它从来没有违约。档位是 K-17/K-18 统一过的那根轴。

第六条：判据级不够，还要逐项（K-20）
--------------------------------
K-15 的差分会把「上周红 A 行、这周红 B 行」显示成 `persisting`——行数一样，
做事的人和没做事的人看起来一样。所以写侧另交一份 `details.red_items`
（规约与一手依据见 `app/ds/red_items.py`），读侧在这里做集合差集：`new_items` /
`cleared_items` 与 `items_state ∈ diffed / unwritten / cur_omitted / prev_omitted /
no_prev / truncated / dup_keys`。

三条边界，缺一条就会造出比「不分项」更糟的假象：
- **老台账没有这一维**（`unwritten`）→ 不下差集，也不当「清空」；
- **任一侧被截断**（`truncated`）→ 两个方向都不下结论（`new` 同样会误报）；
- **键不唯一**（`dup_keys`）→ 差集无意义，只报「身份不唯一」。

仍然到不了的地方（如实写在 DOC-165）：`time_alignment` 的红单位是行、台账里只有
库对身份；`data_contract` 的隔离行没有主键——这两道固定 `cur_omitted`。
它们要逐项，得先有能指到行的东西，不是把键写得更花。

合计怎么数（K-21）：`totals` 里这一族只数**判据道数**，且「用不了」按
`items_by_state` 分桶——`unwritten`（写侧没交）/ `prev_omitted`（上次没写，等下一轮）/
`cur_omitted`（这次列不出来）/ `dup_keys`（键重复）要动的人不一样，
合成一个「列不出 N」只够报警，不够分工。

失效条件
--------
- 语料身份已改成 `(check_id, dataset)`（2026-12-13）：分组、最近两行、页面卡片三处
  都按两列走。**这一条不再是失效条件**，但留下它的后半截：真有第二份语料时，页面
  会把同一个 `check_id` 出两张卡，靠 `dataset` 列区分；如果那时页面没有显示这一列，
  人看到的就是「同一件事有两个互相矛盾的红数」——所以新增卡片字段时别把 `dataset` 丢了。
- `STALE_HOURS` 是「巡检 30 分钟一轮 + `data_health` 日跑」这套班次下的数。
  班次改了（例如日跑判据变周跑），这个阈值必须跟着改，否则一条周跑的判据
  会有 6 天显示「静默」——那是假红，人会学会无视它。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import red_items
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


def _count2(v) -> tuple[int, bool]:
    """`_count` 的完整版：返回 `(数, 这个形状读懂了没)`。

    为什么要多一位（2026-12-12 审出来，B-1/B-3）：读侧的容错把「读不懂」和「真是 0」
    变成同一个数——`not_judged: "3"` 静默变 0，`items_total: [1]` 直接 500，
    `3.7` 被截成 3。三种错长得不一样，页面上却要么全一样、要么整页崩。
    依据（JSON Schema Validation §6.1.1）：“String values MUST be one of the six
    primitive types (`null`, `boolean`, `object`, `array`, `number`, or `string`),
    or `integer` which matches any number with a zero fractional part.”——
    `"3"` 不是 number，`3.7` 不是 integer，把它们「读成」3 是读错，不是宽容。

    缺省（`None`）算读懂：没写这个字段就是 0，这条由调用方另行区分（A-8 的分母）。
    """
    if v is None:
        return 0, True
    if isinstance(v, bool):
        return 0, False                      # bool 是 int 的子类，但「是/否」不是计数
    if isinstance(v, int):
        return (v, True) if v >= 0 else (0, False)
    if isinstance(v, float):
        return (int(v), True) if v.is_integer() and v >= 0 else (0, False)
    if isinstance(v, (list, tuple, set)):
        return len(v), True
    if isinstance(v, dict):
        vals = list(v.values())
        if vals and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0
                        for x in vals):
            return sum(vals), True         # 直方图：合计
        return len(v), True                # 清单：条数（退路）
    return 0, False                        # 字符串等：不猜


def _count(v) -> int:
    """台账里的「计数」有几种写法，全都要认——差别不是风格，是同一件事的两份副本。

    实测（K-22，2026-12-12）：写侧 `collect_issues` 写的是**整数** `len(nj_why)`，
    而这里原来只认 `list/tuple`，于是真库 `not_judged=3` 在页面上显示成 **0**——
    一个「没判 0」的假绿，正好是这一层要防的形状。早期测试行用的是 list，
    所以单测一直是绿的：两边各自自洽，合起来错。

    只取数的那一半；「读没读懂」在 `_count2`。谁需要把读不懂说出来，就用 `_count2`。
    """
    return _count2(v)[0]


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


def _is_red(row: dict) -> bool | None:
    """这一行算不算「有红」。判据是**档位**，不是 `red_count`。

    真库反证（2026-12-12）：`alert_sweep` 上一轮 `status=ok, red_count=2`
    （推了两条），按 `red_count>0` 算「上一轮有红」会把它判成 `cleared`——
    而它从头到尾没有违约，只是「这一轮推了、下一轮没推」。档位才是 K-17/K-18
    统一过的那个轴：`fail` = 判出了违约，`warn` = 只有黄，`ok` = 干净。
    `status` 缺失（NULL）→ `None`，不猜。
    """
    s = row.get("status")
    if s is None:
        return None
    return str(s) == "fail"


def _code_changed(cur: dict, prev: dict) -> bool | None:
    a, b = cur.get("code_hash"), prev.get("code_hash")
    if not a or not b:
        return None
    return str(a) != str(b)


RED_STATES = ("new", "persisting", "cleared", "none", "no_history", "unknown")


def red_state(row: dict, prev: dict | None) -> dict:
    """这一行的红相对「同一个 check_id 的上一行」是什么来历（K-15）。

    返回 `{state, code_changed, caveat}`。`caveat` 只有一种取值
    `possibly_from_check_change`：新红 + 判据改过 → 别急着认领成自己的回归。
    """
    if prev is None:
        return {"state": "no_history", "code_changed": None, "caveat": None}
    cur, old = _is_red(row), _is_red(prev)
    if cur is None or old is None:
        return {"state": "unknown", "code_changed": None, "caveat": None}
    if cur and not old:
        state = "new"
    elif cur:
        state = "persisting"
    elif old:
        state = "cleared"
    else:
        state = "none"
    changed = _code_changed(row, prev)
    return {
        "state": state,
        "code_changed": changed,
        "caveat": "possibly_from_check_change" if (state == "new" and changed) else None,
    }


def _why_parse(v) -> tuple[dict, int]:
    """`(有效分桶, 被丢掉的条目数)`——A-3 + B-3。

    为什么把「丢了几条」也交出去：上一版只返回 dict，脏桶值（`{"列可空": "1"}`、
    `{7: 1}`、`{"列可空": -1}`）被静默丢掉，然后**表现成 `not_judged_unrecorded`**——
    和「写侧压根没写分桶」长得一模一样。于是「有人写了但写坏了」永远查不出来。
    k8s 的 Condition 把 `Reason`（必填）与 `Message`（人话）分开，正是为了让
    「没给理由」与「理由写坏了」不是同一句话。

    口径：只收 `{非空字符串: 非负整数}`；`True` 是 int 的子类，挡掉。
    失效条件：若哪天真的需要「桶里带样本键」，值是 dict 时就该换结构，
    不许在这个函数里猜——它会静默把 dict 当 0，页面显示「原因未记」。
    """
    if not isinstance(v, dict):
        # 整个字段不是 object：算「一条都没读出来」。空 dict 与缺省不在此列。
        return {}, (0 if v is None else 1)
    out = {}
    dropped = 0
    for k, n in v.items():
        if isinstance(k, str) and k and isinstance(n, int) and not isinstance(n, bool) and n >= 0:
            out[k] = n
        else:
            dropped += 1
    return out, dropped


def _why_map(v) -> dict:
    """只要分桶的那一半。给「上一行」用——上一行的脏值不该影响这一行的形状判断。"""
    return _why_parse(v)[0]


def _why_state(cur: dict, prev: dict) -> dict:
    """原因码的新旧三分（A-11）：`{new: {码: 数}, persisting: {...}, cleared: {...}}`。

    口径与 `red_state` 一致：**按码**比，不按格子比。上一行没写这一维（老行）时
    `prev` 是空 dict，此时所有码都算 `new` —— 这比笼统说「持续」诚实：我们确实
    不知道它以前在不在。
    失效条件：只比相邻两行。判据停跑一轮再回来，「新」会重新算一遍——这是刻意的，
    两行之外的「是不是真新」要靠 `run_id` 序列，不是这一层能回答的。
    """
    out = {"new": {}, "persisting": {}, "cleared": {}}
    for k, n in cur.items():
        (out["persisting"] if k in prev else out["new"])[k] = n
    for k, n in prev.items():
        if k not in cur:
            out["cleared"][k] = n
    return out


def check_view(row: dict, now: datetime | None = None,
               stale_hours: float = STALE_HOURS, prev: dict | None = None) -> dict:
    """一行台账 → 页面要的字段。`status` 原样透传，不改写、不合并。

    `prev` 传同一个 `check_id` 的上一行（没有就传 `None`），只用于归因维（K-15）。
    """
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
    attribution = red_state(row, prev)
    # 逐项身份（K-20）：判据级差分看不出「上周红 A 行、这周红 B 行」。
    # `items` 是这一轮写侧给出的键（可能被截断、可能列不出来），`idiff` 是两个方向
    # 的差集；两者都要透传，页面才能说「新增 2 项 · 清掉 1 项」而不是「持续红」。
    items = red_items.payload_of(d)
    idiff = red_items.diff(d, _details(prev) if prev is not None else None)
    # 没判的两个数必须分开算（A-1 的读侧根因）：`not_judged` 是**格子数**，
    # `by_status.skipped` 是**判据条数**。老页面把后者贴在「没判」上、把前者塞进
    # 括号，于是出现「没判 0（列可空 1 / 没登记事件列 2）」——一个主语配两个单位。
    _nj, _nj_ok = _count2(d.get("not_judged"))
    # 分桶的两个出口分开：`_why` 是能用的那部分，`_why_dirty` 是「写了但写坏了」的条目数。
    _why, _why_dirty = _why_parse(d.get("not_judged_by_why"))
    # 数字字段一律过 `_count2`：读不懂给 0，但**记一笔**（B-1）。裸 `int()` 会在
    # `[1]` 上抛 TypeError、"abc" 上抛 ValueError，整页 500；而 `"3"` 又被它悄悄当 3。
    _items_total, _it_ok = _count2(d.get("not_judged_items_total"))
    _conf_total, _cf_ok = _count2(d.get("not_judged_why_conflict_total"))
    _judged, _j_ok = _count2(d.get("judged"))
    _considered, _c_ok = _count2(d.get("considered"))
    _unreadable = sum(1 for ok in (_nj_ok, _it_ok, _cf_ok, _j_ok, _c_ok) if not ok)
    return {
        "check_id": row.get("check_id") or "?",
        "run_id": row.get("run_id"),
        # 语料身份（K-13 的后半截，2026-12-13）：接第二份语料时，同一个 check_id 会有
        # 两张卡，人只能靠这一列区分它们。空串照原样交给页面，不编「默认语料」。
        "dataset": str(row.get("dataset") or ""),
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
        "not_judged": _nj,
        # 没判的原因码分桶（K-22）：老行没这一维时给空 dict——页面据此显示「原因未记」，
        # 不许把它显示成「没有没判的」。口径与写侧一致：只涵盖 `reason=not_judged` 的格子。
        "not_judged_by_why": _why,
        # 有数无桶／有桶不足（A-2/A-12）：格子数减去各桶之和，就是「知道没判、但不知道
        # 为什么」的那部分。页面必须把它单独说出来——否则读者会把「已归因的 2 格」
        # 当成「全部的 3 格」，剩下 1 格从此隐身。取 max(0, ...) 是防写侧多算带来的负数。
        "not_judged_unrecorded": max(0, _nj - sum(_why.values())),
        # 写侧到底有没有报过这个字段（A-8）：`not_judged` 缺省与 `not_judged = 0`
        # 在页面上长得一模一样，所以分母要另算——「有几条判据报了没判」。
        "not_judged_reported": "not_judged" in d,
        # 原因码的新旧（A-11）：和 `red_state` 一个道理——「新冒出来的原因」要有人管，
        # 「一直在那儿的原因」是存量。按码比，不按格子比。
        # 依据（Prometheus alerting rules）："The optional `for` clause causes Prometheus
        # to wait for a certain duration between first encountering a new expression output
        # vector element and counting an alert as firing for this element."——「第一次见到」
        # 与「持续」在告警语义里是两个状态，不能只留一个数。
        "not_judged_why_state": _why_state(_why, _why_map(_details(prev).get("not_judged_by_why"))
                                           if prev is not None else {}),
        # 逐格身份（A-7）：分桶只回答「几格」，这三件回答「哪几格」。`items` 是
        # 被 `red_items.CAP` 截断过的样本，`total` 是真实格数——两个数不许合成一个。
        "not_judged_items": ([str(x) for x in d.get("not_judged_items")]
                             if isinstance(d.get("not_judged_items"), list) else []),
        "not_judged_items_total": _items_total,
        "not_judged_items_truncated": bool(d.get("not_judged_items_truncated")),
        # 同格异码（A-4）：写侧 `setdefault` 只留第一个码，第二个码被吞掉。现在写侧把
        # 冲突另存 `not_judged_why_conflict`，读侧原样透传——「这一格同时像两种病」
        # 是信息，不是要把其中一个删掉。
        # 单位（B-2）：写侧现在按**格**去重（`len(set(键))`），和页面标签「同格异码 N」
        # 同一个单位；这里只做数的搬运，不再自己解释。
        "not_judged_why_conflict": _conf_total,
        # 读不懂的形状（B-1/B-3）：页面上「0」和「读不懂」从此是两个数。`unreadable_fields`
        # 数的是**字段**（`judged` / `considered` / 两个 total / `not_judged` 本身），
        # `not_judged_why_dirty` 数的是**分桶条目**（写了但形状不对的那几条）。
        "unreadable_fields": _unreadable,
        "not_judged_why_dirty": _why_dirty,
        # `notes` 与 `not_judged` 共键（A-6）：写侧的 `notes` 同时装「没判的格子」和
        # 「note 级留痕」，两者键可能相同。页面把 `notes` 当「说明」显示，就会在
        # 没判行上出现「没判 3 · 说明 3」——同一个 3 说两遍，读的人以为是两类。
        # 这里算差：`notes − 没判格` 才是**另外那类**留痕。
        # 前提（写侧契约）：`not_judged` 的键一定是 `notes` 的子集；不成立时差为负，
        # 取 0 而不是负数，并把「对不上」交给上层的 `notes` 自己说话。
        "notes": _count(d.get("notes")),
        "notes_other": max(0, _count(d.get("notes")) - _nj),
        "judged": _judged,
        "considered": _considered,
        "dataset": row.get("dataset") or "",
        "ran_at": row.get("ran_at").isoformat() if isinstance(row.get("ran_at"), datetime) else row.get("ran_at"),
        "age_hours": None if age is None else round(age, 1),
        "stale": bool(stale),
        "details_ok": bool(d),
        # 归因维（K-15）：这一行的红是新翻出来的、还是本来就有的。
        "red_state": attribution["state"],
        "code_changed": attribution["code_changed"],
        "caveat": attribution["caveat"],
        # 逐项维（K-20）：键本身（截断后的前 CAP 条）、真实项数、差集结果。
        "red_items": items["items"],
        "red_items_total": items["total"],
        "red_items_truncated": items["truncated"],
        "red_items_omitted": items["omitted"],
        "items_state": idiff["state"],
        "new_items": idiff["new"],
        "cleared_items": idiff["cleared"],
    }


def summarize(rows: list[dict], expected=None,
              now: datetime | None = None, stale_hours: float = STALE_HOURS) -> dict:
    """台账行 → `{generated_at, checks[], totals}`。

    `expected`：应当有记录的 `check_id` 集合（页面默认传 `coverage` 的那张班次表）。
    名单里有、台账里没有的，补一行 `status=None` 的「未跑过」——**它不是 0**。

    `rows` 里同一个 `check_id` 可以有多行：最近一行当「这一轮」，第二近的当「上一轮」
    （只给归因维用）。传一行就是 `no_history`，不猜。
    """
    now = now or datetime.now(timezone.utc)
    # 分组键是 **(check_id, dataset)**，不是 check_id（2026-12-13）。依据：K-13 的闸守的是
    # 「一个 check_id 只许一份语料」，而那只在「读侧先改」之后才立得稳（Prometheus 数据
    # 模型：任一 label 值变了就是另一条序列——dataset 就是那个 label）。现在只有一份语料，
    # 分组结果与旧口径逐条相同；等真有第二份，同一 check_id 会出两张卡，「上一行」也只
    # 与同语料的那一行比，红数不会在两次运行之间来回跳。
    groups: dict[tuple[str, str], list[dict]] = {}
    seen_ids: set[str] = set()
    for row in rows:
        cid = row.get("check_id")
        if not cid:
            continue
        seen_ids.add(cid)
        groups.setdefault((cid, str(row.get("dataset") or "")), []).append(row)

    checks = []
    for grp in groups.values():
        grp.sort(key=_order_key, reverse=True)
        checks.append(check_view(grp[0], now=now, stale_hours=stale_hours,
                                 prev=grp[1] if len(grp) > 1 else None))

    for cid in sorted(set(expected or ()) - seen_ids):
        checks.append({
            "check_id": cid, "run_id": None, "status": None, "status_label": _LABEL[None],
            "red": 0, "issues": None, "violations": None, "red_metric": "",
            "yellow": 0, "not_judged": 0, "notes": 0, "not_judged_by_why": {},
            "not_judged_unrecorded": 0, "not_judged_reported": False,
            "not_judged_why_state": {"new": {}, "persisting": {}, "cleared": {}},
            # 没跑过就没有逐格身份：`total` 是 0、清单是空，与「零格没判」同形——
            # 这一行由 `status=None` 自己说明「没跑过」，不靠这一维。
            "not_judged_items": [], "not_judged_items_total": 0,
            "not_judged_items_truncated": False,
            "not_judged_why_conflict": 0, "notes_other": 0,
            "unreadable_fields": 0, "not_judged_why_dirty": 0,
            "judged": 0, "considered": 0, "dataset": "",
            "ran_at": None, "age_hours": None, "stale": False, "details_ok": False,
            "red_state": "no_history", "code_changed": None, "caveat": None,
            # 没跑过就没有逐项信息：这一维 `unwritten`，不是「零项」。
            "red_items": [], "red_items_total": 0, "red_items_truncated": False,
            "red_items_omitted": None, "items_state": "unwritten",
            "new_items": None, "cleared_items": None,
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
        # 分母（A-8）：`totals.not_judged` 是**格子数**，而真正在报这个数的判据只有
        # 值域族那 14 条里的一部分。只给分子，读者会以为「全站只有 3 格没判」。
        # 依据（Prometheus `absent()`）：“returns an empty vector if the vector passed
        # to it has any elements … and a 1-element vector with the value 1 if the vector
        # passed to it has no elements.”——「没有这个序列」与「序列值为 0」必须分开表达，
        # 所以这里数的是「报了这个字段的判据数」，不是「值为 0 的判据数」。
        "not_judged_checks": sum(1 for c in checks if c.get("not_judged_reported")),
        # 有数无桶的那部分（A-2/A-12）：单独加总，页面用「其中 N 格原因未记」显示。
        "not_judged_unrecorded": sum(int(c.get("not_judged_unrecorded") or 0)
                                     for c in checks),
        # 原因码新旧（A-11）：数的是**判据道数**（有任一新码/持续码/清掉码），
        # 与 `items_diffed` 同口径——码在判据之间不通用，跨判据加码数没有意义。
        "not_judged_why_state": {s: sum(1 for c in checks
                                       if (c.get("not_judged_why_state") or {}).get(s))
                                 for s in ("new", "persisting", "cleared")},
        # 原因分桶可以跨判据相加：单位统一成「格子数」（`表:列:判据`）。这与
        # `violations` 那条相反——那边是行/条/项混在一起，相加无意义。
        "not_judged_by_why": {k: sum(int((c.get("not_judged_by_why") or {}).get(k, 0))
                                     for c in checks)
                              for k in sorted({k for c in checks
                                               for k in (c.get("not_judged_by_why") or {})})},
        "notes": sum(int(c["notes"] or 0) for c in checks),
        # 「另外那类留痕」（A-6）：`notes` 减去没判格之后剩下的部分，单独加总，
        # 页面就不必把同一个数说两遍。
        "notes_other": sum(int(c.get("notes_other") or 0) for c in checks),
        # 同格异码的格数（A-4）：这不是红黄，是「写侧的码表没盖住这一格」。
        "not_judged_why_conflict": sum(int(c.get("not_judged_why_conflict") or 0)
                                       for c in checks),
        # 读不懂的形状（B-1/B-3）：加起来仍然是「几个字段 / 几条桶」这两个单位，
        # 不相加、不折算成格子数——它们的意思不同，页面分两处说。
        "unreadable_fields": sum(int(c.get("unreadable_fields") or 0) for c in checks),
        "not_judged_why_dirty": sum(int(c.get("not_judged_why_dirty") or 0)
                                    for c in checks),
        # 违约件数只加**违约族**，并给出参与相加的判据数——单独一个数会让人
        # 以为跨判据可比。K-16 的注释早就写了「其余 check 恒为 0」，
        # 但 `alert_sweep` 的 red 是推送条数，不是 0 也不是件（见模块注释第 4 条）。
        "violations": sum(int(c["violations"] or 0) for c in checks
                          if c.get("violations") is not None),
        "violations_checks": sum(1 for c in checks if c.get("violations") is not None),
        "missing": sum(1 for c in checks if c["status"] is None),
        # 归因维（K-15）：新翻出来的红、持续的红、这轮清掉的红，各数各的。
        # 「可能来自判据改动」单列，因为它不是一个结论，只是一个提醒。
        "new_red": sum(1 for c in checks if c["red_state"] == "new"),
        "persisting_red": sum(1 for c in checks if c["red_state"] == "persisting"),
        "cleared_red": sum(1 for c in checks if c["red_state"] == "cleared"),
        "no_history": sum(1 for c in checks if c["red_state"] == "no_history"),
        "from_check_change": sum(1 for c in checks
                                 if c["caveat"] == "possibly_from_check_change"),
        # 逐项维（K-20）：这里数的是**判据道数**，不是项数——项的单位各不相同
        # （行、键、推送条、漂移项），跨判据相加就是 K-19 第 4 条那个错。
        "items_diffed": sum(1 for c in checks if c["items_state"] == "diffed"),
        "items_with_new": sum(1 for c in checks if c["new_items"]),
        "items_with_cleared": sum(1 for c in checks if c["cleared_items"]),
        "items_unavailable": sum(1 for c in checks if c["items_state"] in
                                 ("unwritten", "cur_omitted", "prev_omitted", "dup_keys")),
        "items_truncated": sum(1 for c in checks if c["items_state"] == "truncated"),
        # 四种「用不了」分开数（K-21a）。它们要动的不是同一个人：
        # `unwritten` 改写侧、`prev_omitted` 等下一轮、`cur_omitted` 改枚举方式、
        # `dup_keys` 换键。合成一个数只够报警，不够分工。
        # 依据（近似，非逐字）：GX `result_format` 的字段表里
        # `partial_unexpected_index_list` 到 SUMMARY 才有、`unexpected_index_list` 只在 COMPLETE——
        # 「这一档没有列表」在它那里是**字段不存在**，而不是另一个值，读侧必须分得开。
        # 四种状态各自对应哪种动作，属本项目的映射，GX 无此分类。
        "items_by_state": {s: sum(1 for c in checks if c["items_state"] == s)
                           for s in red_items.ITEM_STATES},
        "stale_hours": stale_hours,
    }
    return {"generated_at": now.isoformat(), "checks": checks, "totals": totals}


def _order_key(row: dict) -> tuple:
    """排序键 `(ran_at, run_id)`；`ran_at` 读不出来时给最早的时刻（排到最后）。"""
    t = row.get("ran_at")
    if isinstance(t, str):
        try:
            t = datetime.fromisoformat(t.replace("Z", "+00:00"))
        except ValueError:
            t = None
    if t is None:
        t = datetime.min.replace(tzinfo=timezone.utc)
    elif t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (t, int(row.get("run_id") or 0))


def _newer(a: dict, b: dict) -> bool:
    return _order_key(a) > _order_key(b)


def fetch_rows(dsn: str = runlog.RO_DSN, limit: int = 5000,
               per_check: int = 2) -> list[dict]:
    """每个 `check_id` 取最近 `per_check` 行（默认 2：这一行 + 上一行）。

    为什么用窗口函数而不是「取最近 N 行再在 Python 里归约」：后者在判据数量增长后会把
    「上次没红」的记忆挤出去——页面于是把一条老红判成「新红」，正好把 K-15 要防的
    误读自己造出来。`per_check=2` 是归因维的最小需求：多取没用，少取算不出差集。
    `limit` 只兜住「check_id 数量爆炸」这种事故，正常远用不到。
    """
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, check_id, ran_at, duration_ms, status,"
            " red_count, yellow_count, dataset, code_hash, details FROM ("
            "  SELECT *, row_number() OVER (PARTITION BY check_id, coalesce(dataset, '')"
            "    ORDER BY ran_at DESC, run_id DESC) AS rn"
            "  FROM gov_check_run) t"
            " WHERE rn <= %s ORDER BY check_id, rn LIMIT %s",
            (int(per_check), int(limit)),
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


def board(dsn: str = runlog.RO_DSN, now: datetime | None = None,
          stale_hours: float = STALE_HOURS) -> dict:
    """页面用的完整数据：`summarize(fetch_rows(), expected)`。"""
    return summarize(fetch_rows(dsn), expected=expected_checks(), now=now,
                     stale_hours=stale_hours)
