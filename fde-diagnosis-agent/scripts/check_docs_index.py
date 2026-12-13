"""薄壳：判据已并入 `check_docs.py` 的 `docs_index` 节（2026-12-02，批 A）。

为什么还留着：`prove_gates.py`、CI 旧配置、笔记里的跑法都还写着这个文件名。
薄壳满一个发布周期后再删；现在删，会把「路径失效」和「判据失效」混成一次红。

判据本身没变：`## docs/（N 篇）` 的 N == 表格行数 == docs/ 下 .md 数 − 1（索引自己），
每行指向的文件必须存在（`不可引用` 墓碑除外），docs/ 下每个 md 有且只有一行，DOC 编号不重复。

退出码沿用原脚本：0 一致 / 1 有不一致。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_docs import section_docs_index  # noqa: E402

# audit_gates.py 靠这个标记跳过薄壳：它数的是「还活着的入口」，不是文件个数。
__shell__ = True


def main() -> int:
    return section_docs_index()


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 0.2 s，
# 留约 300 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "文档索引三方一致（转发）",
    "judges": "delegate:check_docs#docs_index",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "docs/",
    "promotion": "blocking",
    "budget_s": 60,
}
