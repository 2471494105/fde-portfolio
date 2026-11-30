"""文档索引的三方核对：索引标题的篇数、表格行数、docs/ 里的文件数必须一致。

为什么需要它：索引已经骗过一次人。`W0-01` 那一行指向
`20261115_01_模型选型对比.md`，`git log --all` 里从来没有这个路径——
索引的全部职责是回答「哪篇能信」，它却给了一篇不存在的。手工对账能对上一次，
对不上第二次；这份脚本把「篇数」从记忆变成断言。

四件事：
  1. `## docs/（N 篇）` 里的 N == 表格行数 == docs/ 下 .md 文件数 − 1（索引自己）
  2. 每一行指向的文件必须存在（`不可引用` 行除外：那是刻意留的墓碑，不是漏建）
  3. docs/ 下每个 .md 都必须在索引里有且只有一行
  4. DOC 编号不重复

跑法：
    venv\\Scripts\\python.exe -X utf8 scripts\\check_docs_index.py
    退出码 0 = 一致；1 = 有不一致，逐条打印。
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
INDEX = DOCS / "00_文档索引.md"

# 墓碑行：文件从未入库、刻意保留的那几行。它们的 status 单元格会写明，
# 所以判定用文案而不是维护一份名单——名单会和索引再次脱节。
TOMBSTONE = ("不可引用", "从未入库")

ROW = re.compile(r"^\| `(DOC-[0-9A-Za-z]+)` \| `([^`]+)` \|")
TITLE = re.compile(r"^## docs/（(\d+) 篇）$", re.M)


def main():
    if not INDEX.exists():
        print(f"!! 索引不存在：{INDEX}")
        return 1
    text = INDEX.read_text(encoding="utf-8")

    m = TITLE.search(text)
    if not m:
        print("!! 找不到 `## docs/（N 篇）` 标题行，无法核对篇数")
        return 1
    declared = int(m.group(1))

    rows, tombs = [], []
    for line in text.splitlines():
        hit = ROW.match(line)
        if not hit:
            continue
        doc_id, fname = hit.group(1), hit.group(2).strip()
        rows.append((doc_id, fname, line))
        if any(k in line for k in TOMBSTONE):
            tombs.append(doc_id)

    files = sorted(p.name for p in DOCS.glob("*.md") if p.name != INDEX.name)
    problems = []

    if declared != len(rows):
        problems.append(f"标题写 {declared} 篇，表格实际 {len(rows)} 行")
    if declared != len(files):
        problems.append(f"标题写 {declared} 篇，docs/ 实际 {len(files)} 个 md（不含索引）")

    ids = [r[0] for r in rows]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        problems.append(f"DOC 编号重复：{sorted(dup)}")

    listed = [r[1] for r in rows]
    for doc_id, fname, _ in rows:
        if doc_id in tombs:
            continue
        if not (DOCS / fname).exists():
            problems.append(f"{doc_id} 指向的文件不存在：{fname}（若不是刻意留的墓碑，就在表里补 `不可引用`）")

    for fname in files:
        n = listed.count(fname)
        if n == 0:
            problems.append(f"{fname} 没进索引")
        elif n > 1:
            problems.append(f"{fname} 在索引里出现 {n} 次")

    print(f"标题 {declared} 篇 / 表格 {len(rows)} 行 / docs {len(files)} 个 md"
          f"（墓碑 {len(tombs)} 行：{', '.join(tombs) or '无'}）")
    if problems:
        print(f"!! {len(problems)} 处不一致：")
        for p in problems:
            print("   -", p)
        return 1
    print("一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
