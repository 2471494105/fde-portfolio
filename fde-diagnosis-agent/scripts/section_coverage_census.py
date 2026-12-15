# -*- coding: utf-8 -*-
"""普查工具：四道聚合闸的 33 节，各自有没有被测试真的跑过。

**这不是一道闸**（没有 `GATE`、不进任何环、不判红）。它是一把量具，用来回答
「下一步该给哪一节补证」——上一版用「节名在 `tests/*.py` 里出现几次」来排，
两个方向都错（`ledger_status` 被提及 2 次却有 15 条直测；`docs_index` 被提及 1 次
而整段 48 行零覆盖）。仪器错了，排出来的顺序就是错的，所以把它固化下来，
别再手抄一次。

口径（读数字前先读这一段）
--------------------------
1. **「入口跑过」≠「判据验证过」**：入口被 `--only` 派发跑过一次，也可能全程走绿分支。
2. **「漏 N 行」不全是判据**：`main_*` 里混着打屏、参数解析、落 JSON 的语句，
   漏掉的那些行里有多少是判据，要人眼过一遍再决定补哪一条。
3. 覆盖率只回答「这行跑没跑」，**不回答「红了会不会有人管」**。

用法
----
    python -X utf8 scripts/section_coverage_census.py            # 跑覆盖（约 65 s）后出表
    python -X utf8 scripts/section_coverage_census.py --reuse    # 复用上一次的 .coverage 数据

输出按「入口漏行 + 被调函数漏行」降序——**降序是为了先看薄的**，
不是给「哪一节最重要」下结论。
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COV_JSON = ROOT / ".section_census.json"
MODULES = ("scripts.check_schema", "scripts.check_sync", "scripts.check_eval", "scripts.check_docs")


def sections() -> dict:
    """节名 → (模块, 入口函数名, 文件, 起止行)。

    两种写法都要吃：`check_docs`/`check_eval` 是 `(名, 函数)` 对，`check_schema` 是
    名字元组 + `RUNNERS` 字典。手抄一份映射会和代码漂，所以每次从模块里现读。
    """
    sys.path.insert(0, str(ROOT))
    out = {}
    for modname in MODULES:
        mod = __import__(modname, fromlist=["SECTIONS"])
        for entry in mod.SECTIONS:
            name, fn = (entry, mod.RUNNERS[entry]) if isinstance(entry, str) else (entry[0], entry[1])
            code = fn.__code__
            lines = [ln for (_, _, ln) in code.co_lines() if ln is not None]
            out[name] = {"module": modname, "fn": fn.__name__,
                         "file": code.co_filename, "first": min(lines), "last": max(lines)}
    return out


def _def_span(path: str, fnname: str) -> tuple[int, int] | None:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == fnname:
            return n.lineno, max(getattr(x, "end_lineno", n.lineno) or n.lineno for x in ast.walk(n))
    return None


def _callees(path: str, fnname: str) -> list[str]:
    """同模块内、被 `fnname` 直接调用的函数（一层，不递归）。"""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == fnname:
            called = {c.func.id for c in ast.walk(n)
                      if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            return sorted(called & defined)
    return []


def collect() -> dict:
    cmd = [sys.executable, "-X", "utf8", "-m", "coverage", "run",
           "--source=scripts,app", "--omit=*/venv/*",
           "-m", "unittest", "discover", "-s", "tests"]
    print("跑全量覆盖（约 65 s）…", flush=True)
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    tail = [x for x in r.stderr.strip().splitlines() if x.startswith(("Ran ", "OK", "FAILED"))]
    print("  " + " / ".join(tail))
    subprocess.run([sys.executable, "-X", "utf8", "-m", "coverage", "json",
                    "-o", str(COV_JSON)], cwd=ROOT, check=True)
    return json.loads(COV_JSON.read_text(encoding="utf-8"))


def report(data: dict) -> list[dict]:
    files = {os.path.normcase(os.path.abspath(k)): v for k, v in data["files"].items()}
    rows = []
    for name, s in sections().items():
        cov = files.get(os.path.normcase(os.path.abspath(s["file"])))
        if cov is None:
            rows.append({"section": name, "covered": False})
            continue
        ran = set(cov["executed_lines"])
        miss = set(cov["missing_lines"])
        callees = []
        for fn in _callees(s["file"], s["fn"]):
            span = _def_span(s["file"], fn)
            if span:
                callees.append({"fn": fn, "ran": any(span[0] <= l <= span[1] for l in ran),
                                "miss": len([l for l in miss if span[0] <= l <= span[1]])})
        rows.append({
            "section": name, "covered": True, "fn": s["fn"],
            "entry_ran": any(s["first"] <= l <= s["last"] for l in ran),
            "entry_miss": len([l for l in miss if s["first"] <= l <= s["last"]]),
            "callees": callees,
            "score": len([l for l in miss if s["first"] <= l <= s["last"]])
                     + sum(c["miss"] for c in callees),
        })
    rows.sort(key=lambda r: (-r.get("score", 0), r["section"]))
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="33 节覆盖普查（量具，不是闸）")
    ap.add_argument("--reuse", action="store_true", help="复用已有 .section_census.json")
    args = ap.parse_args(argv)

    data = (json.loads(COV_JSON.read_text(encoding="utf-8"))
            if args.reuse and COV_JSON.exists() else collect())
    rows = report(data)

    print("\n%-22s %-4s %-6s %-6s %s" % ("节", "入口", "入口漏", "合计漏", "没跑过的被调函数"))
    for r in rows:
        if not r["covered"]:
            print("%-22s %s" % (r["section"], "（覆盖数据里没有这个文件）"))
            continue
        dead = [c["fn"] for c in r["callees"] if not c["ran"]]
        print("%-22s %-6s %-8d %-8d %s" % (
            r["section"], "跑过" if r["entry_ran"] else "**没跑**",
            r["entry_miss"], r["score"], ",".join(dead) or "-"))
    print("\n口径：漏行数含打屏/参数/落盘语句；「跑过」不等于「断言过」。详见脚本头。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
