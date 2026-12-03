# -*- coding: utf-8 -*-
"""F 判据：闸的门面——每个闸脚本有没有出口、有没有写清怎么反证、在不在自动路径上。

为什么要有这个文件
------------------
DOC-111 节点 3 扫出 3 个脚本「判断在、出口没接上」：算完只 print，退出码恒 0。
节点 6 换一个问法，不再逐个读：**这 27 个闸里，有几个会在有人改坏代码时真的叫一声？**
拆成三个可以静态看出来的问题：

    ① 出口：没有非零退出路径 → 永远绿，跑完只是打印了一份报表；
    ② 反证：没写「弄坏什么会红」→ 真红了也没人敢信，分不清是闸坏了还是代码坏了；
    ③ 自动：既不在 CI、也不在单测里 → 只有人记得手跑才会跑，忘了就等于没有。

排查得出的现状（2026-12-01）：43 个闸全部有非零出口（节点 3 修完），
只有 9 个在文件头写了反证句，5 个在 CI 里。批 A/B/C/D 把 43 收到 **27**
（薄壳不计），出口这一列仍是全的。②③ 的缺口是结构性的，
所以②只列清单不判红——「反证」这句得写「把阈值 2 改成 1 会红」这种具体事实，
批量生成就是编，编出来的句子比没有更坏。

判据
----
硬（会红，退出码 1）：闸脚本里找不到任何一条非零退出路径。
    只认 `sys.exit(非零)`、`raise SystemExit(...)`，**不认 `sys.exit(0)` 和裸 `sys.exit()`**——
    那两条和不写出口是一回事。
硬（`--strict` 时才红）：变异表 `scripts/prove_gates.py` 里没有这条闸的条目。
    2026-12-01 晚改过口径：原来判的是「文件头 docstring 里有没有『反证』二字」，
    那句话抄一句就过，跟这闸会不会红没有关系。现在判的是「表里有可执行条目」——
    `prove_gates.py` 会在临时副本里把它弄坏一次，控制组绿、弄坏后红、红在预期那处。
    补一句话不算证明，跑得出来才算。
软（只列，不红）：没有写 docstring 反证句。这一列降级成参考信息，不再判红。
附（只报数）：CI 覆盖几个。把它印出来是为了挡住「27 个闸」被读成「27 个都在跑」。

反证（这条闸自己怎么被证明会红，三个都真跑过）
------------------------------------------------
1. 把 `scripts/check_repo_hygiene.py` 结尾的 `sys.exit(main())` 换成裸 `sys.exit()`（语法合法，
   但等于没有出口）→ 红，报「有非零出口 26/27」并点出 `check_repo_hygiene.py`。
   原来这一条举的是 `check_summary.py`；批 D 之后它是薄壳，那句反证已经跑不出来了，
   2026-12-03 在 `check_repo_hygiene.py` 上重跑过。
2. 把那一行整行删掉（留下空的 `if __name__` 块，语法坏）→ 还是红，但不抛 traceback：
   报「第 229 行: expected an indented block」，指名道姓。
   第一版反证没做出来过——替换串没匹配上，文件一个字没改，于是「绿」得毫无意义。
   同一个坑 2026-12-01 晚又在变异表里出现一次（见 prove_gates.py 的 `_mutate_text`）。
3. 从变异表里删掉**只有它一条**的闸（如 `hygiene_secret_in_tree`）→「有可执行反证」
   从 6/27 变 5/27，它落进清单；`--strict` 下红。2026-12-03 重跑过。
   这条指标按**文件**算：批 D 之后 11 条变异都打在 `check_eval.py` 这一个文件上，
   删掉其中任意一条数都不动（先删 summary 那条试过，6/27 纹丝不动）。
   所以要验「表项真的在起作用」，得挑只有一条的闸——不是随便挑一条。

用法
----
    python scripts/audit_gates.py            # 硬问题才红
    python scripts/audit_gates.py --strict   # 反证句缺失也红（补齐后再开）
    python scripts/audit_gates.py --json     # 机器可读
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]        # fde-diagnosis-agent
REPO = ROOT.parent                                # 仓库根
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
PROVE_PY = ROOT / "scripts" / "prove_gates.py"

# 闸的命名约定：scripts/ 下 check_/verify_，eval/ 下 check_ + reference。
# 不按「文件里有 exit」猜，按名字收——名字是约定，猜出来的边界下次就漂了。
GLOBS = [("scripts", "check_*.py"), ("scripts", "verify_*.py"),
         ("eval", "check_*.py"), ("eval", "reference.py")]


def _is_zero(node) -> bool:
    """这条 exit 的参数算不算「零/没给」——零与裸 exit() 都不是红路径。"""
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        return node.value in (0, False, None, "")
    return False


def red_exits(src: str) -> list[dict]:
    """找出所有**可能返回非零**的退出点：sys.exit(x) 与 raise SystemExit(x)。

    参数是表达式（`raise SystemExit(main())`）时按「可能非零」算——静态看不出
    main 返回什么，硬判成零会把最常见的那种写法全标红。这条局限写在模块头里。
    """
    tree = ast.parse(src)
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                and n.func.attr == "exit" and isinstance(n.func.value, ast.Name) \
                and n.func.value.id == "sys":
            arg = n.args[0] if n.args else None
            if not _is_zero(arg):
                out.append({"kind": "sys.exit", "arg": ast.unparse(arg), "line": n.lineno})
        if isinstance(n, ast.Raise) and n.exc is not None and "SystemExit" in ast.unparse(n.exc):
            arg = n.exc.args[0] if getattr(n.exc, "args", ()) else None
            if not _is_zero(arg):
                out.append({"kind": "SystemExit",
                            "arg": ast.unparse(arg) if arg is not None else "", "line": n.lineno})
    return out


def has_inverse_sentence(src: str) -> bool:
    """文件头 docstring 里有没有「反证」或「反例」二字。

    只认模块 docstring，不认函数里的注释：这句要回答的是「这条闸怎么被证明会红」，
    属于闸的身份说明，不属于某一次判断。
    """
    doc = ast.get_docstring(ast.parse(src)) or ""
    return ("反证" in doc) or ("反例" in doc)


def is_shell(src: str) -> bool:
    """这份文件是不是薄壳：模块级真的有 `__shell__ = True` 这条赋值。

    不用 `"__shell__ = True" in src`。子串判的是「文里有没有这几个字」，
    而标记是「代码里有没有这条赋值」——2026-12-03 批 B 实测踩过：
    `check_sync.py` 的说明里提了一句这个标记，整份入口就从清点里消失了，
    48 个真闸被数成 47，收口看起来比实际多合了一个。

    解析不了就退回子串判定：语法坏掉的文件本来就该在下面那步报出来，
    这里宁可多跳一个薄壳，也别把一个读不懂的文件算成真闸。
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return "__shell__ = True" in src
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        if node.targets[0].id != "__shell__":
            continue
        if isinstance(node.value, ast.Constant) and node.value.value is True:
            return True
    return False


