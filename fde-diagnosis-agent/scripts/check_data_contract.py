"""data_contract 已并入 scripts/check_schema.py（D2 十二闸收口，2026-12-03）。

这是**薄壳**：保留旧路径、旧参数、旧退出码，让 CI、`data_health`、`collect_issues`、
`patrol`、`verify_*` 与单测在合并当天不用改一行；判据本体住在 `check_schema.py` 的
`data_contract` 节里（原文件逐字搬移，只改了跨文件冲突的标识符）。

退役口径：`eval/HARNESS.md` §四「薄壳到期登记」——入库起满 14 天（2026-12-17），
删前要过五步清单，不能只删文件。

用法不变：
    python -X utf8 scripts/check_data_contract.py [原参数]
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
    main_data_contract as main,
    quarantine_report,
    run,
)


if __name__ == "__main__":
    raise SystemExit(main())

# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# 判据在 check_schema 的 data_contract 节。
GATE = {
    "label": "数据契约（转发）",
    "judges": "delegate:check_schema#data_contract",
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/check_schema.py",
    "promotion": "blocking",
    "budget_s": 300,
}
