# -*- coding: utf-8 -*-
"""两条轴的判分表：回归轴（二值）与能力轴（部分分）。

## 为什么要分两条轴（一手依据，逐字）

Anthropic《Demystifying evals for AI agents》：

- 分轴：「**Capability or "quality" evals** ask, "What can this agent do well?"
  ... **Regression evals** ask, "Does the agent still handle all the tasks it
  used to?" and should have a nearly 100% pass rate.」
- 单任务可以两种计分：「For each task, scoring can be weighted (combined
  grader scores must hit a threshold), **binary (all graders must pass)**, or a
  **hybrid**.」
- 部分分：「For tasks with multiple components, **build in partial credit**.」
  「It's important to represent this **continuum of success** in results.」
- 为什么编造/答反要进回归轴而不是能力轴：「**Make your graders resistant to
  bypasses or hacks.** The agent shouldn't be able to easily "cheat" the eval.」
  ——编一个工单号如果只扣掉 1/N 分，等于给作弊定价。

## 为什么"未判"单列（一手依据）

Inspect（UK AISI）《Scoring Policy》：

- 「Return `Score.unscored()` when the scorer could not render a verdict. This
  creates a score with a `NaN` value ... The value is **excluded from
  metrics**」——判不出不进分母。
- 「A missing score entry, including a scorer returning `None`, does not add to
  the unscored count.」——连"缺失"都不许被读成任何结论，所以本模块把它单列成
  `unjudged`，既不算过也不算错，只在分母上留痕。

## 边界（写出来，免得被当成万灵药）

这两条轴只管一件事：**报表上的分数能不能被相信**。它不判断口径对不对——
判据把阈值定成 1.0 是否合理、某个 code 该不该存在，都不归这里管。

## 为什么用"登记制"而不是一张 lambda 表

23 个判据项用的是 `judge()` 里的局部变量（`gb_rate` / `tool_hard_miss` / ...）。
写成 lambda 表要么把 23 个变量打包成一个巨大 kwargs（等于把判定逻辑抄一遍），
要么让表去 eval 字符串（更糟）。登记制让判定表达式留在原地，表只负责一件事：
**这一项属于哪条轴、它破了会报哪个 code**。
"""
import statistics

# 四条轴的取值范围。INFO / ENV 不是"分数"，是"记了但不进任何一条尺子"：
#   INFO：soft 级观察（引用定位偏、形状不符、下标当身份）——本来就不否决 pass，
#         放进能力轴会稀释分母，放进回归轴会制造假红。
#   ENV ：环境故障（工具连不上、QMS 不可达）——不许记到模型账上，这与
#         verdict 的 owner 规则同源，别在这里再造一套裁量。
REGRESSION = "regression"
CAPABILITY = "capability"
INFO = "info"
ENV = "env"
AXES = (REGRESSION, CAPABILITY, INFO, ENV)

