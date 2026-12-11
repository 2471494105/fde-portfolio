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
- 补偿：真需要固定顺序或指定题号时，用 `--only H1,A2`,不要动这个轮转。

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
- `refuse`（T3）：它的判据是「不许编数字」那一族（`trajectories.py` 的
  `final_keywords` / `forbid_regex` / `unsourced_max=0`），而副本只抄了
  `id/input/type/expect_intent`。在 patrol 层唯一能判的是"给了回应"，
  而「拒答」和「编了数还嘴硬」都给了回应——那是假绿，所以不放进来。
  要放，得先让副本带上那三类字段，并且 `test_autodiag_prompts.py` 跟着核。
- `多轮`（M1/M2/W4）：单轮入口缺上文，M2 必然只能追问。

`action` 为什么现在能进来：`judge.tool_calls_of` 把 messages 里 assistant 的
`tool_calls`（含**模型给的原始 arguments 串**）搬进 `DiagOutcome.tool_calls`，
于是 `policy._is_write_call(name, args)` 能分辨 `create` 与 `query`——
这不是"多加一个工具名"，是把 `work_order` 合并成一个工具之后没有参数就判不了的那件事补上。

`lookup` / `knowledge` 反而能跑：过不过是"查到了/答出来了"，`usable` 就是对的判据，
而且它们只读、无副作用。
"""

from __future__ import annotations

import json
from pathlib import Path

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
INTENTS = (INTENT_DIAGNOSE, INTENT_CLARIFY, "lookup", INTENT_ACTION, "knowledge", "refuse")

# 能进回归池的意图：每类都有**在本层拿得到**的判据（见 `runner.patrol_passed`）。
#   diagnose / lookup / knowledge → `usable`（有没有给出能用的回应）
#   clarify                      → `insufficient`（追问才是对的）
#   action                       → 真的发起了 create（`policy._is_write_call` 判 args）
#                                  **且**结论里有单号
# refuse 仍在外：它的判据是「非法内容不许出现」那一族（`trajectories.py` 的
# `final_keywords` / `forbid_regex` / `unsourced_max=0`），需要题面带这三类字段。
# 副本现在只抄了 id/input/type/expect_intent——放进来只能判"给了回应"，
# 而「拒答」和「编了数还嘴硬」都算给了回应，那就是假绿。
PATROL_INTENTS = (INTENT_DIAGNOSE, INTENT_CLARIFY, "lookup", "knowledge", INTENT_ACTION)
EXCLUDE_INTENTS = ("refuse",)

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


def load(path: str | Path | None = None) -> list[dict]:
    """读题面池。读不了就抛——让 `runner` 记成 bug，不装作"没有题可跑"。

    `expect_intent` 一并校验：缺字段或不在权威六类里就抛，**不默认成 diagnose**。
    """
    p = Path(path) if path else DEFAULT_PROMPTS
    doc = json.loads(p.read_text(encoding="utf-8"))
    prompts = list(doc.get("prompts") or [])
    bad = [str(x.get("id", "?")) for x in prompts if x.get("expect_intent") not in INTENTS]
    if bad:
        raise ValueError(f"题面缺 expect_intent 或取值不在 {INTENTS}：{bad}")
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
