# -*- coding: utf-8 -*-
"""薄壳：实现已并入 `scripts/check_sync.py` 的 `ds_incremental` 节。

保留原因：`scripts/data_health.py` 以库方式 `import check_ds_incremental` 并调
`main([...])`；`tests/test_ds_incremental.py` 与 `tests/test_data_health_gates.py`
直接引用判据函数与常量。跑法不变：
    python -X utf8 scripts/check_ds_incremental.py [--json=out.json]
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from check_sync import (  # noqa: E402
    INC_BASE as BASE,
    INC_DSN as DSN,
    inc_main as main,
    inc_reset as reset,
    inc_table_columns as table_columns,
    AXIS, COLS, OVERLAP_WINDOW, PROBE_OVERLAP, QUARANTINE_PROBE, QUARANTINE_PROBE_ID,
    STG, TIME_AXIS, TIME_AXIS_PROBE, TIME_AXIS_PROBE_ID, TS_KEY, axis_issues,
    count_quarantine, count_rows, drop_probe_rows, fmt_mark, get_mark, has_row,
    load, overlap_policy, plan, put_mark, quarantine_probe_verdict,
    run_time_axis_probe, section_ds_incremental, time_axis_registry,
)
__shell__ = True


if __name__ == "__main__":
    raise SystemExit(section_ds_incremental(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "增量水位（转发）",
    "judges": "delegate:check_sync#ds_incremental",
    "ring": 2,
    "deps": "db",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
}
