# -*- coding: utf-8 -*-
"""薄壳：轴的分界线：一个文件不许同时算尺子和考卷，登记册必须住在考卷轴上。

判据已经搬进 `scripts/check_eval.py` 的第 `axis_boundary` 节（批 D，2026-12-03）。
这个文件只为两件事存在：仓库里还有调用方按老路径调它（CI / prove_gates / 单测 /
子进程），以及 HARNESS §四那张表上写的退役日之前老命令还得能跑。

**不要在这里加判据**：加了就有两份，改一份不会红另一份。

入口调的是节函数，不是聚合的 `main`——聚合会打 `[axis_boundary]` 头、还会按 `CODE_MAP`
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
    AXIS_TABLE,
    _registry_constants,
    check_axis_boundary,
    find_registries,
)

if __name__ == "__main__":
    # 原守卫：raise SystemExit(main(sys.argv[1:]))
    raise SystemExit(_ce.main_axis_boundary(sys.argv[1:]))

# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# 判据在 check_eval 的 axis_boundary 节。
GATE = {
    "label": "轴的分界（转发）",
    "judges": "delegate:check_eval#axis_boundary",
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/check_eval.py",
    "promotion": "blocking",
    "budget_s": 300,
}
