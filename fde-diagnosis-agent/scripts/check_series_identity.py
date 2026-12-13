"""闸：台账的身份只许在 `app/ds/series.py` 里推导。

为什么单独一道闸（S1，2026-12-13）
---------------------------------
2026-12-13 的事故形状是：中控台的窗口分区改成了 `(check_id, dataset)`，告警侧
还写着 `setdefault(r["check_id"])`，于是「同一个 check_id 的两份语料」在告警侧
仍然被当成一件事。改一处漏一处不是手误——**同一件事有四个实现**，谁都可能漏。
所以把「身份怎么拼」收进 `series.key_of()` / `group_rows()`，再用这道闸禁止别处
自己拼：出现以下两种写法即红。

1. `PARTITION BY check_id` 后面不跟 `,`（单列分区）；
2. `setdefault(r["check_id"], ...)` 这类按裸 `check_id` 分桶。

一手对照：Prometheus 数据模型 "Every time series is uniquely identified by its metric
name and optional key-value pairs called labels." —— 身份是 label 的组合，不是其中
任何一列；只按一列分区，就是拿一个不唯一的键当唯一键。

局限（写在这里，不假装解决）
--------------------------
- 只认字符串层面的两种写法。用变量拼出来的分区（`PARTITION BY {col}`）扫不到。
- 认不了「语义上重新分组」的写法（例如 `itertools.groupby(rows, key=lambda r: r["check_id"])`），
  那一类只能靠人；本闸保证的是**最常见的那条复发路径**被堵住。
- 豁免方式只有一种：在该行写 `# series-ok` 并说明理由。豁免不收集、不统计——
  多一条豁免靠 code review 看见。

ring=0 / deps=none / budget_s=60：只读 AST 与源码文本，哪台机器都能跑，实测 0.3 s；
60 是 Bazel 的 small→short 档，留 200 倍余量。失效条件：仓库涨到上千文件、或
身份改成三列（那时模式要跟着改，否则它守的是一句过时的话）。
severity=block：它守的是一条已经真出过事的约束，不是建议。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 允许自己推导身份的模块（其余一律只许调用它）
OWNER = "app/ds/series.py"

#: 扫哪些目录：写侧与读侧的全部 Python 源
SCAN_GLOBS = ("app/**/*.py", "scripts/**/*.py")

#: 本闸自己（它必须写出坏模式当测试靶子）
SELF = "scripts/check_series_identity.py"

#: 单列 `PARTITION BY check_id`：后面紧跟逗号才是两列写法
PARTITION_ONE = re.compile(r"PARTITION\s+BY\s+check_id\b\s*(?!,)")

#: 按裸 `check_id` 分桶：`x.setdefault(r["check_id"], ...)` / `groups[r["check_id"]]`
SETDEFAULT_RAW = re.compile(r"setdefault\(\s*[^,()]*\[[\"']check_id[\"']\]")

#: 豁免标记
WHITELIST = "# series-ok"


def scan_text(text: str) -> list[tuple[int, str]]:
    """扫一段源码，返回 `[(行号, 那一行的原文)]`。行级豁免 `# series-ok` 在这里生效。"""
    hits: list[tuple[int, str]] = []
    for no, line in enumerate(text.splitlines(), start=1):
        if WHITELIST in line:
            continue
        if PARTITION_ONE.search(line) or SETDEFAULT_RAW.search(line):
            hits.append((no, line.strip()))
    return hits


def scan_paths(paths: list[Path]) -> list[tuple[str, int, str]]:
    """扫一组文件；`OWNER` 与 `SELF` 跳过。相对 `ROOT` 打印，便于人照着改。"""
    out: list[tuple[str, int, str]] = []
    for path in paths:
        rel = str(path.relative_to(ROOT)) if ROOT in path.parents else str(path)
        if rel.replace("\\", "/") in (OWNER, SELF):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for no, line in scan_text(text):
            out.append((rel, no, line))
    return out


def repo_files() -> list[Path]:
    seen: list[Path] = []
    for pattern in SCAN_GLOBS:
        seen.extend(sorted(ROOT.glob(pattern)))
    return seen


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    paths = [Path(a) for a in argv] if argv else repo_files()
    problems = scan_paths(paths)
    if not problems:
        print(f"[OK] 身份只在 {OWNER} 里推导（扫了 {len(paths)} 个文件）")
        return 0
    print("[fail] 以下位置自己拼了身份，改成 series.key_of() / series.group_rows()：")
    for rel, no, line in problems:
        print(f"  {rel}:{no}  {line}")
    return 1


GATE = {
    "label": "台账身份只有一处",
    "judges": "ledger:series_identity",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "app/ds/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_series_identity.IdentityScanTest.test_single_column_partition_is_red",
}


if __name__ == "__main__":
    sys.exit(main())
