#!/usr/bin/env python
"""文档引用闸：docs 里写的 `文件:行号` 必须还能落到一个真实位置。

为什么需要它
-----------
`docs/` 里大量用 `app/graph/nodes.py:773` 这种硬引用说明"我在说哪一行"。改代码时
行号会上下漂，但没有任何东西会因此变红——`check_docs_index.py` 只查"索引表与实际
md 文件一一对应"，不查 md 里引用的代码位置。结果是：文档读起来精确，点进去是空的。
2026-12-02 第一次跑（本脚本）就抓到 3 处越界引用，全部是 11-21 抽流重构后行号失效。

判据
----
只对**带行号**的引用判红，其余一律只计数——第一版对所有 `xx.py:行号` 一律判红，166 条
里有 160 条是"文档在讲仓库外的东西"（`runs/xxx.json`、Odoo 的 `diagnosis.py`、规划中的
`deploy/install.ps1`）；后来放开到"也查文件在不在"，又把 `app/tools/diagnosis.py` 这种
"正在描述它已被合并删除"的句子判红。两种红都只会教人把闸关掉。**带行号才是断言**：
"这个文件的这一行还在"。所以：

1. **仓内路径带行号**（首段是 `app/` `scripts/` `tests/` `eval/` `docs/` `data/`
   `mock_qms/` `.github/`）→ 文件必须存在，行号必须在范围内。
2. **裸文件名带行号**且全仓只有一份（`nodes.py:773`）→ 行号必须在范围内。
3. 行号越界（小于 1、大于文件行数）、区间倒置（`526-603` 写成 `603-526`）、`a-` 少了
   结束行号 → 红。
4. 其余（外部路径、规划中的文件、只提文件名的句子、裸文件名多义）→ 只计数不判红。
5. 行号落在空行 → 不红，只计数：空行常常意味着行号漂了，但正文也常写"从 `:1005` 起"
   这种落在标题后的引用，硬判会误伤。

已知局限
--------
- 只认文件与行号，**不认语义**：行号指到了文件内但那一行已经换成别的内容，这个闸看不
  出来。要判"内容对不对"只能人工读；这里做的是"位置还在不在"的下界。
- 只扫 `docs/**/*.md` 与两份 README；其它散落 md（如 `eval/` 里的说明）不在射程。
- ``` 围栏内的行整段跳过（代码示例里的 `foo.py:12` 不是断言），代价是围栏里真写了
  错误引用也不会被抓。
- `http://` 后面的路径不当作引用；但若文档把 URL 拆行写，可能漏判。

反证
----
`prove_gates.py` 的 `doc_refs_out_of_range`：把一份空文档里塞一句指向 `nodes.py` 第
99999 行的引用，闸必须 exit 2。

退出码
------
0 一致 / 2 有违反 / 3 连 docs 目录或 README 都读不到（没看守）

用法
----
    python scripts/check_doc_refs.py
    python scripts/check_doc_refs.py --root <子项目根>     # 给单测用
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

SUFFIXES = ("py", "ps1", "yml", "yaml", "json", "sql", "md")

# 这些目录名开头才算"仓内路径"。名单外的一律当外部/规划中的文件（Odoo 模块、客户机上
# 的部署脚本等），只计数不判红——否则文档里每句"现场会放 deploy/install.ps1"都会变红。
TOP_DIRS = {"app", "scripts", "tests", "eval", "docs", "data", "mock_qms", ".github"}

# 路径里允许出现的字符：项目内文件名都是 ASCII，中文目录名不进引用，避免误吞正文。
# 尾部 `:173-180` 是区间，`:389/1582/3424` 是"同一文件的多处行号"（文档里常这么并列），
# 两者必须分开判：区间要求首尾都在范围内且不倒置，并列点要求每个点都在范围内。
REF_RE = re.compile(
    r"([A-Za-z0-9_][A-Za-z0-9_./\\-]*\.(?:%s))(?::(\d+)((?:[-/]\d+)*))?" % "|".join(SUFFIXES)
)

# 已确认"就是要写历史行号"的例外。键 = (文档相对仓根路径, 原始引用串)，值 = 理由（必须非空）。
# 加条目的门槛：这段文字本身在讲历史（"当时是 405 行"），改了就失真；否则应当改正文。
ALLOW: dict[tuple[str, str], str] = {}


def strip_fences(lines: list[str]) -> list[str]:
    """把 ``` 围栏内的行替换成空串，保留行号对齐。"""
    out: list[str] = []
    inside = False
    for line in lines:
        if line.lstrip().startswith("```"):
            inside = not inside
            out.append("")
            continue
        out.append("" if inside else line)
    return out


