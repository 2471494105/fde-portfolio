"""巡检覆盖清单：哪些判据「有班次」。

静默事件原来只说「多久没跑」。可选不是「多久没跑」，这三句话底下压着四件事：

| 实际 | 事件看起来 | 会不会自己变绿 |
|---|---|---|
| 在清单里，这一轮还没轮到 | `X：26 小时没复跑` | 会，下一轮就跑 |
| 有班次，但在外部计划任务里 | `X：外部任务每日跑，26 小时没有记录` | 会，外部任务下一次就跑 |
| 不在清单里，没有任何任务跑它 | `X：163 小时没复跑` | **永远不会** |
| 从没跑过（新上线、台账被清） | `X：从没跑过` | 看有没有班次 |
| 按需触发（没有排班） | 不报 | 不适用 |

第三种与第一、二种的分界见 `raise_alerts.plan` 的注释：
只对「已经跑过的判据」查静默，从没跑过的属于上线问题。

第二种是真事：`time_alignment`（`check_schema.py` 的子命令，要连两个库）
不在 `scripts/patrol.py` 的 CHECKS 里，12-05 之后没再跑过，`gov_alert #15` 挂了
163 小时、标题还是英文 id、责任人「待指派」。人看到「163 小时没复跑」会以为
等到下一轮就好，而下一轮不会来——它不是迟到了，是**没有班次**。

`data_health` 原来也在这张表里，理由是「发布前的一次性检查、没有接进巡检」。
2026-12-11 查出那句话是假的：Windows 计划任务 `fde_diagnosis_data_health` **每天
09:00 触发**（台账 22 行，实际时刻集中在 10:36–11:58）。它有班次，只是班次不在
CHECKS 里——那是 `EXTERNAL_SCHEDULED` 该回答的问题，不是「没有班次」。
归错档的代价是静默检测主动跳过它，它停了没人知道。

顺带记一笔：我第一版理由写的是「每日 **11:12** 跑」——把**补跑时刻当成了定时刻**。
任务带 `StartWhenAvailable`（Microsoft 原文：「Indicates that Task Scheduler can
start the task at any time after its scheduled time has passed」），09:00 没开机就
在开机后补跑，所以台账里几乎没有 09:0x 的行。一句理由要能解释「为什么最近一次是
11:12」，否则下一个人会以为任务被改过。

所以这张表把「有班次」显式写下来，静默事件按它分两种说法。
`data_contract+source_values` 是一个脚本产两个 check_id，展开成两个；
`alert_sweep` 不在 CHECKS 里，但巡检的最后一步就是跑它（`patrol.py` 的
`run_one("raise_alerts.py", ...)`），所以它也有班次。

**不 import `scripts/patrol.py`**：`app/ds` 是纯函数层，不能反向依赖脚本
（`app/autodiag` 是叶子，ds 依赖它已经要小心，再反向成环更难查）。
两边一致靠 `tests/test_alerts.py::PatrolCoverageTest` 逐条比 CHECKS 展开后的集合——
漂了会红，不会静默对不上。

失效条件：这份表只在「巡检由同一套计划任务驱动」时成立。
如果以后 `time_alignment` / `data_health` 被接进 CHECKS，**必须同时改这里**，
否则它们会被一直报成「没有任务会跑它」——那是另一种假红。
"""

from __future__ import annotations

# 与 `scripts/patrol.py::CHECKS` 展开后的 check_id 逐字相同（含 `+` 拆分与 alert_sweep）
SCHEDULED_CHECK_IDS = frozenset({
    "station_contract",
    "status_policy",
    "defect_fields",
    "data_contract",
    "source_values",
    "alarm_ack",
    "source_schema",
    "freshness",
    "ref_integrity",
    # 巡检的最后一步：跑 raise_alerts 自己。它写 alert_sweep 那行台账。
    "alert_sweep",
})

# 按需触发：没有固定班次，也不进静默题面。
# 与「没班次」**必须分开说**：
#   - 这两个不是坏了，是本来就没排班（用户明确要求不自动跑）；
#   - 报成「没有任务会跑它」会让人以为"本该有个任务、没启动"，去查定时器。
# `autodiag_patrol` 设计上按 1 小时时间槽轮转，但调度没接；
# `autodiag` 只在哨兵真跑与人手动触发时出现。
#
# 2026-12-11：这一档以前是**死路径**——`raise_alerts.plan` 的 expected 从来不含这
# 两个 id，于是 `_mode_of` 返回 on_demand 的分支、`silent_events` 里那句
# 「按需触发，没有定时任务」的文案，一行都不会执行。看起来在考虑，实际永不触发。
# 现在 expected 显式把它们并进来、分支里直接跳过（认识它、但不报），
# 于是「以后有人想把 autodiag 纳入监测」那天不会突然冒出一条 amber。
ON_DEMAND_CHECK_IDS = frozenset({"autodiag", "autodiag_patrol"})