def gate_files() -> list[Path]:
    """还活着的闸入口。薄壳不算：判据已搬进 `check_docs.py` 等合集入口。

    2026-12-02 批 A 起，被合并的旧脚本留 `__shell__ = True` 标记撑一个发布周期。
    若不跳过，入口数会先涨后跌：合并当天 +1（新入口）、薄壳还在 → 报「45 个闸」，
    把「收口」读成「又加了一道闸」。跳过薄壳后，数的是真判据入口。
    """
    out: list[Path] = []
    for sub, pat in GLOBS:
        for p in sorted((ROOT / sub).glob(pat)):
            try:
                src = p.read_text(encoding="utf-8")
            except OSError:                    # 读不到就当没这个文件，交给下面的语法检查
                src = ""
            if is_shell(src):
                continue
            out.append(p)
    return out


def proven_gates(path: Path = PROVE_PY) -> tuple[set[str], str]:
    """从变异表里读出「已经被真弄红过」的闸文件名；返回 (名字集合, 读不出的原因)。

    静态读，不 import：CI 的 gates job 不装运行依赖，这条闸不能绑在运行环境上。
    读不出来时返回空集而不是抛错——空集会让「有可执行反证」这一列归零、清单变长，
    不会把「表坏了」读成「全都有」。为什么不用空表当成功：一个读不懂表的审计
    报绿，比报红危险（DOC-111 节点 3 的「判断在、出口没接上」）。
    """
    if not path.exists():
        return set(), f"找不到 {path.name}"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as e:
        return set(), f"{path.name} 第 {e.lineno} 行语法坏：{e.msg}"
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "TABLE" for t in node.targets):
            try:
                rows = ast.literal_eval(node.value)
            except Exception as e:                    # noqa: BLE001
                return set(), f"TABLE 不是字面量（{type(e).__name__}），读不出条目"
            return ({Path(r["gate"]).name for r in rows
                    if isinstance(r, dict) and r.get("gate")}, "")
    return set(), f"{path.name} 里找不到 TABLE = [...] 字面量"


