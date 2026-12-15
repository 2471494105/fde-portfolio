# -*- coding: utf-8 -*-
"""薄壳：判据已并入 `check_docs.py` 的 `ledger_status` 节（2026-12-02，批 A）。

五条判据一字未改：
  1. 标题含「已修/已做」而同一节「| 状态 |」行两者都不含 → 红
  2. 标题说做了，却通篇没有日期（20xx-xx-xx）→ 红
  3. 状态写「未做」，而 `git log` 里有提这个编号的提交 → 红，并点名 commit
  4. 状态行里一个登记词都没有（未做/已做/已修/不改/外部/不做）→ 红
  5. 带编号的条目没有「| 状态 |」行 → 红

为什么还留着：单测 `tests/test_ledger_status.py` 直接 import 本模块的 `audit` /
`read_commits` / `split_entries` / `status_text`；笔记与旧 CI 里的跑法也还写着这个文件名。
薄壳满一个发布周期后再删。

退出码沿用原脚本：0 五条都成立 / 2 有违反 / 3 读不到账本或 git 不可用（判据 3 未看守）。

用法
    python -X utf8 scripts/check_ledger_status.py
    python -X utf8 scripts/check_ledger_status.py --json
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:                                  # 作为包被 import（tests 走 scripts.*）
    from .check_docs import (         # noqa: F401
        LS_DATE_RE as DATE_RE,
        LS_DONE_WORDS as DONE_WORDS,
        LS_ENTRY_RE as ENTRY_RE,
        LS_ID_RE as ID_RE,
        LS_LEDGER as LEDGER,
        LS_ROOT as ROOT,
        LS_STATUS_PREFIX as STATUS_PREFIX,
        LS_STATUS_WORDS as STATUS_WORDS,
        ls_audit as audit,
        ls_clip as _clip,
        ls_read_commits as read_commits,
        ls_split_entries as split_entries,
        ls_status_text as status_text,
        section_ledger_status,
    )
except ImportError:                   # 直接 `python scripts/check_ledger_status.py`
    from check_docs import (          # type: ignore[no-redef]  # noqa: F401
        LS_DATE_RE as DATE_RE,
        LS_DONE_WORDS as DONE_WORDS,
        LS_ENTRY_RE as ENTRY_RE,
        LS_ID_RE as ID_RE,
        LS_LEDGER as LEDGER,
        LS_ROOT as ROOT,
        LS_STATUS_PREFIX as STATUS_PREFIX,
        LS_STATUS_WORDS as STATUS_WORDS,
        ls_audit as audit,
        ls_clip as _clip,
        ls_read_commits as read_commits,
        ls_split_entries as split_entries,
        ls_status_text as status_text,
        section_ledger_status,
    )

# audit_gates.py 靠这个标记跳过薄壳：它数的是「还活着的入口」，不是文件个数。
__shell__ = True


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    return section_ledger_status(as_json="--json" in argv)


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
GATE = {
    "label": "待做总表对账（转发）",
    "judges": "delegate:check_docs#ledger_status",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "docs/",
    "promotion": "blocking",
    "budget_s": 60,
}
