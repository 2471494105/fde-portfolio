"""薄壳：判据已并入 `check_docs.py` 的 `doc_refs` 节（2026-12-02，批 A）。

判据一字未改：只对**带行号**的引用判红——仓内路径（`app/` `scripts/` `tests/` `eval/`
`docs/` `data/` `mock_qms/` `.github/` 开头）的文件必须存在、行号在范围内；裸文件名
全仓唯一时同样查行号；区间倒置、越界、`a-` 缺结束行号都红；外部路径、规划中的文件、
只提文件名的句子、多义裸名只计数。

为什么还留着：单测 `tests/test_doc_refs.py` 直接 import 本模块的 `find_refs` /
`strip_fences` / `audit`；`prove_gates.py` 的 gate 路径也要先能跑。薄壳满一个发布周期后再删。

退出码沿用原脚本：0 一致 / 2 有违反 / 3 连 docs 目录或 README 都读不到（没看守）。

用法
    python scripts/check_doc_refs.py
    python scripts/check_doc_refs.py --root <子项目根>     # 给单测用
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_docs import (  # noqa: E402
    DR_ALLOW as ALLOW,
    DR_REF_RE as REF_RE,
    DR_SUFFIXES as SUFFIXES,
    DR_TOP_DIRS as TOP_DIRS,
    dr_audit as audit,
    dr_find_refs as find_refs,
    dr_strip_fences as strip_fences,
    section_doc_refs,
)

# audit_gates.py 靠这个标记跳过薄壳：它数的是「还活着的入口」，不是文件个数。
__shell__ = True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="docs 里的 file:line 引用是否仍落在真实位置")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]),
                    help="子项目根（默认脚本上一级）")
    args = ap.parse_args(argv)
    return section_doc_refs(Path(args.root))


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 0.6 s，
# 留约 100 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "文档里的文件与行号（转发）",
    "judges": "delegate:check_docs#doc_refs",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "docs/",
    "promotion": "blocking",
    "budget_s": 60,
}
