"""定时自动诊断的开关：`FDE_AUTODIAG_SCHEDULE`，**常态关闭**。

为什么默认关
------------
这个仓库是演示件：一旦把 autodiag 挂上计划任务，它就会每小时自己调模型、
写台账、动中控台那盏灯。演示期间后台不该有东西在动，所以默认 `off`。
手动跑（`--once` / `--from-prompts`）**永远不受这个开关影响**——
开关只管"定时入口"这一条路，人敲的命令是人的决定。

开关的两侧都不许说谎
--------------------
- **任务挂着、开关 off**：定时入口打一行 `[skip]` 就退出，**不写台账**。
  写了就成了"跑过但没做事"——台账会多一行 `status=ok` 的假记录，
  静默判定会以为它刚跑过（`#12` 那一类假绿的入口）。
  不跑就不留痕；留痕就是跑了。
- **开关 on、任务没挂**：`scripts/register_autodiag_task.ps1 -Action status`
  会报出来，exit 1。这条检查**故意不放进 CI 闸**——闸跑在干净 runner 上，
  那里没有计划任务，放进去只会让 CI 永远红，然后被人加 `skip`。

为什么清单要跟着开关变（`modes()`）
----------------------------------
`autodiag_patrol` 在 `coverage.ON_DEMAND_CHECK_IDS` 里，含义是"按需触发、
没有班次"，`silent_events` 对它直接跳过。这在开关关闭时是真话；开关一打开，
它就有了真实班次（计划任务每小时触发），还留在"按需"里等于
**刚把监测接上，又自己摘掉**——停摆不报。
所以开关打开时它转进 `external`：班次在 Windows 计划任务里，不在巡检链里，
判静默、文案指向那个任务。
"""

from __future__ import annotations

import os

ENV_KEY = "FDE_AUTODIAG_SCHEDULE"
ON = "on"
OFF = "off"

# 定时触发的那个 check_id。与 `app.autodiag.patrol.CHECK_ID` 必须相等——
# 这里写字面量是为了不让 coverage/alerts 这条轻链路反向依赖 runner 的 import 链；
# 相等由 `tests/test_autodiag_schedule.py` 钉住（不等就红，不靠注释记住）。
PATROL_CHECK_ID = "autodiag_patrol"


def parse(raw: str | None) -> str:
    """把原始值解析成 `on` / `off`。

    - 未设、空串、纯空白 → `off`（常态关闭，README 与 .env.example 都这么写）
    - `on` / `OFF` 大小写不敏感
    - **其他值抛 `ValueError`**：不静默降级成 off。写错成 `true`/`1`/`yes`
      的人以为自己打开了，日志却天天 skip，那是最难查的一种"关掉当修好"。
    """
    v = (raw or "").strip().lower()
    if not v:
        return OFF
    if v in (ON, OFF):
        return v
    raise ValueError(
        f"{ENV_KEY}={raw!r} 不认识：只认 {ON} / {OFF}（不写 = {OFF}）"
    )


def state(raw: str | None = None) -> tuple[str, str | None]:
    """不抛的版本：返回 `(state, problem)`，`problem` 非空表示值不认识。

    为什么要两套解析（`parse` 抛、`state` 不抛）：

    - `parse()` 给**自己决定要不要跑**的调用方——`autodiag --scheduled`。写错就
      exit 2 拒跑，不假装在跑。
    - `state()` 给**不能因为别人写错而停摆**的调用方——中控台扫描
      （`raise_alerts`）。这里写着 off 继续，同时把 problem 打出来。

    2026-12-12 实测过的坏法：`FDE_AUTODIAG_SCHEDULE=true` 时
    `raise_alerts.py --dry-run` 直接崩在 `modes()` 抛出的 `ValueError` 上，
    走"中控台脚本自身崩了"分支——**一个可选组件的配置笔误，让全部判据的告警扫描
    停摆一轮**，而且日志说的是"脚本崩了"，人会去查代码而不是查配置。

    一手对照 Prometheus 的配置重载语义：`If the new configuration is not
    well-formed, the changes will not be applied.`（配置不合规 → 不应用、保留
    旧配置），并且这件事被记成 `prometheus_config_last_reload_successful` 指标。
    也就是：**校验失败要让人看见，但不能把运行中的系统一起打掉。**
    `https://prometheus.io/docs/prometheus/latest/configuration/configuration/`
    """
    raw_env = os.environ.get(ENV_KEY) if raw is None else raw
    try:
        return parse(raw_env), None
    except ValueError as exc:
        return OFF, str(exc)


def is_on(raw: str | None = None) -> bool:
    """开关是否打开。`raw=None` 表示去 `os.environ` 取。非法值按 off（配 `state()` 看原因）。"""
    return state(raw)[0] == ON


def modes(raw: str | None = None) -> tuple[set[str], set[str]]:
    """按开关算出 `(on_demand, external)` 两份集合，交给 `silent_events`。

    只挪 `autodiag_patrol` 一个 id：`autodiag`（事件模式）没有定时入口，
    开关打开也不会自动跑，必须留在 `on_demand` 里。
    失效条件：将来若有别的判据也改成"开关控制的定时"，得逐个加映射，
    **不要顺手把整张 ON_DEMAND 表按开关整体搬家**——那会把真正按需的那些
    一起变成"有班次"，停摆时全报。

    值写错时按 off 返回、**不抛**（见 `state()` 的两套解析）：调用方是中控台，
    它不该因为别人写错配置而停摆。要看原因用 `state()`。
    """
    from app.ds.coverage import EXTERNAL_SCHEDULED_CHECK_IDS, ON_DEMAND_CHECK_IDS

    on_demand = set(ON_DEMAND_CHECK_IDS)
    external = set(EXTERNAL_SCHEDULED_CHECK_IDS)
    if state(raw)[0] == ON:
        on_demand.discard(PATROL_CHECK_ID)
        external.add(PATROL_CHECK_ID)
    return on_demand, external