# 设计上**没有班次**的判据：能手工跑，但没有任何调度入口。
#
# 为什么要单列一张表，而不是让它们落进「没人跑」那一档去报静默：
# 「N 小时没复跑」这句话预设了「它该跑」，于是人看到会以为等下一轮就好。
# 对它没有意义，因为下一轮不会来——`#15 time_alignment:silent` 就是这么挂了 171 小时，
# `seen_count` 每轮加一，看起来像问题在恶化，实际是**这个问题本身不成立**。
#
# 一手对照：Prometheus 里「一条规则但不属于任何 rule group」在语法上不可表示——
# 「Recording and alerting rules exist in a rule group. Rules within a group are run
# sequentially at a regular interval」，`<rule>` 自己没有 interval 字段，
# 只有 `<rule_group>` 有（`default = global.evaluation_interval`）。
# 也就是「没有班次的判据」在那个模型里根本写不出来；我这边允许它存在，
# 就必须显式把它登记下来，否则「该不该报静默」这件事没有答案。
#   https://prometheus.io/docs/prometheus/latest/configuration/recording_rules/
#
# **进这张表等于关掉一条监测**，所以每条必须写理由（静态闸要求 ≥ 20 字）。
# 反过来的风险写在明处：把一条真该跑的判据标进来，就变成「关掉=修好」，
# 而这条防线在人手里，闸拦不住。
UNMANNED_REASONS = {
    "time_alignment": "跨库时间对齐要连两个库，还要先定「两边记的是不是同一时刻」的业务口径；"
                      "口径没定之前排班，只会产出一个没人看得懂的绿。",
}
UNMANNED_CHECK_IDS = frozenset(UNMANNED_REASONS)

# 有班次，但班次**不在 `patrol.py` 的 CHECKS 里**——由系统外的计划任务驱动。
#
# 为什么必须单列、不能塞进 UNMANNED（这是 2026-12-11 修的一处真静默失效）：
# `unmanned` 的语义是「没有任何调度入口」，静默检测据此**跳过**它。而这几条有调度、
# 停了就是事故，只是停的地方不在本系统里。塞进 unmanned 等于「关掉一条监测」，
# 而且理由写得越像那么回事，越没人复查：
#   `data_health` 原来的理由写「发布前的一次性检查……没有接进巡检」，
#   而 Windows 计划任务 `fde_diagnosis_data_health` 每天 **09:00** 在跑
#   （`gov_check_run` 里 22 行）。那句理由是真的假话。
#   我第一版补救又写错一次：「每日 11:12 跑」——11:12 是**补跑时刻**。
#   任务带 `StartWhenAvailable`，09:00 没开机就在开机后补跑，所以台账里
#   22 行集中在 10:36–11:58（另有 15:21、01:19），**一行 09:0x 都没有**。
#   一手原文：`-StartWhenAvailable`「Indicates that Task Scheduler can start the
#   task at any time after its scheduled time has passed.」
#   https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset
#   ——这是 N-23「取样一次当规律」的同一个病：观察一次运行时刻，就把它写成了规律。
#
# 一手对照 Prometheus 的 `absent()`：
#   「returns an empty vector if the vector passed to it has any elements ... and a
#    1-element vector with the value 1 if the vector passed to it has no elements.
#    This is useful for alerting on when no time series exist for a given metric name
#    and label combination.」
# 也就是「该有数据的目标，要查它有没有数据」。把一个在 scrape 名单外、但实际有 job
# 在跑的 target 标成「不存在」，`absent()` 就永远看不见它。
#   https://prometheus.io/docs/prometheus/latest/querying/functions/
#
# 与 SCHEDULED 的区别只在**文案和粒度**：都判静默、都会因「刚跑过」自动关。
EXTERNAL_SCHEDULED_REASONS = {
    "data_health": "由 Windows 计划任务 fde_diagnosis_data_health 每日 09:00 触发，"
                   "跑 scripts/health_daily.ps1；该任务带 StartWhenAvailable，"
                   "开机晚了会在之后补跑（台账时刻集中在 10:36–11:58，也有 15:21、01:19），"
                   "所以「最近一次几点跑」不等于「每天几点跑」。"
                   "不在 patrol.py 的 CHECKS 里，按日粒度判静默。",
}
EXTERNAL_SCHEDULED_CHECK_IDS = frozenset(EXTERNAL_SCHEDULED_REASONS)

# 跑闸台账：`scripts/run_gates.py --ledger` 每跑一道闸写一行，`check_id` 形如
# `gate_<脚本名>`（如 `gate_check_readme_numbers`、`gate_check_schema`）。
#
# 为什么**按前缀认、不逐条登记**：闸会加（P3 收口后仍有新闸，P4 还会给门籍加 `prove`），
# 逐条登记就是把「新加闸忘了登记」这条病从门籍搬到覆盖表里再犯一次——而这个仓库
# 刚在 DOC-187 里把同一件事从「手写清单」改成「扫目录 + 自己写门籍」。前缀是一次买断。
#
# 为什么归 ON_DEMAND 而不是 EXTERNAL_SCHEDULED：写账只发生在两种时候——CI 的 `gate-r0`
# job（每次 push 跑 R0）和人手动 `--ledger`；R1/R2/R3 根本没有固定节律。归 EXTERNAL 会让
# 静默检测把「今天没跑 R2」报成事故，而它本来就该按需跑。
#
# 失效条件：哪天有人让 `gate_*` 进定时巡检（比如每晚跑一次全环），这条前缀就该改归
# EXTERNAL_SCHEDULED，并在这里写清是哪个任务、几点跑——否则「按需」两个字会变成说谎的理由。
GATE_RUN_PREFIX = "gate_"
GATE_RUN_REASON = ("跑闸台账，由 scripts/run_gates.py --ledger 写；只按需触发"
                   "（CI 的 gate-r0 job 或人手动跑整环），没有任何定时巡检入口。")


def is_gate_run(check_id: str) -> bool:
    """这条 check_id 是不是跑闸台账写的（`gate_<脚本名>`）。"""
    return str(check_id or "").startswith(GATE_RUN_PREFIX)

