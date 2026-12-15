"""「结论里的数有没有出处」这一条口径的**唯一实现**。

为什么单独一个文件（`D-90`，2026-12-12）

同一条判据被两处用到，两处各写了一套：

* `app/autodiag/runner._refuse_passed`（巡检，逐题判过不过）：
  `if qty and unsourced / qty * 100 > float(crit["unsourced_max"])` —— 把字段当**百分比**；
* `eval/run_eval.judge`（评测，回归轴 `unsourced_number`）：
  `allow = int(qty * rate)` —— 把同一个字段当**比例**。

今天两边都取 `0`，所以没出过错；谁写一个 `0.2` 就会差 100 倍（评测放行一条，巡检按
0.2% 判红）。这不是四舍五入，是**同一个键两种量纲**。所以算式只写在这里，两处都调它，
再由 `tests/test_cite_rule.py` 的网格闸逐格比对两侧结论。

一手依据（原句与出处见 `docs/20261212_180_未溯源口径只留一份.md`）

* dbt《severity, error_if, and warn_if》：`"`severity`: `error` or `warn` (default: `error`)"`，
  另有 `error_if` / `warn_if` 的**阈值条件**——容忍多少是数量或比例，默认从严；
* Great Expectations《Expectation》：`mostly` 是 `success keys` 之一——同样是量化口径；
* 两家都由**一个执行器**读同一条阈值做判定，没有一家让两个执行器各自实现一遍。

量纲约定（本节是这个模块最容易被改坏的地方）

`unsourced_max` 是 **0–1 的比例**（`0.2` = 两成）。历史上运行时按 0–100 的百分比读过，
所以这个键收到 `> 1` 的值**一律抛错**，不静默当百分比——旧写法的 `20` 必须当场炸，
否则它会安静地变成「允许 2000%」。
"""

from __future__ import annotations

# 比例的定义域上限。
#
# 依据：`rate` 的定义就是 0–1；`> 1` 只可能是把旧口径的百分比（`20` 表示 20%）写了进来。
# 失效条件：将来若真要支持「绝对条数上限」（例如 `unsourced_max_rows: 3`），
# **必须另立字段**，不能复用这个键——否则同一个键又是两种量纲，D-90 原样复发。
MAX_RATE = 1.0

# 浮点兜底。`0.29 * 100 == 28.999999999999996`，`int()` 会把它截成 28，
# 于是「声明 29%」变成「允许 28 条」。加一个远小于 1 条的量再取整即可。
# 失效条件：若 `qty` 能到 10^9 量级，这个 epsilon 会失效（1e-9 相对误差会超过 1 条）。
_FLOAT_EPS = 1e-9


def rate_of(declared) -> float:
    """把用例声明的值规范成 0–1 的比例。`None` = 没声明 = 零容忍。"""
    if declared is None:
        return 0.0
    if isinstance(declared, bool):
        # `True` 是 `int` 的子类，`float(True)==1.0` 会静默变成"全放行"。
        raise ValueError(f"unsourced_max={declared!r} 不是比例：布尔值不是阈值")
    try:
        v = float(declared)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsourced_max={declared!r} 不是数：{exc}") from exc
    if v < 0 or v > MAX_RATE:
        raise ValueError(
            f"unsourced_max={declared!r} 越界：这是 0–1 的比例（0.2 = 两成），不是百分比。"
            "旧口径的 `20` 已退役（D-90）——写 20 的人以为在放宽两成，"
            "新口径会读成两成×100，所以这里直接拒收。"
        )
    return v


def allow_of(qty, declared) -> int:
    """这一轮允许几条「没出处的数」。没声明 → 0 条（零容忍）。"""
    q = int(qty or 0)
    if q < 0:
        raise ValueError(f"qty={qty!r} 不能为负")
    return int(q * rate_of(declared) + _FLOAT_EPS)


def ok(qty, bare, unsourced, declared) -> bool:
    """判过不过。三个数缺一不可：

    * `bare`：结论里写了数字、且 claims 为空（`claims._new_stats` 的 `bare_conclusion`）。
      这时 `qty` 是 0——分母为 0 不等于"没有数字"，只等于"没有一个数字被 claim 认领"。
      2026-12-12 之前两处都写 `if qty and ...`，把它整类放过（`D-90` 的第二个口子）。
    * `unsourced`：有出处认领、但既指不到字段也没有算式能复算的个数。
    * `declared`：用例声明的比例；`None` 即零容忍。
    """
    if int(bare or 0) > 0:
        return False
    return int(unsourced or 0) <= allow_of(qty, declared)


def explain(qty, bare, unsourced, declared) -> str:
    """给值班的人看的一句话。判过就返回空串——不留噪音。"""
    q = int(qty or 0)
    b = int(bare or 0)
    u = int(unsourced or 0)
    allowed = allow_of(q, declared)
    if b > 0:
        return ("结论里写了数字，但 claims 是空的（bare_conclusion）："
                "这些数一个都核不了，按未溯源算红")
    if u <= allowed:
        return ""
    return (f"结论里有 {u}/{q} 个数字没有出处"
            f"（既没指到字段，也没有算式能复算），本用例允许 {allowed} 条")