def find_refs(text: str) -> list[tuple[str, list[int], str]]:
    """返回 (原样引用串, 行号列表, 类型)。类型 = "none" / "point" / "range" / "points"。"""
    refs = []
    for m in REF_RE.finditer(text):
        start = m.start(1)
        if text[max(0, start - 8):start].endswith("://"):
            continue            # URL 里的路径，不是本地引用
        nums = re.findall(r"\d+", m.group(3) or "")
        if m.group(2) is None:
            refs.append((m.group(0), [], "none"))
        elif not nums:
            refs.append((m.group(0), [int(m.group(2))], "point"))
        elif m.group(3).startswith("-"):
            refs.append((m.group(0), [int(m.group(2))] + [int(x) for x in nums], "range"))
        else:
            refs.append((m.group(0), [int(m.group(2))] + [int(x) for x in nums], "points"))
    return refs


def build_index(root: Path) -> dict[str, list[Path]]:
    """basename -> 候选路径。

    用 `os.walk` 并在目录层剪枝，不用 `rglob`：仓根的 `.git` 里有几千个对象文件，
    rglob 会把它们全走一遍才在 `parts` 里丢掉——第一版因此白花十几秒。
    """
    index: dict[str, list[Path]] = {}
    skip = {".git", "venv", "__pycache__", "node_modules", ".pytest_cache", "chroma_db"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for fn in filenames:
            index.setdefault(fn, []).append(Path(dirpath) / fn)
    return index


def resolve(ref: str, doc: Path, root: Path, index: dict[str, list[Path]]) -> list[Path]:
    """按路径 / 相对 doc 目录 / 全仓唯一文件名依次找。返回候选（可能 0 条或 1 条）。"""
    rel = ref.replace("\\", "/")
    if "/" in rel:
        for base in (root, doc.parent, root.parent):
            cand = (base / rel)
            if cand.is_file():
                return [cand]
        return []
    return index.get(rel, [])


def count_lines(p: Path) -> int:
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        return len(f.read().splitlines())


def audit(root: Path) -> dict:
    root = root.resolve()
    docs = sorted((root / "docs").rglob("*.md")) if (root / "docs").is_dir() else []
    readmes = [p for p in (root / "README.md", root.parent / "README.md") if p.is_file()]
    if not docs and not readmes:
        return {"ok": False, "why": "docs 目录与 README 都不存在，什么都没看守"}
    index = build_index(root.parent if (root.parent / ".git").is_dir() else root)

    stats = {"docs": len(docs) + len(readmes), "in_repo": 0, "bare_line": 0, "loose": 0}
    hard: list[str] = []
    soft_ambiguous: list[str] = []
    soft_blank: list[str] = []
    soft_bare_missing: list[str] = []
    # 同一份被引用的文件常被十几个文档同时点名（nodes.py 几十次），不缓存就要读几十遍
    body_cache: dict[Path, list[str]] = {}

    def body_of(p: Path) -> list[str]:
        if p not in body_cache:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                body_cache[p] = f.read().splitlines()
        return body_cache[p]

    def check_lines(ref: str, target: Path, nums: list[int], kind: str, where: str) -> bool:
        """行号三项判据，命中就记一条红并返回 True。"""
        body = body_of(target)
        n = len(body)
        if kind == "range":
            a, b = nums[0], nums[-1]
            if a < 1 or b > n:
                hard.append(f"{where} 行号越界：{ref}（文件共 {n} 行）")
                return True
            if b < a:
                hard.append(f"{where} 区间倒置：{ref}")
                return True
        else:
            bad = [x for x in nums if x < 1 or x > n]
            if bad:
                hard.append(f"{where} 行号越界：{ref}（第 {'/'.join(map(str, bad))} 行不存在，"
                            f"文件共 {n} 行）")
                return True
        body = target.read_text(encoding="utf-8", errors="replace").splitlines()
        blank = [x for x in nums if not body[x - 1].strip()]
        if blank:
            soft_blank.append(f"{where} 指向空行：{ref}")
        return False

    for doc in docs + readmes:
        rel_doc = doc.relative_to(root.parent) if root.parent in doc.parents else doc.name
        lines = strip_fences(doc.read_text(encoding="utf-8", errors="replace").splitlines())
        for line_no, line in enumerate(lines, 1):
            for ref, nums, kind in find_refs(line):
                if (str(rel_doc), ref) in ALLOW:
                    continue
                where = f"{rel_doc}:{line_no}"
                name = ref.split(":")[0]
                rel = name.replace("\\", "/")
                for prefix in (root.name + "/", "./"):
                    if rel.startswith(prefix):
                        rel = rel[len(prefix):]
                first = rel.split("/")[0]
                repo_path = "/" in rel and first in TOP_DIRS
                bare = "/" not in rel

                if repo_path and kind != "none":
                    stats["in_repo"] += 1
                    cands = resolve(name, doc, root, index)
                    if not cands:
                        hard.append(f"{where} 带行号但仓内路径不存在：{ref}")
                    elif len(cands) > 1:
                        soft_ambiguous.append(f"{where} 路径多义（{len(cands)} 份）：{ref}")
                    else:
                        check_lines(ref, cands[0], nums, kind, where)
                elif bare and kind != "none":
                    stats["bare_line"] += 1
                    cands = index.get(rel, [])
                    if len(cands) == 1:
                        check_lines(ref, cands[0], nums, kind, where)
                    elif not cands:
                        soft_bare_missing.append(f"{where} 裸文件名找不到（可能是外部文件）：{ref}")
                    else:
                        soft_ambiguous.append(f"{where} 文件名多义（{len(cands)} 份）：{ref}")
                else:
                    stats["loose"] += 1

    return {
        "ok": not hard,
        "stats": stats,
        "hard": hard,
        "ambiguous": soft_ambiguous,
        "blank": soft_blank,
        "bare_missing": soft_bare_missing,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="docs 里的 file:line 引用是否仍落在真实位置")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]),
                    help="子项目根（默认脚本上一级）")
    args = ap.parse_args(argv)

    res = audit(Path(args.root))
    if not res["ok"] and "why" in res:
        print(f"[看守失败] {res['why']}")
        return 3

    st = res["stats"]
    print(f"文档 {st['docs']} 篇 / 仓内路径引用 {st['in_repo']} 处 / 裸名带行号 {st['bare_line']} 处"
          f" / 不在射程 {st['loose']} 处")
    if res["ambiguous"]:
        print(f"[软] 路径或文件名多义 {len(res['ambiguous'])} 处（不判红）")
        for x in res["ambiguous"][:5]:
            print("   ", x)
    if res["bare_missing"]:
        print(f"[软] 裸文件名在仓里找不到 {len(res['bare_missing'])} 处（多半是外部文件）")
        for x in res["bare_missing"][:5]:
            print("   ", x)
    if res["blank"]:
        print(f"[软] 指向空行 {len(res['blank'])} 处（可能是漂移，也可能本就是标题后引用）")
        for x in res["blank"][:5]:
            print("   ", x)
    if res["hard"]:
        print(f"[违反] {len(res['hard'])} 处")
        for x in res["hard"]:
            print("   ", x)
        return 2
    print("一致。文档里引用的文件与行号都还落得住")
    return 0


if __name__ == "__main__":
    sys.exit(main())
