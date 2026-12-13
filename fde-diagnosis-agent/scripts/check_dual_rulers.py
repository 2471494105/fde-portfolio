# -*- coding: utf-8 -*-
"""薄壳：G 判据：一条用例不许用两把尺子判同一件事。

判据已经搬进 `scripts/check_eval.py` 的第 `dual_rulers` 节（批 D，2026-12-03）。
这个文件只为两件事存在：仓库里还有调用方按老路径调它（CI / prove_gates / 单测 /
子进程），以及 HARNESS §四那张表上写的退役日之前老命令还得能跑。

**不要在这里加判据**：加了就有两份，改一份不会红另一份。

入口调的是节函数，不是聚合的 `main`——聚合会打 `[dual_rulers]` 头、还会按 `CODE_MAP`
把本节退出码映射到聚合口径。壳要保的是旧契约，所以这两件都不经过。
"""
import sys
from pathlib import Path

__shell__ = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import check_eval as _ce  # noqa: E402
# 本节没有对外符号：只有 __main__ 与（原脚本里的）__all__ 之外的东西在用。

if __name__ == "__main__":
    # 原守卫：raise SystemExit(main(sys.argv[1:]))
    raise SystemExit(_ce.main_dual_rulers(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 0.2 s，
# 留约 300 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "两把尺子（转发）",
    "judges": "delegate:check_eval#dual_rulers",
    "ring": 3,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 900,
}
