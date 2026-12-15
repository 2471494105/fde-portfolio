"""中控台的事件规划：把「判据跑出来的红」变成「一件一件要人处理的活」。

这个模块不连库，只做判断，理由和 checks.py 一样：能不能叫醒人，是一条规则，
必须能在单测里红一次，而不是写在某个页面的 if 里。

三条克制规则（它们是这个模块存在的全部理由）：
1. 同一批红行**再跑一次不叫**。只有「从绿转红」或「新增了行」才值得推。
2. 变绿不写「已修复」，只写「复跑归零」——修没修好由复跑证明，不由人点按钮证明。
3. 判据静默单独一类：它红的是「没人看」，不是数据。混进数据问题里会让人
   去洗一批本来没错的数据。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable

# 中控台上按判据分组用的短名：客户看得懂的是「这批单子归属不明」，不是 check_id
TITLES = {
    "station_contract": "工单/缺陷无法唯一归属工位",
    "status_policy": "看板状态与流程口径对不上",
    "defect_fields": "缺陷记录字段越界或空批次",
    "alarm_ack": "报警挂着没人接、也没人销",
    "source_schema": "源端表结构与登记对不上",
    "source_values": "源端数值越界或量纲错位",
    "data_contract": "脏数据被挡在主表外、或契约断言不达标",
    # 扫描自己也是一条要被观测的判据：它停了，中控台上的数字就不再代表现在
    "alert_sweep": "事件扫描（中控台自检）",
    # 定期回归（autodiag --from-prompts）。只在标题与静默里用，见 RED_FROM_LEDGER
    "autodiag_patrol": "自动诊断定期回归",
    # `autodiag` 的**结论**事件由 sink 自己写标题（`目标 → 结论`），不走这张表；
    # 但它的**静默**事件（`autodiag:silent`）走，不登记就会露出裸 id。
    # 这个 id 是 TitleOwnerCoverage 的闸抓出来的，不是想到了才补的。
    "autodiag": "自动诊断（按需跑一次根因）",
    # 下面四个原来漏登记，中控台上直接显示英文 id——`#15` 就是活证据：
    # `time_alignment：163 小时没复跑`，客户看不懂这是什么、也不知道该找谁。
    "freshness": "数据新鲜度（表停在旧时点或写进未来）",
    "ref_integrity": "跨表引用对不上（join 不起来）",
    "data_health": "数据健康度（重复、空值、分布异常）",
    "time_alignment": "跨库时间对齐（两边记的不是同一时刻）",
    # 判据在 app/ds/checks.py 里，从未进过巡检与台账；先登记名字，
    # 等它接线时标题不会裸着出现。不登记 owner 是因为还没人认领它。
    "work_order_state_stage_conflict": "工单状态与工序阶段冲突",
}

# 自动诊断写的结论事件前缀。**必须与 `app.autodiag.contract.KEY_PREFIX` 逐字相同**：
# 那个前缀决定 `sink` 往哪写、`source.PICK_SQL` 怎么排除，这个决定级联关闭时关谁。
# 两边漂了不会报错，只会「关了一条不存在的键」——看起来关过，其实没关。
# `tests/test_autodiag.py::CascadePrefixTest` 钉住这两个字符串相等。
AUTODIAG_PREFIX = "autodiag:"

# 诊断结论那一行的 check_id。**必须与 `app.autodiag.contract.SELF_CHECK_ID` 逐字相同**：
# 这是《定时自动诊断》7.1「能关的只有自己」在语句层的第二道锁——
# 只靠 dedup_key 前缀匹配，写错一个字符就会关到别人。
AUTODIAG_CHECK_ID = "autodiag"


def cascade_keys(closes: list[dict], prefix: str = AUTODIAG_PREFIX) -> list[str]:
    """从「这轮要关的事件」里挑出该跟着归档的自动诊断结论键。

    为什么需要这一层：`source.PICK_SQL` 用 `NOT EXISTS(autodiag:<key> 未关)`
    排候选，一条红被诊断过一次后，只要那条结论还 open，它就**永远不会再被挑中**。
    红修好又坏，也没人再看第二眼。所以目标红的关闭必须传导到结论上。

    只对 `:red` 做：`:silent` / `:self_error` 不是诊断对象，没有对应的结论。
    已经带前缀的跳过，否则 `autodiag:xxx:red` 会再套一层变成 `autodiag:autodiag:…`。
    """
    out: list[str] = []
    for c in closes:
        k = c.get("dedup_key") or ""
        if k.endswith(":red") and not k.startswith(prefix):
            out.append(prefix + k)
    return out


def close_targets(key: str) -> list[str]:
    """人手动关一条事件时，除它自己还要跟着关哪些键。

    与 `cascade_keys` 分开而不是让调用方自己拼：巡检关闭走 `plan_transition`
    的 `closes` 列表，人工关闭走 `--close`，两条路径各写一遍就会漏一条——
    而漏的那条正是「人工关掉红、结论还 open、重诊断继续被挡」。
    这里把两条路径的键集合收到一处，测试也只需钉一次。
    """
    return [key] + cascade_keys([{"dedup_key": key}])

# 谁会「从台账推红事件」。与 TITLES 分开：TITLES 只解决「客户怎么念这件事」，
# 而 autodiag_patrol 的事件由 sink 自己写（带 severity 覆盖），再让它走
# plan_transition 就会一式两份。三件事混在一个字典里，早晚会有人加了个标题
# 顺手打开了一条推送通道。
RED_FROM_LEDGER = frozenset({
    "station_contract",
    "status_policy",
    "defect_fields",
    "alarm_ack",
    "source_schema",
    "source_values",
    "data_contract",
    "alert_sweep",  # 循环里另有 skip，见 raise_alerts.plan
})

# 每道判据的默认责任方（与登记表 owner 一致，缺省写「待指派」而不是编一个人）
OWNERS = {
    "station_contract": "产线计划员",
    "status_policy": "车间主管",
    "defect_fields": "质量工程师",
    "alarm_ack": "值班人",
    "source_values": "质量工程师",
    "source_schema": "数据管理员",
    "data_contract": "数据管理员",
    "alert_sweep": "值班人",
    "autodiag_patrol": "值班人",
    # 静默事件的责任人是「该去把它跑起来的人」，不是「自动诊断自己」——
    # 结论事件的 owner 由 sink 写成 SELF_OWNER，两条事件写的是两件事。
    "autodiag": "值班人",
    # 与 TITLES 同批补的：漏登记的判据，owner 会落到「待指派」，
    # 页面上看起来像"没人管"，实际只是没人登记（`#15` 就是这样）。
    "freshness": "数据管理员",
    "ref_integrity": "数据管理员",
    "data_health": "数据管理员",
    "time_alignment": "数据管理员",
}

SILENT_HOURS = 24

# 连续几轮「外发失败」才报。**2 这个数不是拍的**：
#
# 依据：Alertmanager 官方 mixin 的 `AlertmanagerFailedToSendAlerts` 是
# `rate(notifications_failed_total) / rate(notifications_total) > 0.01` **且 `for: 5m`**
# （monitoring.mixins.dev/alertmanager）；集群级再加一条 `min by (job, integration) > 0.01`。
# 它按分钟级指标持续评估，本项目是 30 分钟一批，取 2 轮 = 60 分钟，已比它宽 12 倍。
#
# 为什么不是 1：单轮 fail 可能只是一次 8 秒 urlopen 超时，`needs_redelivery` 下一轮会补推
# ——瞬时抖动交给重试，只有抖动变成常态才值得把人叫醒。这正是第六刀立的规矩。
#
# 失效条件：扫描频率改动（cron 从 30 分钟改成 5 分钟）时必须重算这个轮数，
# 否则 2 轮只有 10 分钟，比大厂还敏感，会把抖动当故障报。
DELIVERY_MIN_RUNS = 2
DELIVERY_KEY = "alert_sweep:delivery"
# 漏登记班次的判据汇总成一条：它是配置层的完整性问题，不是某个判据的运行问题。
# 键不带判据名，因为它可能同时装着好几个 id。
UNREGISTERED_KEY = "coverage:unregistered"

# 标题里的量词。判据的红不是都用「行」数：契约是「失败断言 + 隔离区行」的件数，
# 值域是「越界列」数。写成「行」会在客户面前立刻被抓住——数字对不上口径。
UNITS = {
    "data_contract": "件",
    "source_values": "列",
    "status_policy": "条",
    "alarm_ack": "条",
    # 这三个的量词由各自的 red_count 口径定，不是估的：
    # freshness 的 dataset 写的就是「表级新鲜度（N 张表）」；
    # time_alignment 的红是「对不上的测量项」；data_health 是 `len(issues)`。
    "freshness": "表",
    "time_alignment": "项",
    "data_health": "项",
}

# 类别登记表是「客户怎么讲这件事」的唯一来源：事件里带过去，页面不再自己拼名字
try:  # app.ds.alerts / 直接跑脚本两种入口
    from .issues import category_for, is_external
    from .runlog import issue_count
except ImportError:  # pragma: no cover
    from app.ds.issues import category_for, is_external
    from app.ds.runlog import issue_count


def issue_fields(check_id: str) -> dict:
    """把类别信息塞进 detail：页面只读，不重算。没登记就留空，不编一个类别。"""
    c = category_for(check_id)
    if not c:
        return {}
    return {
        "issue": c["issue_id"],
        "issue_short": c["short"],
        "issue_name": c["name"],
        "first_step": c["first_step"],
    }


def diff_ids(prev: Iterable[Any] | None, cur: Iterable[Any] | None) -> dict[str, list[str]]:
    """按编号比集合，不比条数：5 对 5 可能是一换一，那种「没变化」是假绿。"""
    p = {str(x) for x in (prev or [])}
    c = {str(x) for x in (cur or [])}
    return {
        "new": sorted(c - p, key=lambda s: (len(s), s)),
        "gone": sorted(p - c, key=lambda s: (len(s), s)),
        "same": sorted(p & c, key=lambda s: (len(s), s)),
    }


def _title(check_id: str, n: int, delta: int | None = None,
           downgraded: bool = False) -> str:
    base = TITLES.get(check_id, check_id)
    unit = UNITS.get(check_id, "行")
    if delta is None:
        head = f"{base}：{n} {unit}"
    else:
        head = f"{base}：{n} {unit}（新增 {delta}）"
    # 降档单独标出来。否则标题从「5 行」变成「3 行」看着只是少了两行，
    # 而实际是这条判据从「拒跑」退到了「只提醒」——严重度换了一档。
    return f"{head}（档位下调：红→黄）" if downgraded else head


def plan_transition(
    check_id: str,
    prev: dict | None,
    cur: dict | None,
    *,
    owner: str | None = None,
) -> dict[str, list[dict]]:
    """对比同一道判据的相邻两次运行，产出「要开的事件」和「要关的事件」。

    **它关的只有 `:red` 和 `:self_error`。`:silent` 的关闭不在这里**（2026-12-11 挪走）：
    这里一个判据一个判据地看，看不见别的判据跑没跑，而「这道判据在跑」正是
    `silent_events` 里 `0 <= hours < threshold` 那行的定义。职责留在两处的结果是
    调用方两个 `continue` 把 `:silent` 的关闭一起跳掉了（`#12` 挂了 12 天）。

    prev / cur 形状：{"run_id": int, "ran_at": str|datetime, "status": str,
                      "red_count": int, "ids": [..]}
    prev 为 None 表示首次运行：有红就是新事件，但要标 first=true，
    页面上显示「首发」，避免把库里本来就有的老问题说成「今天新增」。
    """
    owner = owner or OWNERS.get(check_id) or "待指派"
    events: list[dict] = []
    closes: list[dict] = []

    cur = cur or {}
    # 「件数」= 红 + 黄（K-16 之后两色分列）。只读 `red_count` 会把「只有黄」的一轮
    # 读成零问题，于是 `warn` 那一档永远不出事件——那是「黄不算问题」的老毛病换了个位置。
    cur_n = issue_count(cur)
    prev_n = issue_count(prev) if prev else 0
    cur_ids = cur.get("ids")
    prev_ids = prev.get("ids") if prev else None
    # 两边都有行编号才比得出来。历史台账可能只存条数（T22 之前），
    # 那种情况不许假装「新增 0」——它只是没得比。
    comparable = cur_ids is not None and prev_ids is not None
    d = diff_ids(prev_ids, cur_ids) if comparable else {"new": [], "gone": [], "same": []}
    first = prev is None or not comparable

    key_red = f"{check_id}:red"

    if cur.get("status") == "error":
        events.append(
            {
                "dedup_key": f"{check_id}:self_error",
                "check_id": check_id,
                "kind": "check_red",
                "severity": "amber",
                "title": f"{TITLES.get(check_id, check_id)}：判据自己跑挂了",
                "detail": {"run_id": cur.get("run_id"), "error": cur.get("error") or "",
                           **issue_fields(check_id)},
                "owner": owner,
                "notify": True,
            }
        )
        return {"events": events, "closes": closes}

    if (cur.get("status") or "").lower() == "skipped":
        # 「没判成」不是「归零」（K-14，2026-12-12）。这一轮一条结论都没下：既不能报红，
        # 更**不能关掉上一轮的红**——关它等于宣布「问题没了」，而我们这一轮根本没看。
        # 形状与 error 那支一致（只开自己的事件、`:red` 原样挂着），差别只在措辞：
        # error 是「它崩了」，skipped 是「它跑完了，但只有『我没判』的登记」。
        # 判据：Soda 把「判据自己没跑成」记 error 而不叫 warn；DataHub 用 INIT /
        # INSUFFICIENT_DATA 表示「尚未求值」，同样不落到 SUCCESS。
        d = cur.get("details") or {}
        events.append(
            {
                "dedup_key": f"{check_id}:skipped",
                "check_id": check_id,
                "kind": "check_red",
                "severity": "amber",
                "title": f"{TITLES.get(check_id, check_id)}：这一轮没判成"
                         f"（{d.get('not_judged') or 0} 项只有「我没判」的登记）",
                "detail": {"run_id": cur.get("run_id"),
                           "notes": d.get("notes") or [],
                           "judged": d.get("judged"),
                           "considered": d.get("considered"),
                           **issue_fields(check_id)},
                "owner": owner,
                "notify": True,
            }
        )
        # 它这一轮确实跑通了，所以自己的 `:self_error` 要关（与常规路径同一口径）。
        if cur.get("status"):
            closes.append({"dedup_key": f"{check_id}:self_error",
                           "reason": "判据已恢复正常运行"})
        return {"events": events, "closes": closes}

    if cur_n > 0:
        grew = cur_n > prev_n or bool(d["new"])
        # 判据自己判「黄」时（warn：有越界但没到拒跑），事件也必须是黄：
        # 把黄写成红，客户第一次看到就会问「你不是说这只是提醒吗」。
        sev = "amber" if cur.get("status") == "warn" else "red"
        # 档位下调也算一次变化：fail→warn 是「这条判据从拒跑退到只提醒」，
        # 只靠条数看会漏——red 5 行 → warn 3 行时 3 < 5、new 也空，
        # `grew=False`，于是「变好了」这件事永远不通知（`谁在看着闸` 的欠账）。
        # 只在真降档的那一次为 True：靠 prev/cur 的 status 比，不比条数，
        # 所以下一轮 warn→warn 不会重复推（防抖）。
        prev_sev = "amber" if (prev or {}).get("status") == "warn" else "red"
        downgraded = bool(prev) and prev_sev == "red" and sev == "amber"
        event = {
            "dedup_key": key_red,
            "check_id": check_id,
            "kind": "check_red",
            "severity": sev,
            "title": _title(check_id, cur_n, len(d["new"]) if comparable else None,
                            downgraded=downgraded),
            "detail": {
                "run_id": cur.get("run_id"),
                "red_count": cur_n,
                "first": first,
                "baseline": not comparable,
                "new_ids": d["new"],
                "gone_ids": d["gone"],
                "same_count": len(d["same"]),
                # 档位从哪来、降到哪去：标题只说结论，字段留证据
                "severity_from": prev_sev if prev else None,
                "downgraded": downgraded,
                **issue_fields(check_id),
            },
            "owner": owner,
            "notify": bool(first or grew or downgraded),
        }
        events.append(event)
    else:
        if prev_n > 0:
            closes.append({"dedup_key": key_red, "reason": "复跑归零（0 行违约，未经人工声明）"})

    # `:skipped` 也要有人关，否则一次触发就永久挂着——和 `:self_error` 同一个坑
    # （那条曾经挂了很久）。这一轮落到了 ok/warn/fail，说明它又开始说话了，就关。
    # 命中 0 行无害（`scripts/raise_alerts.py` 里是
    # `UPDATE gov_alert ... WHERE dedup_key = %s AND state <> 'closed'`，没匹配到就是没匹配到）。
    if cur.get("status"):
        closes.append({"dedup_key": f"{check_id}:skipped", "reason": "这一轮有结论了"})

    # 走到这里说明这一轮**它正常跑完了，而且下了结论**（`error` 与 `skipped` 上面已 return）。
    # 若上一轮崩过，`:self_error` 必须在这里关掉：原先**没有任何地方关它**——
    # error 那一支只产事件，非 error 分支只关 `:red` / `:silent`。于是它一次触发就
    # 永久挂着，「修好了」显示成「还在崩」。那是**假红**：事件与实况脱节，
    # 和「关掉=修好」同源，只是方向相反。
    # 顺序放在最后是故意的：先关问题（`:red` / `:silent`），再关它自己的故障，
    # 阅读「这一轮关了什么」时按因果顺序看。`cur.get('status')` 为空（没有本轮记录）
    # 时不关——没有本轮结果，就没有「它跑通了」的证据。
    if cur.get("status"):
        closes.append({"dedup_key": f"{check_id}:self_error",
                       "reason": "判据已恢复正常运行"})
    return {"events": events, "closes": closes}


def silent_events(
    last_runs: dict[str, dict],
    now: datetime,
    *,
    expected: Iterable[str] | None = None,
    threshold_hours: int = SILENT_HOURS,
    owners: dict[str, str] | None = None,
    scheduled: Iterable[str] | None = None,
    on_demand: Iterable[str] | None = None,
    unmanned: Iterable[str] | None = None,
    external: Iterable[str] | None = None,
) -> dict:
    """超过阈值没跑的判据：一类单独的事件。没登记过运行记录的判据也算静默。

    **返回 `{"events": [...], "closes": [...]}`，不是事件清单**（2026-12-11 改）。
    `:silent` 的关闭从 `plan_transition` 挪到这里，因为只有这里知道「这道判据在跑」
    ——那件事的定义就是下面那行 `0 <= hours < threshold`。`plan_transition` 一个
    判据一个判据地看，它看不见别的判据跑没跑，于是「谁来关 `:silent`」只能散在
    调用方的循环里，而那个循环有两处 `continue`（`alert_sweep` 自指的 `:red`、
    外部自检），两处都把 `:silent` 的关闭一起跳掉了。
    代价是 `#12 alert_sweep:silent` 挂了 12 天：判据每小时都在跑，页面说它没跑，
    `seen_count` 冻在 1。**假红与假绿同源——事件和实况脱了节。**

    `scheduled` / `on_demand` / `unmanned` / `external` 来自 `app.ds.coverage`，
    把静默拆成几句话——这是几件不同的事，压成一句就会让人一直等：

    | 类别 | 标题 | 会不会自己变绿 |
    |---|---|---|
    | 有班次 | `X：26 小时没复跑` | 会，下一轮就跑 |
    | 有班次但在外部任务里 | `X：班次在外部任务里，26 小时没有记录` | 会，外部任务下一次就跑 |
    | 按需触发 | 不报 | 不适用 |
    | 没有班次 | `X：不在巡检清单里，没有任务会跑它` | **永远不会** |

    `#15 time_alignment` 挂在页面上 163 小时，就是被写成了第一句。
    几个参数都传 None 时保持老行为：「不知道有没有班次」不许写成「没班次」。
    """
    expected = list(TITLES) if expected is None else list(expected)
    owners = owners or OWNERS
    sched: set[str] | None = None if scheduled is None else set(scheduled)
    demand: set[str] = set(on_demand or ())
    unman: set[str] = set(unmanned or ())
    ext: set[str] = set(external or ())
    out: list[dict] = []
    closes: list[dict] = []
    unregistered: list[str] = []

    def _mode_of(check_id: str) -> str | None:
        """五态：scheduled / external / on_demand / unmanned / unregistered；None = 没给清单。

        `unmanned` 与 `unregistered` 必须分开，虽然它们「都没人跑」：
          - `unmanned` 是**登记过**的「设计上没有班次」（`coverage.UNMANNED_REASONS`），
            报静默是错的说法，不报；
          - `unregistered` 是**谁都没登记**——新判据忘了进清单、id 拼错、库重建后清单没更新。
            这一档必须报，否则就是 N-12 换了个入口：停了没人知道。

        `external` 与 `scheduled` 行为一样（判静默、刚跑过就关），只差文案：
        「班次在别的计划任务里」和「班次在巡检链里」对值班人是两句不同的话
        ——前者他要去查那个任务，后者查巡检。
        """
        if sched is None:
            return None
        if check_id in ext:
            return "external"
        if check_id in demand:
            return "on_demand"
        if check_id in unman:
            return "unmanned"
        if check_id in sched:
            return "scheduled"
        return "unregistered"

    for check_id in expected:
        last = last_runs.get(check_id)
        if last is None:
            hours = None
        else:
            ran_at = last.get("ran_at")
            if isinstance(ran_at, str):
                ran_at = datetime.fromisoformat(ran_at.replace(" ", "T", 1))
            hours = (now - ran_at).total_seconds() / 3600.0 if ran_at else None
        mode = _mode_of(check_id)

        # 只把「0 ≤ hours < 阈值」当刚跑过。负数（记录时间在未来）不能一并跳过：
        # `hours < threshold` 对负数是成立的，于是时钟漂移或跨库时区错会让这条判据
        # 的静默告警**永久闭嘴**——正是「停了没人知道」那一坑换了个入口。
        # 这不是假想分支：`time_alignment` 这条判据本身就是为「两边记的不是同一时刻」立的。
        # 失效条件：`now` 改成按库时间取（不再用进程时钟）时，这条可以降级成断言。
        #
        # 这一轮它跑过——「判据在跑」这条事实本身就是关闭证据，不必再等人点。
        # 但前提是它**该跑**：`unmanned` 的判据手工跑一次不代表静默解除，它本来就没有静默可言。
        if mode != "unmanned" and hours is not None and 0 <= hours < threshold_hours:
            # 挪到这里之前，这句话是 `continue`：既不出事件、也不关旧事件，于是
            # 一条真红恢复之后没人关，永远挂在页面上。
            closes.append({"dedup_key": f"{check_id}:silent",
                           "reason": f"判据在跑（{hours:.1f} 小时前刚跑过）"})
            continue

        # 按需触发：没有排班，「N 小时没复跑」这句话对它不成立（下一轮不会来）；
        # 但它也**不是漏登记**——所以既不出事件，也不进 unregistered 汇总。
        # 2026-12-11 之前这是死路径：`raise_alerts` 的 expected 从不含这两个 id，
        # 这条分支一行都没执行过。现在 expected 把它们并进来，这句话才真的会跑。
        if mode == "on_demand":
            continue

        # 登记为「设计上没有班次」：不报。「N 小时没复跑」对它不成立——那句话预设了它该跑。
        # **也不自动关旧事件**：`#15` 那条要人关一次，理由写清是口径变更而非修好了；
        # 否则改一次名单就能静默抹掉一页历史，那正是「关掉=修好」。
        if mode == "unmanned":
            continue

        # 谁都没登记（新判据忘了进清单、id 拼错、库重建后名单没更新）：不能落进「没班次」
        # 那一档里安静掉。交给上层汇总成一条，别按判据一条一条报。
        if mode == "unregistered":
            unregistered.append(check_id)
            continue

        base = TITLES.get(check_id, check_id)
        if hours is None:
            title = f"{base}：从没跑过"
        elif hours < 0:
            title = f"{base}：上次运行记录在未来（早了 {-hours:.0f} 小时），时钟或时区不对"
        elif mode == "external":
            # 「没复跑」会让人去查巡检；它的班次在别的任务里，得说清去哪儿看。
            # 不写「每日」：`data_health` 是每天，`autodiag_patrol`（开关打开时）
            # 是每小时——同一句话对着两种频率说，就会有一半是错的。
            title = f"{base}：班次在外部任务里，已 {hours:.0f} 小时没有记录"
        else:
            title = f"{base}：{hours:.0f} 小时没复跑"
        detail = {"hours": None if hours is None else round(hours, 1), "threshold": threshold_hours,
                  # 有没有班次：None 表示调用方没给清单，不是「没有」
                  "scheduled": None if sched is None else check_id in sched,
                  # 五选一：scheduled / external / on_demand / unmanned / unregistered；None = 不知道
                  "schedule_mode": mode}
        if hours is not None and hours < 0:
            # 负数留在 hours 里会让人误读成「提前跑了」；单列一项说清是时钟问题
            detail["clockskew_hours"] = round(-hours, 1)
        # 静默不是数据问题，类别固定归「判据没人复跑」，别混进数据类
        detail.update(issue_fields("alert_sweep"))
        out.append(
            {
                "dedup_key": f"{check_id}:silent",
                "check_id": check_id,
                "kind": "check_silent",
                "severity": "amber",
                "title": title,
                "detail": detail,
                "owner": owners.get(check_id) or "待指派",
                "notify": True,
            }
        )
    return {"events": out, "closes": closes, "unregistered": unregistered}


def unregistered_event(check_ids: list[str], *, owner: str | None = None) -> dict:
    """「谁都没登记班次」汇总成一条，不按判据一条一条报。

    与 `:silent` 分开的理由：`unmanned` 是登记过的「设计上没班次」，`unregistered` 是
    **漏登记**——新判据忘了进 `coverage`、id 拼错、库重建后名单没更新。后者必须报，
    否则就是 N-12 换个入口：停了没人知道。

    为什么汇总成一条而不是每条判据一条：它是**配置层的完整性**问题，一次修完
    （把 id 补进清单）就整条消失；按判据拆开会让页面在「漏了 5 个 id」时出现 5 条
    长得很像的事件，人只会挑一条看。
    """
    owner = owner or OWNERS.get("alert_sweep") or "值班人"
    ids = sorted(check_ids)
    return {
        "dedup_key": UNREGISTERED_KEY,
        "check_id": "alert_sweep",
        "kind": "check_silent",
        "severity": "amber",
        "title": f"{len(ids)} 条判据没有登记班次：{', '.join(ids)}",
        "detail": {
            "unregistered": ids,
            "hint": "补进 app/ds/coverage.py 的 SCHEDULED / ON_DEMAND / UNMANNED 之一",
            **issue_fields("alert_sweep"),
        },
        "owner": owner,
        "notify": True,
    }


def delivery_events(rows: list[dict], *, owner: str | None = None) -> dict:
    """中控台自己发不出消息：连续 `DELIVERY_MIN_RUNS` 轮 `status='fail'` 才报。

    **为什么需要这一支**：`alert_sweep` 的台账里 `status='fail'` 表示「这一轮有事件没送到
    人手上」，但 `plan()` 对这个 check_id 整条 `continue`（它的 `red_count` 是推送数、
    不是违约行），而 `:self_error` 扫描只认 `status='error'`。于是 `fail` 落在台账里、
    事件流里一条都没有——webhook 配错或 token 过期时，所有告警推不出去，页面上风平浪静。
    这是「关掉=修好」的镜像：**通知管道自己坏了，没人知道。**

    大厂把这件事做成标准配置：`AlertmanagerFailedToSendAlerts`（warning）报单实例发不出，
    `AlertmanagerClusterFailedToSendAlerts`（critical）报整簇发不出——**链路两端各一条**，
    因为它要区分「还有备份」和「没有备份」。本项目单实例，「还有备份」这一档不存在，
    所以只留一条；「这一轮没送出去」交给 `needs_redelivery`（不叫人），
    「连续几轮都没送出去」才是这一条。

    `rows` 按时间倒序（`rows[0]` 最新，来自 `LATEST_TWO_SQL`）。返回 `{"events","closes"}`。
    """
    owner = owner or OWNERS.get("alert_sweep") or "值班人"
    if not rows:
        return {"events": [], "closes": []}

    cur = rows[0]
    status = (cur.get("status") or "").lower()
    if status == "ok":
        # 外发恢复了。哪怕之前没报过，这条 close 也只是命中 0 行，无害。
        return {"events": [],
                "closes": [{"dedup_key": DELIVERY_KEY, "reason": "外发已恢复（最近一轮 ok）"}]}
    if status != "fail":
        return {"events": [], "closes": []}

    recent = [(r.get("status") or "").lower() for r in rows[:DELIVERY_MIN_RUNS]]
    if len(recent) < DELIVERY_MIN_RUNS or any(s != "fail" for s in recent):
        # 只有一轮 fail（首次失败，或上一轮还是 ok）：交给补推，不叫人。
        return {"events": [], "closes": []}

    d = cur.get("details") or {}
    return {
        "events": [{
            "dedup_key": DELIVERY_KEY,
            "check_id": "alert_sweep",
            "kind": "check_red",
            "severity": "amber",
            "title": f"中控台连续 {DELIVERY_MIN_RUNS} 轮没把事件发出去"
                     f"（通道 {d.get('channel') or '未知'}）",
            "detail": {
                "runs_failed": DELIVERY_MIN_RUNS,
                "last_ran_at": cur.get("ran_at"),
                "channel": d.get("channel"),
                "error": d.get("error"),
                **issue_fields("alert_sweep"),
            },
            "owner": owner,
            "notify": True,
        }],
        "closes": [],
    }


def overdue_events(
    orders: list[dict],
    today: date,
    *,
    owners: dict[str, str] | None = None,
    previous: Iterable[str] = (),
) -> dict:
    """整改单逾期：单子到期但没关，是「有人接了活但没干完」，与数据红分开。

    **返回 `{"events", "closes"}`**（2026-12-11）。原先它只 `return out`，没有任何
    关闭路径，于是单子一旦结案，那条红就永远挂在页面上——`RM-20261126-01/02`
    现在都逾期 8 天是对的，但结案那天就会变成下一具僵尸（与 `#12` 同一种坏法）。

    四种关闭理由分开写，因为它们不是同一件事，写混了就等于不说：
      - 结案（`state` 是 `closed`/`done`）：活干完了
      - 到期日在未来：还在干，只是当下不逾期
      - 到期日没填：判不了逾期，先关，不要挂一条自己都说不清的红
      - 从台账消失：`orders` 里根本没有它，只能拿「上一轮开着的集合」减去
        「这一轮该开的集合」算出来。少了这一支，删单就等于让红永久失联。

    `previous` 由调用方从 `gov_alert` 读（`kind='order_overdue'` 且未关的那些）。
    为了保持纯函数，这里不自己去查库。
    """
    owners = owners or {}
    out: list[dict] = []
    closes: list[dict] = []
    still_open: set[str] = set()
    closed_here: set[str] = set()
    for o in orders:
        rm_no = o.get("rm_no")
        key = f"{rm_no}:overdue"
        if (o.get("state") or "") in ("closed", "done"):
            closes.append({"dedup_key": key, "reason": f"整改单 {rm_no} 已结案"})
            closed_here.add(key)
            continue
        due = o.get("due_on")
        if isinstance(due, str):
            due = date.fromisoformat(due)
        if not due:
            closes.append({"dedup_key": key, "reason": f"整改单 {rm_no} 没有到期日，判不了是否逾期"})
            closed_here.add(key)
            continue
        if due >= today:
            closes.append({"dedup_key": key,
                           "reason": f"整改单 {rm_no} 到期日 {due.isoformat()} 还没到，当前不逾期"})
            closed_here.add(key)
            continue
        still_open.add(key)
        out.append(
            {
                "dedup_key": key,
                "check_id": "remediation",
                "kind": "order_overdue",
                "severity": "red",
                "title": f"整改单 {rm_no} 逾期 {(today - due).days} 天未关",
                "detail": {
                    "rm_no": rm_no,
                    "due_on": due.isoformat(),
                    "violation_count": o.get("violation_count"),
                    "table": o.get("table_name"),
                    "field": o.get("field_name"),
                    **issue_fields("remediation"),
                },
                "owner": o.get("owner") or owners.get("remediation") or "待指派",
                "notify": True,
            }
        )
    for key in previous:
        if key in still_open or key in closed_here:
            continue
        closes.append({"dedup_key": key,
                       "reason": "整改单已从台账消失（gov_remediation_order 里没有这一行）"})
    return {"events": out, "closes": closes}


def summarize(rows: list[dict]) -> dict:
    """页面顶部那行数字：未处理多少、其中红多少、有没有人认领。"""
    open_rows = [r for r in rows if (r.get("state") or "open") != "closed"]
    return {
        "open": len(open_rows),
        "red": sum(1 for r in open_rows if r.get("severity") == "red"),
        "amber": sum(1 for r in open_rows if r.get("severity") == "amber"),
        "acked": sum(1 for r in open_rows if r.get("state") == "acked"),
    }
