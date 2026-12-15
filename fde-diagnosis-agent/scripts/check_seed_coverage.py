"""seed_coverage 已并入 scripts/check_schema.py（D2 十二闸收口，2026-12-03）。

这是**薄壳**：保留旧路径、旧参数、旧退出码，让 CI、`data_health`、`collect_issues`、
`patrol`、`verify_*` 与单测在合并当天不用改一行；判据本体住在 `check_schema.py` 的
`seed_coverage` 节里（原文件逐字搬移，只改了跨文件冲突的标识符）。

退役口径：`eval/HARNESS.md` §四「薄壳到期登记」——入库起满 14 天（2026-12-17），
删前要过五步清单，不能只删文件。

用法不变：
    python -X utf8 scripts/check_seed_coverage.py [原参数]
"""

from __future__ import annotations

import sys
from pathlib import Path

__shell__ = True

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from check_schema import (      # noqa: E402
    main_seed_coverage as main,
    check,
)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "种子覆盖（转发）",
    "judges": "delegate:check_schema#seed_coverage",
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
}
