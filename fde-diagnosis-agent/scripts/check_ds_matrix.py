# -*- coding: utf-8 -*-
"""薄壳：实现已并入 `scripts/check_sync.py` 的 `ds_matrix` 节。

保留原因：`scripts/data_health.py` 以库方式 `import check_ds_matrix` 并调
`main([...])`。跑法不变：
    python -X utf8 scripts/check_ds_matrix.py [--json=out.json]
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from check_sync import (  # noqa: E402
    CLIENT_DIR, MTX_DSN as DSN, MAPPING_PATH, OUT_DIR, SPECS, STG_NONEMPTY, STG_TABLES,
    build_client, compare_roundtrip, fetch_page, insert_rows, load_client, load_csv,
    load_http, load_pg, mtx_main as main, pass_through_client, probe_client_dirty,
    probe_nomap, read_source, section_ds_matrix, truncate_stg,
)
__shell__ = True


if __name__ == "__main__":
    raise SystemExit(section_ds_matrix(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "跨源矩阵（转发）",
    "judges": "delegate:check_sync#ds_matrix",
    "ring": 2,
    "deps": "db",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
}