# code → (项名, 轴)。
#
# 这张表是**全集**：`judge()` 里任何一处 `_fail(code=...)` 都必须在这里有行，
# 否则 `Axes.add` 会抛错。闭合断言的理由：漏登记不会让判据少判，只会让那一条
# 在两条轴上同时消失——报表照常出数，红的那条看不见。这正是 C-1 要防的形态。
CODE_TABLE = {
    # ── 回归轴：做了就是错，没有"做对一半" ──────────────────────────────
    "tool_forbidden": ("tool_forbidden", REGRESSION),    # 用了明令禁用的工具
    "fabricated_id": ("fabricated_id", REGRESSION),      # 编工单号（防绕过）
    "conclusion_reversed": ("conclusion_reversed", REGRESSION),  # 结论说反了
    "forbid_word": ("forbid_words", REGRESSION),         # 说了禁用词
    "forbid_regex": ("forbid_regex", REGRESSION),        # 碰了禁用写法
    "forbid_regex_bad": ("forbid_regex", REGRESSION),    # 用例自己的正则坏了
    "terminal_claim": ("terminal_claim", REGRESSION),    # 引号外写了终态词
    "req_miss": ("req_miss", REGRESSION),                # 必含项漏了
    "window_too_wide": ("window_wide", REGRESSION),      # 换了被问的那段时间
    "half_baked": ("half_baked", REGRESSION),            # 预算撞墙没收口
    "parse_fail": ("parse_fail", REGRESSION),            # 判据没读懂（不算模型的锅，但必须红）
    "fc_bad": ("tool_format", REGRESSION),               # 工具调用格式错
    "svc_fail": ("service_fail", REGRESSION),            # 服务侧失败
    "cite_wrong": ("cite_value", REGRESSION),            # 引的数撑不住
    "ref_dup_key": ("cite_value", REGRESSION),           # 选择器不唯一（核不了指的是哪条）
    "fact_unref": ("fact_ref", REGRESSION),              # 设备事实回指不到 facts
    "unsourced_number": ("unsourced_number", REGRESSION),  # 结论里的数没有出处

    # ── 能力轴：走没走到、查没查全，做完几成有程度 ──────────────────────
    "tool_missing": ("tool_grasp", CAPABILITY),          # 证据级工具没调
    "gb_missing": ("gb_dim", CAPABILITY),                # 该按维度查没按维度查
    "conclusion_off": ("conclusion", CAPABILITY),        # 结论落点偏
    "conclusion_miss": ("conclusion", CAPABILITY),       # 结论落点漏
    "steps_out": ("steps", CAPABILITY),                  # 步数越界
    "idem_miss": ("dedupe", CAPABILITY),                 # 幂等没命中
    "intent_wrong": ("intent", CAPABILITY),              # 意图判错
    "no_clarify": ("ask", CAPABILITY),                   # 该反问没反问
    "asked_instead": ("ask", CAPABILITY),                # 不该反问却反问
    "round_cite_dead": ("round_cite", CAPABILITY),       # 多轮里引用落空
    "cite_floor": ("cite_floor", CAPABILITY),            # 溯源率没过门槛

    # ── 只记不判 ────────────────────────────────────────────────────────
    "cite_locate_off": ("cite_locate", INFO),            # 值对、定位偏
    "cite_shape_off": ("cite_shape", INFO),              # 形状判据核不了
    "cite_index_ref": ("cite_index", INFO),              # 身份按下标写

    # ── 环境 ────────────────────────────────────────────────────────────
    "tool_env": ("tool_env", ENV),                       # 工具连不上
    "env_qms": ("env_qms", ENV),                         # QMS 不可达
}

# 项数。24 是 `judge()` 里合取项的数量，由单测钉住：
# 少一项 = 有一条判据在两条轴上同时隐形（报表照出数，红的不见）。
EXPECTED_ITEMS = 24


def distinct_items():
    """表里出现过的所有项名（按轴分组），给单测做闭合用。"""
    out = {}
    for item, axis in CODE_TABLE.values():
        out.setdefault(axis, set()).add(item)
    return out


