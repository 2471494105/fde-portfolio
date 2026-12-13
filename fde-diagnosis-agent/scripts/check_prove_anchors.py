"""闸：变异体不许自己命名对象——带时间戳的名字必须经口径函数取。

为什么单独一道闸（2026-12-13，第十七轮）
--------------------------------------
这一天的两条 rot 是同一个形状：**证还在，被判对象已经飘走。**

- `baseline_full` 的变异体钉死在 `report_20261204_2241_544e74b.json` 上，而闸读的是
  README **点名**的那份；点名换成 `5e4874a` 之后，变异改的是一份没人看的旧报告，
  控制组绿、变异后也绿——这条证从此只证明"我会改一个 json"。
- `readme_numbers` 那边同理：`ci.yml` 里的条数是手写的，跑一次全量就落后。

修完这两条之后真正该记的是**形状**：证这种资产不烂在内容里，烂在指向上。凡是证里
出现"某一次跑的产物"（`report_2…json`）或"某个带日期编号的文档"（`20261125_03_…`），
那个名字就不归证所有——它归 README、归 `docs/00_文档索引.md`、归跑批本身。两个真值源
迟早分叉，而分叉那天闸不会红：它会绿得理直气壮。

所以判据窄而准：**`mut_*` 函数体里不许出现时间戳命名的字符串字面量**，除非该行显式写
`# anchor-ok` 并说明为什么这个名字不会漂。要走口径就调函数：
`check_readme_numbers.declared_baseline()`（报告）、`check_docs.DR_LIVE`（活文档）。

一手对照
--------
SRE Book ch.6：「Every page should be actionable.」——一条指向别人旧产物的证，页面上
写着"已证明"，读的人照着它不敢改；它比没有证更坏，因为它冒充了保障。
Google《State of Mutation Testing at Google》（ICSE-SEIP'18）：
「Mutation testing assesses test suite efficacy by inserting small faults into programs and
measuring the ability of the test suite to detect them.」——变异必须落在 *program* 上，
落在"某一份历史产物"上就不再有测量意义。

局限（写在这里，不假装解决）
--------------------------
- 只扫 `scripts/prove_gates.py` 里的 `mut_*`。别处的锚（例如闸自己写死的兜底路径）
  不在射程内——那些由各自闸的失效条件段管。
- 只认"时间戳命名"这一种漂移形状。名字由别的字符串拼出来（`f"report_{ts}.json"`
  且 `ts` 来自配置）扫不到；那种写法通常是对的，但机器分不出"对的拼"与"错的拼"。
- 豁免只有一种：行尾 `# anchor-ok` + 理由。豁免不收集、不统计，靠 code review 看见。

ring=0 / deps=none / budget_s=60：只读一个文件的 AST，实测 0.2 s；60 是 Bazel 的
small→short 档，留 300 倍余量。失效条件：变异函数的命名约定改了（不再以 `mut_` 开头）、
或锚改成写在数据文件里（那时本闸守的是一句过时的话）。
severity=block：它守的是今天真发生过两次的形状，不是建议。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 唯一要扫的文件（锚就长在这里）
HARNESS = ROOT / "scripts" / "prove_gates.py"

#: 时间戳命名的对象：`report_20261204_2241_544e74b.json`、`20261125_03_待做总表.md`
#: 边界用 `(?<!\d)` 而不是 `\b`：`report_` 后面紧跟数字，两个都是词字符，`\b` 不成立。
STAMPED = re.compile(r"(?<!\d)2\d{3}\d{2}\d{2}_\d{2,4}_[\w\u4e00-\u9fff-]+")

#: 豁免标记
WHITELIST = "# anchor-ok"


def mutant_strings(src: str) -> list[tuple[int, str]]:
    """找出 `mut_*` 函数体里的时间戳字面量，返回 `[(行号, 字面量)]`。

    只看函数体、不看 docstring：docstring 里写"这条证原先钉在 `report_…` 上"
    是解释历史，不是新的锚。豁免按**那一行源码**判，所以 `ast` 的 lineno 要回到原文取行。
    """
    tree = ast.parse(src)
    lines = src.splitlines()
    hits: list[tuple[int, str]] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("mut_"):
            continue
        body = node.body
        # 跳过 docstring：它是第一句 `Expr(Constant(str))`
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body = body[1:]
        for sub in body:
            for leaf in ast.walk(sub):
                if not isinstance(leaf, ast.Constant) or not isinstance(leaf.value, str):
                    continue
                if not STAMPED.search(leaf.value):
                    continue
                no = leaf.lineno
                line = lines[no - 1] if 0 < no <= len(lines) else ""
                if WHITELIST in line:
                    continue
                hits.append((no, leaf.value))
    return hits


def scan_file(path: Path) -> list[tuple[int, str]]:
    return mutant_strings(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    path = Path(argv[0]) if argv else HARNESS
    if not path.is_file():
        print(f"[跑不了] 找不到变异表：{path}")
        return 2
    problems = scan_file(path)
    if not problems:
        print(f"[OK] 变异体不自己命名对象（扫了 {path.name} 的 mut_ 函数）")
        return 0
    print("[fail] 变异体里写死了时间戳对象——这些名字由别处点名，会被下一次跑批换掉：")
    for no, lit in problems:
        print(f"  {path.name}:{no}  {lit}")
    print("  改法：调口径函数取（declared_baseline / DR_LIVE），"
          f"或在这一行加 `{WHITELIST}` 并说明为什么它不漂")
    return 1


GATE = {
    "label": "证不自己命名对象",
    "judges": "harness:prove_anchors",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_prove_anchors.AnchorScanTest.test_stamped_literal_in_mutant_is_red",
}


if __name__ == "__main__":
    sys.exit(main())
