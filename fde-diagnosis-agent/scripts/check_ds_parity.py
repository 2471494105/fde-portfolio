# -*- coding: utf-8 -*-
"""薄壳：实现已并入 `scripts/check_sync.py` 的 `ds_parity` 节。

保留原因：`eval/HARNESS.md` 的「满一个发布周期再删」规则（2026-12-17 到期），
不是还有调用方——`scripts/parity_selftest.py` 2026-12-13 起改成跑
`tests/test_ds_parity_section.py`（临时库上的反证），不再走这个路径。
跑法不变：
    python -X utf8 scripts/check_ds_parity.py
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from check_sync import (  # noqa: E402
    CURSOR_ONLY_COLUMNS, DATE_COLUMNS, KEY_COLUMN, SHARED_COLUMNS, TABLE,
    get_row_source, get_source, inspect_device, norm, norm_date,
    par_main as main, section_ds_parity,
)
__shell__ = True


if __name__ == "__main__":
    raise SystemExit(section_ds_parity())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "两源对账（转发）",
    "judges": "delegate:check_sync#ds_parity",
    "ring": 2,
    "deps": "db",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
}