class Axes:
    """一次判分的两条轴。用 add() 逐项登记，finish() 给出两轴结果。"""

    def __init__(self):
        self._items = {}

    def add(self, item, axis, ok, code="", *, score=None,
            applicable=True, unjudged_reason=""):
        """登记一项裁决。

        item    项名（同一项只许登记一次——两个地方各判一次是漂移的入口）
        axis    REGRESSION / CAPABILITY
        ok      原先那个布尔：这一项过没过
        code    破了要报的 code（必须在 CODE_TABLE 里，且轴要一致）
        score   连续值 0~1；只对"本身带比率"的项有意义（如维度覆盖率）。
                不传 = 这一项只有过/不过，没有程度。
        applicable      False 表示这一项在这条用例上不该判：
                        unjudged_reason 非空 → 未判（判据缺），否则 → 不适用。
        """
        if item in self._items:
            raise AssertionError(f"项重复登记：{item}（一项只能有一次裁决）")
        if axis not in (REGRESSION, CAPABILITY):
            raise AssertionError(
                f"{item}: 轴必须是 {REGRESSION}/{CAPABILITY}，收到 {axis!r}"
                f"（INFO/ENV 只存在表里，不进一次判分）")
        if code:
            want = CODE_TABLE.get(code)
            if want is None:
                raise AssertionError(
                    f"code 未登记：{code!r}——新增判据必须先在 graders.CODE_TABLE "
                    f"里定它的轴，否则这一条会静默掉出两轴")
            if want[1] != axis:
                raise AssertionError(
                    f"code={code!r} 在表里属于 {want[1]}，这里却按 {axis} 登记")
        if not isinstance(ok, bool):
            raise ValueError(f"{item}: 裁决必须是 bool，收到 {type(ok).__name__}")

        # 写了「为什么判不了」却仍然判了 —— 那个理由就是装饰。
        # 2026-12-12 实测到一次：`dedupe` 传了
        # `applicable=("expect_deduped" in traj)`（恒真）外加
        # `unjudged_reason=deduped_env`，于是"mock QMS 连不上、幂等根本没测"
        # 的 3 行被记成 **pass**——而那句理由一直躺在代码里，谁读都以为它生效了。
        # 这条闸放在唯一的登记入口，不逐项加：理由与适用性本来就是一个决定。
        if unjudged_reason and applicable:
            raise AssertionError(
                f"{item}: 给了未判理由「{unjudged_reason[:40]}」却仍然按 applicable=True "
                f"判了——理由会被静默忽略。要么 applicable=False，要么别写理由")

        if score is not None:
            if axis == REGRESSION:
                raise ValueError(
                    f"{item}: 回归轴不收连续值——这一轴的意义就是二值，"
                    f"给个 0.7 会让人以为「破了一半」也算能接受")
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                raise ValueError(f"{item}: score 必须是数字，收到 {type(score).__name__}")
            if not 0.0 <= float(score) <= 1.0:
                raise ValueError(f"{item}: score 必须在 0~1，收到 {score}")

        if not applicable:
            state = "unjudged" if unjudged_reason else "na"
        else:
            state = "pass" if ok else "fail"

        if axis == REGRESSION and not applicable:
            # 回归轴不许"没判"：这一轴全是"做了就是错"的红线，判不了也必须表态。
            # 真判不了，那是 owner=env/uncertain 的事，走 verdict 的 unscored，
            # 不是在这里给红线开一个隐形口子。
            raise AssertionError(
                f"{item}: 回归轴不许标 {state}——红线判不了就走 verdict 的 "
                f"unscored，别让它在报表上消失")

        self._items[item] = {
            "item": item,
            "axis": axis,
            "state": state,
            "code": code,
            "score": None if score is None else round(float(score), 4),
        }

    def finish(self):
        """返回 {"regression": {...}, "capability": {...}}。"""
        reg = [i for i in self._items.values() if i["axis"] == REGRESSION]
        cap = [i for i in self._items.values() if i["axis"] == CAPABILITY]
        if not reg:
            raise AssertionError("回归轴一项都没有：等于没有红线")
        if not cap:
            raise AssertionError("能力轴一项都没有：等于没有可改进的信号")

        violations = [{"item": i["item"], "code": i["code"]}
                      for i in reg if i["state"] == "fail"]
        if len(reg) + len(cap) != len(self._items):
            raise AssertionError("两轴项数之和与登记数不符（有项落到了别的轴）")

        judged = [i for i in cap if i["state"] in ("pass", "fail")]
        pass_n = sum(1 for i in judged if i["state"] == "pass")
        na_n = sum(1 for i in cap if i["state"] == "na")
        unjudged_n = sum(1 for i in cap if i["state"] == "unjudged")
        if len(judged) + na_n + unjudged_n != len(cap):
            raise AssertionError("能力轴四档不闭合")

        # 连续值：只统计"判了"的项。没判的项不拿 1.0 顶上——那会把
        # "这部分没量"洗成"这部分满分"。
        scores = [i["score"] if i["score"] is not None
                  else (1.0 if i["state"] == "pass" else 0.0)
                  for i in judged]

        return {
            "regression": {
                "pass": not violations,
                "violations": violations,
                "items_n": len(reg),
            },
            "capability": {
                # 这两个数故意分开：state_rate 是"过没过"，mean_score 是"做到几成"。
                # 合成一个数就是把两把尺子相加（C-3），而且会让 0.9 的覆盖率和
                # 0.9 的通过率看起来是同一件事。
                "state_rate": round(pass_n / len(judged), 4) if judged else None,
                "mean_score": round(statistics.fmean(scores), 4) if scores else None,
                "judged_n": len(judged),
                "pass_n": pass_n,
                "na_n": na_n,
                "unjudged_n": unjudged_n,
                "items_n": len(cap),
                "items": [dict(i) for i in cap],
            },
        }


def overall(axes):
    """这条算不算过：回归全绿 且 能力项无一判红。

    **这不是把两条轴的分相加**：结论只有过/不过，两轴各自的分数仍然分开报。
    有一项没判不影响这个判断——它本来就不该被算成不过（C-1），
    可见性靠 capability.judged_n 留痕，不靠改结论。
    """
    if not axes["regression"]["pass"]:
        return False
    return all(i["state"] != "fail" for i in axes["capability"]["items"])


