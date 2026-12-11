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


def load(path: str | Path | None = None) -> list[dict]:
    """读题面池。读不了就抛——让 `runner` 记成 bug，不装作"没有题可跑"。"""
    p = Path(path) if path else DEFAULT_PROMPTS
    doc = json.loads(p.read_text(encoding="utf-8"))
    return list(doc.get("prompts") or [])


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
