"""提交前把静态闸一把跑完：改完代码跑这一条，就不会漏掉哪一道。

为什么需要（2026-12-13，`DOC-186`）
-----------------------------------
之前没有这条命令，闸是靠人记的：`AGENTS.md` §七「提交前」只列了单测 + 三四个脚本，
数据面三道（`check_client_registry` / `check_registry_consistency` /
`check_future_breaks`）**不在里面**。于是「提醒会在下次改代码时被发现」这句话，
成立的前提是「那个人正好跑了提醒那道」——这正是本仓库反复治的病：**靠记得，不靠机器**。

这一条命令把清单写死在代码里：

- 加一道闸 → 加进 `GATES`，否则 `tests/test_run_gates.py` 会发现「磁盘上有、清单里没有」；
- 清单顺序 = 跑的顺序：先文档（快、失败原因最直白），再数据面，再结构，最后 eval；
- 退出码：0 全过 / 1 有红 / 2 有「未观测」（例如没库时认领闸退 2——它不是绿）。

它**不**替代单测：单测跑 2325 条要 37 秒，这道只跑静态闸，几秒钟。

失效条件
--------
- 只跑 `GATES` 里列的脚本；新加的闸若没进清单，本脚本不会知道（`test_run_gates.py` 兜一半：
  它能发现「脚本在磁盘上但不在清单里」）。
- 需要真库的两道（认领、覆盖）在没库的机器上退 2，本脚本把它记成「未观测」并整体退 2，
  **不记成绿**；这就是 `DOC-185` 那条「没观测到 ≠ 没问题」在汇总层的延续。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

# (标签, 脚本相对路径, 需要真库)
# 加闸就加到这张表里；顺序按「失败原因最直白」排：文档 → 数据面 → 结构 → eval。
GATES: tuple[tuple[str, str, bool], ...] = (
    ("文档规范", "scripts/check_docs.py", False),
    ("文档索引三方一致", "scripts/check_docs_index.py", False),
    ("文档里的文件与行号", "scripts/check_doc_refs.py", False),
    ("README 数字现算", "scripts/check_readme_numbers.py", False),
    ("仓库卫生", "scripts/check_repo_hygiene.py", False),
    ("两本账一致", "scripts/check_registry_consistency.py", False),
    ("客户库有没有人认领", "scripts/check_client_registry.py", True),
    ("未来兼容提醒", "scripts/check_future_breaks.py", False),
    ("两把尺子", "scripts/check_dual_rulers.py", False),
    ("逐节覆盖", "scripts/check_gate_coverage.py", False),
    ("报告版面", "eval/check_verdict.py", False),
    ("引用校验", "eval/check_criteria.py", False),
    ("黄金样本", "eval/check_golden.py", False),
)

EXIT_OK, EXIT_RED, EXIT_UNOBSERVED = 0, 1, 2


def _last_line(text: str) -> str:
    for line in reversed([ln.strip() for ln in text.splitlines()]):
        if line:
            return line
    return "(没有输出)"


def run_one(script: str, timeout: int = 300) -> tuple[int, str]:
    p = subprocess.run(
        [PY, "-X", "utf8", str(ROOT / script)],
        cwd=str(ROOT),
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return p.returncode, _last_line(p.stdout + "\n" + p.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="提交前静态闸一把跑")
    ap.add_argument("--skip-db", action="store_true", help="跳过需要真库的闸（记未观测，不记绿）")
    ap.add_argument("--only", help="只跑标签里含这几个字的闸（子串匹配）")
    args = ap.parse_args(argv)

    red: list[str] = []
    unobserved: list[str] = []
    print("提交前静态闸（清单写在 scripts/run_gates.py 顶部）")
    for label, script, needs_db in GATES:
        if args.only and args.only not in label:
            continue
        if needs_db and args.skip_db:
            print(f"  跳   {label:<16}  --skip-db（未观测，不记绿）")
            unobserved.append(label)
            continue
        code, tail = run_one(script)
        tag = {0: "OK ", 2: "未观测"}.get(code, "红 ")
        print(f"  {tag} {label:<16}  {tail[:120]}")
        if code == 2:
            unobserved.append(label)
        elif code != 0:
            red.append(label)

    print()
    if red:
        print(f"有红 {len(red)} 道：{'、'.join(red)}——修完再提交。")
        return EXIT_RED
    if unobserved:
        print(f"有未观测 {len(unobserved)} 道：{'、'.join(unobserved)}——不算绿，见 DOC-185。")
        return EXIT_UNOBSERVED
    print("全过。")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