def ci_covered(name: str, ci_text: str) -> bool:
    """这个脚本名在 ci.yml 里出现过。

    只做名字匹配，所以这一列量的是「CI 里点名了几个」，**不是「有几个被真的跑过」**：
    单测里也可能间接跑到某个闸（`test_readme_guard` 就会跑 `check_readme_numbers`），
    但 `test_*` 与 `check_*` 名字不对应，静态看不出来。宁可少报，不要猜。
    """
    return name in ci_text


def audit(ci_text: str, proven: set[str] | None = None) -> list[dict]:
    proven = proven or set()
    rows = []
    for p in gate_files():
        src = p.read_text(encoding="utf-8")
        row = {"file": p.relative_to(REPO).as_posix(), "name": p.name,
               "lines": len(src.splitlines()), "red_exits": [], "inverse": False,
               # 这条闸在变异表里有没有可执行条目。只有它为真才算「证明过会红」。
               "proven": p.name in proven,
               # 单测里是否间接跑到这个闸，静态看不出来（test_* 与 check_* 名字不对应），
               # 所以这一列只报「CI 里点名了」。
               "in_ci": ci_covered(p.name, ci_text)}
        try:
            row["red_exits"] = red_exits(src)
            row["inverse"] = has_inverse_sentence(src)
        except SyntaxError as e:
            # 脚本语法都坏了：不崩、不猜，指名道姓报出来。
            # 反证 1 就是先撞到这里——把出口那一行删掉会留下空的 `if __name__` 块。
            row["error"] = f"第 {e.lineno} 行: {e.msg}"
        rows.append(row)
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="闸的门面：出口 / 反证句 / 自动路径")
    ap.add_argument("--strict", action="store_true", help="反证句缺失也判红")
    ap.add_argument("--json", action="store_true", help="机器可读")
    args = ap.parse_args(argv)

    if not CI_YML.exists():
        # CI 文件没了，覆盖数就是假的；先说清楚，别拿 0 当结论
        print(f"!! 找不到 {CI_YML.relative_to(REPO)}，CI 覆盖数无法统计")
        return 1
    proven, prove_note = proven_gates()
    if prove_note:
        print(f"!! 变异表读不出来：{prove_note}（「有可执行反证」这一列按 0 计）")
    rows = audit(CI_YML.read_text(encoding="utf-8"), proven)

    no_exit = [r for r in rows if not r["red_exits"]]
    no_inv = [r for r in rows if not r["inverse"]]
    no_prove = [r for r in rows if not r["proven"]]
    in_ci = [r for r in rows if r["in_ci"]]

    if args.json:
        print(json.dumps({"total": len(rows), "no_exit": [r["file"] for r in no_exit],
                          "no_inverse": [r["file"] for r in no_inv],
                          "no_proven": [r["file"] for r in no_prove],
                          "in_ci": [r["file"] for r in in_ci], "rows": rows},
                         ensure_ascii=False, indent=1))
    else:
        print(f"闸脚本 {len(rows)} 个（scripts/check_* + verify_* + eval/check_* + reference）")
        print(f"  有非零出口   {len(rows) - len(no_exit)}/{len(rows)}")
        print(f"  有可执行反证 {len(rows) - len(no_prove)}/{len(rows)}（变异表里有条目，真弄红过）")
        print(f"  写了反证句   {len(rows) - len(no_inv)}/{len(rows)}（只说明有人写过一句话，不算证明）")
        print(f"  在 CI 里点名 {len(in_ci)}/{len(rows)}（单测是否间接跑到静态看不出来，不猜）")
        if no_exit:
            print("\n没有非零出口（和没有出口是一回事，跑完永远绿）：")
            for r in no_exit:
                print(f"  - {r['file']}" + (f"   ← {r['error']}" if r.get("error") else ""))
        if no_prove:
            print(f"\n变异表里没有它（{len(no_prove)} 个，没被真的弄红过一次）：")
            for r in no_prove:
                print(f"  - {r['file']}")
            print("  补一句话不算：要往 scripts/prove_gates.py 的 TABLE 加一条"
                  "（控制组绿 + 弄坏后红 + 红在预期那处）。需要库或 8010 的闸跑不进副本，"
                  "那是「本轮没证」，不是「不用证」——清单本身就是待办。")

    bad = list(no_exit) + ([r for r in no_prove] if args.strict else [])
    if bad:
        print(f"\n[FAIL] {len(bad)} 个闸不满足({'硬 + --strict' if args.strict else '硬'})判据")
        return 1
    print("\n[OK] 每个闸都有非零出口" + ("，且都在变异表里证明过" if args.strict else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
