# -*- coding: utf-8 -*-
"""薄壳：评测链上每个文件都得有归属：四根轴之外不许有「谁都看不见」的文件。

判据已经搬进 `scripts/check_eval.py` 的第 `axis_completeness` 节（批 D，2026-12-03）。
这个文件只为两件事存在：仓库里还有调用方按老路径调它（CI / prove_gates / 单测 /
子进程），以及 HARNESS §四那张表上写的退役日之前老命令还得能跑。

**不要在这里加判据**：加了就有两份，改一份不会红另一份。

入口调的是节函数，不是聚合的 `main`——聚合会打 `[axis_completeness]` 头、还会按 `CODE_MAP`
把本节退出码映射到聚合口径。壳要保的是旧契约，所以这两件都不经过。
"""
import sys
from pathlib import Path

__shell__ = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import check_eval as _ce  # noqa: E402
from scripts.check_eval import (  # noqa: E402,F401
    OFF_AXIS,
    ROOTS,
    audit_axis_completeness,
    axis_table,
    closure,
    deps_of,
    module_index,
)
audit = audit_axis_completeness  # noqa: E402  合并时改过名，老名字留成别名

if __name__ == "__main__":
    # 原守卫：raise SystemExit(main(sys.argv[1:]))
    raise SystemExit(_ce.main_axis_completeness(sys.argv[1:]))

# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# 判据在 check_eval 的 axis_completeness 节。
GATE = {
    "label": "轴归属完整（转发）",
    "judges": "delegate:check_eval#axis_completeness",
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/check_eval.py",
    "promotion": "blocking",
    "budget_s": 300,
}
