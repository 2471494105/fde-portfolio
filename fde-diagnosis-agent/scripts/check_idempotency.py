# -*- coding: utf-8 -*-
"""薄壳：判重实测：同一条 case 连跑两次，第二次不许再往库里加一张单（D-32）。

判据已经搬进 `scripts/check_eval.py` 的第 `idempotency` 节（批 D，2026-12-03）。
这个文件只为两件事存在：仓库里还有调用方按老路径调它（CI / prove_gates / 单测 /
子进程），以及 HARNESS §四那张表上写的退役日之前老命令还得能跑。

**不要在这里加判据**：加了就有两份，改一份不会红另一份。

入口调的是节函数，不是聚合的 `main`——聚合会打 `[idempotency]` 头、还会按 `CODE_MAP`
把本节退出码映射到聚合口径。壳要保的是旧契约，所以这两件都不经过。
"""
import sys
from pathlib import Path

__shell__ = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import check_eval as _ce  # noqa: E402
# 本节没有对外符号：只有 __main__ 与（原脚本里的）__all__ 之外的东西在用。

if __name__ == "__main__":
    # 原守卫：raise SystemExit(main(sys.argv[1:]))
    raise SystemExit(_ce.main_idempotency(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "判重实测（转发）",
    "judges": "delegate:check_eval#idempotency",
    "ring": 3,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 900,
}
