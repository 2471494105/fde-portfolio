# -*- coding: utf-8 -*-
"""薄壳：实现已并入 `scripts/check_sync.py` 的 `ds_delete` 节。

保留这个文件是为了不让这三处碎掉：
- `scripts/data_health.py` 以库方式 `import check_ds_delete` 并调 `main([...])`；
- `tests/test_ds_delete_sync.py` / `tests/test_gate_rules.py` 直接引用判据函数；
- 文档与命令行里既有的跑法。

满一个发布周期后再删（周期口径待定，见待做总表 D-45）。跑法不变：
    python -X utf8 scripts/check_ds_delete.py [--json=out.json] [--min-ratio=0.6]
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 判据、常量、探针全部来自合并后的唯一实现，这里只做名字对回原样。
from check_sync import (  # noqa: E402
    DEL_BASE as BASE,
    DEL_DSN as DSN,
    del_main as main,
    del_reset as reset,
    del_table_columns as table_columns,
    ABSENT_CONFIRM, CONTENT_COLS, HASH_EXCLUDE, MIN_SNAPSHOT_RATIO, OPEN_STATUS_EXCLUDE,
    ORDER_FIXTURES, SQL, apply, ensure_order_fixtures, ensure_schema, get_states,
    hash_columns_check, live_count, load_snapshot, open_order_devices, plan_deletes,
    policy, policy_summary, protected_ids, resync_cols, row_hash, run_step,
    section_ds_delete, step_problems,
)
# audit_gates 靠这个标记跳过薄壳，否则合并当天入口数会被薄壳虚增。
__shell__ = True


if __name__ == "__main__":
    raise SystemExit(section_ds_delete(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "删除传导（转发）",
    "judges": "delegate:check_sync#ds_delete",
    "ring": 2,
    "deps": "db",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
}
