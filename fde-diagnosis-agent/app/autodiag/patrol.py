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

每条题面都要自报 `expect`（该给结论还是该追问）
------------------------------------------------
最初回归模式只问「模型有没有给出结论」，于是「信息不全」的题——模型按规则
追问「还缺一个设备编号」——被判成没结论，`verdict` 记成 `model`。
这和「把环境没起记成模型退化」是同一类错：**把规则起作用记成模型不行**。

`expect` 由题面作者按题面事实声明（有没有点名一台设备），不是猜模型会怎么答。
缺字段或取值不在白名单就抛，不默认成 `diagnose`——静默默认等于把一条考核项
变成了免检项，且没人会发现。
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

# 期望答案形态。只有两种取值，因为「这条题该不该追问」是个二选一的事实判断，
# 不是评分维度；也不设「都行」——都行等于没标。
EXPECT_DIAGNOSE = "diagnose"
EXPECT_CLARIFY = "clarify"
EXPECTED = (EXPECT_DIAGNOSE, EXPECT_CLARIFY)


def load(path: str | Path | None = None) -> list[dict]:
    """读题面池。读不了就抛——让 `runner` 记成 bug，不装作"没有题可跑"。

    `expect` 一并校验：缺字段或不在 `EXPECTED` 里就抛，**不默认成 diagnose**。
    """
    p = Path(path) if path else DEFAULT_PROMPTS
    doc = json.loads(p.read_text(encoding="utf-8"))
    prompts = list(doc.get("prompts") or [])
    bad = [str(x.get("id", "?")) for x in prompts if x.get("expect") not in EXPECTED]
    if bad:
        raise ValueError(f"题面缺 expect 或取值不在 {EXPECTED}：{bad}")
    return prompts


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
