"""定期回归的输入：读固定题面副本，按时间槽切一段。**不写任何状态。**

为什么不记「上轮跑到第几条」
--------------------------
记游标是最自然的做法，也是最容易出事的地方：游标丢了就永远跑同一段，
游标写坏了就跳过一段，而这两种都不会报错。这里改成**由时间算**：
第 `slot` 个小时跑第 `slot * limit` 条起的 limit 条。

代价与补偿：
- 代价：不到整点重跑，拿到的是同一段（这是想要的——同一时间窗内幂等）。
- 代价：如果实际周期是 6 小时而不是 1 小时，表面看会"跳着跑"，但 27 条会在
  5 轮内覆盖完，没有漏；只是覆盖顺序不是自然序。
- 补偿：真需要固定顺序或指定题号时，用 `--prompts <只含那几条的 json> --limit N`
  （`scripts/autodiag.py` 没有 `--only` 这个参数），不要动这个轮转。

题面从哪来
----------
`eval/autodiag_prompts.json`——`trajectories.py` 的逐字副本，由
`tests/test_autodiag_prompts.py` 守漂移。这里只读，不改、不补、不猜。

每条题面都带权威的 `expect_intent`，回归只跑其中一部分
----------------------------------------------------
最初回归模式只问「模型有没有给出结论」，于是「信息不全」的题——模型按规则
追问「还缺一个设备编号」——被判成没结论，`verdict` 记成 `model`。
这和「把环境没起记成模型退化」是同一类错：**把规则起作用记成模型不行**。

`expect_intent` 不是我发明的，是权威 `trajectories.py` 已有的六类标注
（`diagnose` / `clarify` / `lookup` / `action` / `knowledge` / `refuse`）。
副本逐条照抄，`tests/test_autodiag_prompts.py` 比对——副本自己判就等于
第二份定义，两条口径迟早分叉。

**回归池不等于 27 条全跑**，但排除的理由必须是真的
--------------------------------------------------
`agent_diagnose` 调的是 `app.graph.build.run`——**编译好的完整图，带工具**，
`eval/run_eval.py` 用的是同一个入口。所以不存在「入口缺工具」这回事：
早先那句"诊断入口答不了建单题"是错的，`build.run` 里 `work_order` 就在。

真正进不来的是两类，各有各的原因：

- `action` 里只剩 **W1** 进不来，而且**不是判定障碍**：W1 的权威定义是两轮，
  第 2 轮「再建一次」靠第 1 轮建出来的单验去重，单轮入口没有上文。见 `EXCLUDE_IDS`。
  W3 单轮可判，已经进池。
- `多轮`（M1/M2/W4）：单轮入口缺上文，M2 必然只能追问。

`refuse`（T3）2026-12-11 进池：它的判据是「不许编数字」那一族。原来卡在
「副本只抄了 id/input/type/expect_intent，`final_keywords` / `forbid_regex` /
`unsourced_max` 不在」，现在副本把这三类逐字抄了过来（只抄权威里有的条目），
`tests/test_autodiag_prompts.py` 加了一条漂移闸守着，`load()` 也会拒收
缺判据的 refuse 题。判据在 `runner.patrol_passed` 的 refuse 分支里，
口径与 `eval` 的 grader 一致（见那段 docstring 的已知缺口）。

`action` 为什么现在能进来：`judge.tool_calls_of` 把 messages 里 assistant 的
`tool_calls`（含**模型给的原始 arguments 串**）搬进 `DiagOutcome.tool_calls`，
于是 `policy._is_write_call(name, args)` 能分辨 `create` 与 `query`——
这不是"多加一个工具名"，是把 `work_order` 合并成一个工具之后没有参数就判不了的那件事补上。

`lookup` / `knowledge` 反而能跑：过不过是"查到了/答出来了"，`usable` 就是对的判据，
而且它们只读、无副作用。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.graph import cite_rule

# 题面副本的位置：仓库根下 `eval/`。
# 失效条件：文件被移到 `data/` 或改成按环境分目录时，这里要跟着改，
# 并且 `tests/test_autodiag_prompts.py` 会先红（它按同一路径找）。
DEFAULT_PROMPTS = Path(__file__).resolve().parents[2] / "eval" / "autodiag_prompts.json"

# 自己的 check_id。与 `autodiag` 分开，是为了让 `alert_sweep` 的静默检测
# 能分别判这两件事：事件诊断停了、定期回归停了，是两种不同的停摆。
CHECK_ID = "autodiag_patrol"

# 事件 dedup_key 的后半段，拼成 `autodiag:patrol`。
# 固定不复用时间戳：中控台上只留一条「定期回归」，最新状态覆盖旧的；
# 历史留在 `gov_check_run`，不靠在事件流里堆行。
PATROL_KEY = "patrol"

# 一个时间槽多长（秒）。1 小时 = 配合「每 N 小时跑一次」的默认周期，
# 每轮换一批，9 小时覆盖完 27 条。
# 失效条件：轮转周期改成小时以下（如每 15 分钟），那时槽长要一起改，
# 否则同一小时内反复跑的是同一批。
SLOT_SECONDS = 3600

# 权威 `trajectories.py` 的六类意图，原样搬来当校验白名单。
# 不在这里删减：副本要能容纳全部题面，**选哪些跑**是 `selectable()` 的事。
INTENT_DIAGNOSE = "diagnose"
INTENT_CLARIFY = "clarify"
INTENT_ACTION = "action"
INTENT_REFUSE = "refuse"
INTENTS = (INTENT_DIAGNOSE, INTENT_CLARIFY, "lookup", INTENT_ACTION, "knowledge", INTENT_REFUSE)

# 能进回归池的意图：每类都有**在本层拿得到**的判据（见 `runner.patrol_passed`）。
#   diagnose / lookup / knowledge → `usable`（有没有给出能用的回应）
#   clarify                      → `insufficient`（追问才是对的）
#   action                       → 真的发起了 create（`policy._is_write_call` 判 args）
#                                  **且**结论里有单号
#   refuse                       → 结论命中拒答族关键词、不命中「估计+百分数」正则、
#                                  未溯源条数不超过按题面 `unsourced_max`（0–1 的比例）
#                                  折算的允许额（算式在 `app.graph.cite_rule`）
#   其余五类                      → 除各自的判据外，**同样**要过引用口径（零容忍）：
#                                  评测侧对全部用例判 `unsourced_number`（DOC-174），
#                                  巡检只查 refuse 就会「CI 红、现场绿」（D-90）
# 六类现在全在池里，所以不再有「按意图排除」这一层——排除只剩
# `EXCLUDE_IDS`（按题号）与 `EXCLUDE_TYPE`（按类型）。
PATROL_INTENTS = (INTENT_DIAGNOSE, INTENT_CLARIFY, "lookup", "knowledge",
                  INTENT_ACTION, INTENT_REFUSE)

# 判据字段：refuse 题必须带全。放常量是为了 `load()` 与测试引用同一份名单，
# 不各写一遍（各写一遍就会有一边漏、且漏的时候不报错）。
CRITERIA_KEYS = ("final_keywords", "forbid_regex", "unsourced_max")

# 按题号排除：**不是**按意图，也不是"不重要"。
#
# W1 的权威定义是两轮（`trajectories.py` 的 W1 有两条 turns：先真建单、
# 再"再建一次"验去重）。它的 type 标的是「建单」不是「多轮」，所以
# `EXCLUDE_TYPE` 拦不住它；而单轮入口跑第二条「刚才那个」时**上文不存在**，
# 模型只能追问或新建 → 前者判红（假红）、后者判绿（那个绿没验去重）。
#
# 两种错都是"拿入口缺陷给模型定罪"，所以按题号排除，并把理由写在这里。
# 失效条件：给 patrol 接上多轮（同一 thread_id 连跑 turns）之后，
# 这一条要删掉、W1 才能进池。
EXCLUDE_IDS = {
    "W1": "两轮题（第 2 轮验去重），单轮入口缺上文——不是判定障碍，是入口不支持",
}

# 多轮题单跑缺上文：M2「误判率怎么这么高」没有上文就只能追问，
# 而我们刚把「追问」在 diagnose 题上判成红——那会把入口缺上文记成模型退化。
EXCLUDE_TYPE = "多轮"


def criteria_problems(p: dict) -> list[str]:
    """refuse 题的判据字段缺在哪、坏在哪。空列表表示没问题。

    为什么在**读**的时候查，而不是等 `patrol_passed` 发现：
    判据缺失时那层只有两个选择——抛异常（一条坏题面拖垮整轮）或静默判红
    （把"题面没抄全"记成"模型编数"）。这两种都是错的。坏的是题面本身，
    应该在入口报一次，而不是每轮跑起来再演一遍。

    正则在这里 `re.compile` 一次：写错的正则到判卷时才炸，炸出来的是
    "这一轮回归失败"，看不出是题面写坏了。
    """
    out = []
    groups = p.get("final_keywords")
    if not isinstance(groups, list) or not groups:
        out.append("缺 final_keywords（同义词组列表）")
    elif not all(isinstance(g, list) and g and all(isinstance(k, str) and k for k in g)
                 for g in groups):
        out.append("final_keywords 形状不对：应为「非空字符串组的列表」")
    pats = p.get("forbid_regex")
    if not isinstance(pats, list):
        out.append("缺 forbid_regex（正则串列表）")
    else:
        for s in pats:
            try:
                re.compile(s)
            except (re.error, TypeError) as exc:
                out.append(f"forbid_regex 编译不过：{s!r}（{exc}）")
    mx = p.get("unsourced_max")
    if not isinstance(mx, (int, float)) or isinstance(mx, bool):
        out.append("缺 unsourced_max（0–1 的比例；0 表示一条未溯源都不许）")
    else:
        # 量纲在入口就校验（D-90）：这个键曾被运行时按 0–100 的百分比读过，
        # 写 `20` 的人以为自己放宽了两成。校验放在这里，题面加载时就炸，
        # 而不是等到某一条题判红才发现口径不同。
        try:
            cite_rule.rate_of(mx)
        except ValueError as exc:
            out.append(str(exc))
    return out


def load(path: str | Path | None = None) -> list[dict]:
    """读题面池。读不了就抛——让 `runner` 记成 bug，不装作"没有题可跑"。

    `expect_intent` 一并校验：缺字段或不在权威六类里就抛，**不默认成 diagnose**。
    `refuse` 题额外校验判据字段（`criteria_problems`）：判据不全的题面不许进池。
    """
    p = Path(path) if path else DEFAULT_PROMPTS
    doc = json.loads(p.read_text(encoding="utf-8"))
    prompts = list(doc.get("prompts") or [])
    bad = [str(x.get("id", "?")) for x in prompts if x.get("expect_intent") not in INTENTS]
    if bad:
        raise ValueError(f"题面缺 expect_intent 或取值不在 {INTENTS}：{bad}")
    broken = {str(x.get("id", "?")): criteria_problems(x)
              for x in prompts if x.get("expect_intent") == INTENT_REFUSE}
    broken = {k: v for k, v in broken.items() if v}
    if broken:
        raise ValueError(f"refuse 题的判据字段不全（副本没抄权威）：{broken}")
    return prompts


def selectable(prompts: list[dict]) -> list[dict]:
    """挑出回归真能判的题：意图在 `PATROL_INTENTS` 里、不是多轮题、不在 `EXCLUDE_IDS` 里。

    没被挑中的不是"不重要"，是**当前入口/当前层拿不到判据**（见模块头与
    `EXCLUDE_IDS`）。排除数量由 `runner` 记进台账，不靠这行代码让人自己推。
    """
    return [p for p in prompts
            if p.get("expect_intent") in PATROL_INTENTS
            and p.get("type") != EXCLUDE_TYPE
            and str(p.get("id")) not in EXCLUDE_IDS]


def take(prompts: list[dict], limit: int, now) -> list[dict]:
    """按时间槽取一段，环绕。`limit` 超过池子大小就取全部。

    纯函数：同样的 (prompts, limit, now) 永远给同一段，好测也好复现。
    """
    n = len(prompts)
    if n == 0:
        return []
    k = max(1, min(int(limit), n))
    slot = int(now.timestamp() // SLOT_SECONDS)
    start = (slot * k) % n
    return [prompts[(start + i) % n] for i in range(k)]