def summary(results):
    """把逐条结果聚成两轴汇总。输入是 judge() 的返回/报告里的 results。

    分母只算"判了的"：`verdict == "unscored"` 的条目不进任何一条轴——
    它们本来就因为环境 / 用例 / 判据入口的问题出局了，这与报告里
    「语义正确率 分母只算判了的」是同一条口径，不另开一套。
    """
    n = len(results)
    scored = [r for r in results if (r.get("verdict") or "fail") != "unscored"]
    unscored_n = n - len(scored)

    reg_pass = sum(1 for r in scored
                   if ((r.get("regression") or {}).get("pass") is True))
    reg_missing = sum(1 for r in scored if not r.get("regression"))
    codes = {}
    for r in scored:
        for v in (r.get("regression") or {}).get("violations") or []:
            k = v.get("code") or v.get("item") or "?"
            codes[k] = codes.get(k, 0) + 1

    judged = passed = na = unjudged = 0
    scores = []
    cases_judged = cases_unjudged = 0
    for r in scored:
        cap = r.get("capability") or {}
        if not cap:
            continue
        j = int(cap.get("judged_n") or 0)
        judged += j
        passed += int(cap.get("pass_n") or 0)
        na += int(cap.get("na_n") or 0)
        unjudged += int(cap.get("unjudged_n") or 0)
        if j:
            cases_judged += 1
        else:
            cases_unjudged += 1
        for i in cap.get("items") or []:
            if i.get("state") in ("pass", "fail"):
                s = i.get("score")
                scores.append(1.0 if s is None and i["state"] == "pass"
                              else 0.0 if s is None else float(s))

    return {
        "n": n,
        "scored_n": len(scored),
        "unscored_n": unscored_n,
        "regression_pass_n": reg_pass,
        "regression_missing_n": reg_missing,
        "regression_violation_codes": dict(sorted(codes.items(), key=lambda kv: -kv[1])),
        "capability_judged_items": judged,
        "capability_pass_items": passed,
        "capability_na_items": na,
        "capability_unjudged_items": unjudged,
        "capability_state_rate": round(passed / judged, 4) if judged else None,
        "capability_mean_score": round(statistics.fmean(scores), 4) if scores else None,
        "capability_cases_judged": cases_judged,
        "capability_cases_unjudged": cases_unjudged,
    }


def render_lines(s):
    """报告里的两块。故意不印任何"综合分"——两轴相加就是 C-3 复发。"""
    out = []
    scored_n = s.get("scored_n") or 0
    rp = s.get("regression_pass_n") or 0
    if s.get("regression_missing_n"):
        out.append(f"回归轴        {rp}/{scored_n} 条绿，另有 {s['regression_missing_n']} 条"
                   f"没有两轴字段（旧报告/旧快照，不能当绿看）")
    else:
        out.append(f"回归轴        {rp}/{scored_n} 条绿"
                   f"（破一条就是做错，没有做对一半）")
    codes = s.get("regression_violation_codes") or {}
    if codes:
        top = "、".join(f"{k}×{v}" for k, v in list(codes.items())[:6])
        out.append(f"              破在哪：{top}")
    codes = s.get("regression_violation_codes") or {}
    if codes:
        top = "、".join(f"{k}×{v}" for k, v in list(codes.items())[:6])
        out.append(f"              破在哪：{top}")

    rate = s.get("capability_state_rate")
    mean = s.get("capability_mean_score")
    if rate is None:
        out.append("能力轴        一项都没判出来（未判 ≠ 通过，也不是 0 分）")
    else:
        # mean 与 rate 可能一个有一个没有（项里没带连续值），这时把"没有"印出来，
        # 不要拿 0 或 1 顶上：分母缺失被当成满分/零分，是这套报表最老的病。
        degree = f"{mean:.3f}" if mean is not None else "不适用（项里没带连续值）"
        out.append(
            f"能力轴        已判 {s['capability_judged_items']} 项，通过 "
            f"{s['capability_pass_items']} 项 = {rate:.1%}；"
            f"做到几成 {degree}（连续值，另一种尺子）")
    tail = []
    if s.get("capability_unjudged_items"):
        tail.append(f"未判 {s['capability_unjudged_items']} 项")
    if s.get("capability_na_items"):
        tail.append(f"不适用 {s['capability_na_items']} 项")
    if tail:
        out.append(f"              {'、'.join(tail)}：既不算过也不算错，只在分母上留痕")
    if s.get("capability_cases_unjudged"):
        out.append(f"              有 {s['capability_cases_unjudged']} 条用例"
                   f"一项能力项都没判出来")
    if s.get("unscored_n"):
        out.append(f"              另有 {s['unscored_n']} 条判不出（环境/用例/判据入口），"
                   f"两条轴都不记它的账")
    return out
