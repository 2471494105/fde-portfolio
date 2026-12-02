# -*- coding: utf-8 -*-
"""轴的分界线：一个文件不许同时算尺子和考卷，登记册必须住在考卷轴上。

守三件事：

    1. `GRADER_FILES` 与 `FIXTURE_FILES` 无交集——一个文件只能属于一根轴；
    2. 两轴登记的每个文件都必须存在（登记了不存在的文件，那根轴在算空气）；
    3. **形态级**：全仓模块级常量里，值形如 `{k: {"where": ...}}` 的那种（登记册），
       所在文件必须登记在 `FIXTURE_FILES`。不许住在 `GRADER_FILES` 的文件里。

第 3 条是 D-27 的正解。它不是查某个特定名字，而是查一类形态：
「带 `where` 的来源账本」永远不参与 `judge()`，所以它永远属于考卷。
按名字查的话，下一个登记册换个名字就漏了。

背景（2026-12-02）
    `CRITERION_LITERALS` 住在 `eval/trajectories.py`，而那个文件在 `GRADER_FILES` 里。
    种子时间轴平移 → 时点从写死改成现算 → `trajectories.py` 字节变了 →
    `grader_hash` 从 `26ed54b0407d` 变成 `65ecc66cb5cf`，**判法一个字没改**。
    于是基线报告被判「尺子不同轴」，而这份登记册正是判据字面量唯一的来源账本。
    分界线是 `app/meta.py:129` 自己写的：「这个文件参与 judge() 的决策吗」。

已知局限
    只认模块级字面量 dict。有人在函数内部拼一个 `{"where": ...}` 的账本，这里看不到。
    静态分析的能力上限，写清楚，不假装能覆盖。
    另一个局限：`meta.py` 里的 `GRADER_FILES` / `FIXTURE_FILES` 本身也是模块级常量，
    但它们的值是 tuple[str]，不是 dict，不会误判。

退出码

    0  三条都成立
    2  有违反
    3  读不到源码——未看守，不等于通过

用法
    python -X utf8 scripts/check_axis_boundary.py
    python -X utf8 scripts/check_axis_boundary.py --verbose
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.meta import FIXTURE_FILES, GRADER_FILES  # noqa: E402

# 扫哪些目录找登记册。只扫会被登记进轴的地方：app/ 与 eval/。
SCAN_DIRS = ("app", "eval")


def _registry_constants(tree):
    """模块级常量里，值形如 {k: {"where": ...}} 的 → {常量名: 条目数}。

    `CRITERION_LITERALS` 就是这种形态：每个键的值都带 `"where"` 指向来源。
    这个形态的含义很明确——**账本**，不参与判定，只用来对账。

    不用 `ast.literal_eval` 整个 dict：`CRITERION_LITERALS["0.42"]["at"]` 是
    `_AT_042`，一个变量，`literal_eval` 会抛 ValueError 把整个常量跳过——
    第一版就是这么写的，结果全仓扫到 0 个登记册，闸报「未查」。
    改成逐个 value 看 AST 结构：只要是 dict 字面量且含字符串键 `where` 就算。
    `where` 的值本身是常量还是变量都不影响判定。
    """
    out = {}
    for n in tree.body:
        if not isinstance(n, ast.Assign) or len(n.targets) != 1:
            continue
        if not isinstance(n.targets[0], ast.Name):
            continue
        val = n.value
        if not isinstance(val, ast.Dict) or not val.keys:
            continue
        if not all(_is_where_dict(v) for v in val.values):
            continue
        out[n.targets[0].id] = len(val.keys)
    return out


def _is_where_dict(node):
    """这个表达式是不是 `{"where": ...}` 形状的 dict 字面量。"""
    if not isinstance(node, ast.Dict):
        return False
    return any(
        isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value == "where"
        for k in node.keys
        if k is not None
    )


def find_registries():
    """全仓扫描，返回 [(相对路径, 常量名, 条目数)]。"""
    found = []
    for d in SCAN_DIRS:
        for p in sorted((ROOT / d).rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                continue
            for name, n in _registry_constants(tree).items():
                found.append((rel, name, n))
    return found


def check_axis_boundary(grader_files, fixture_files, registries, root=None):
    """纯判定：返回 (broken, unchecked)。

    `root` 可注入，供单测指向临时目录；默认用仓库根。
    """
    root = root or ROOT
    broken, unchecked = [], []

    g, f = set(grader_files), set(fixture_files)

    # 1) 两轴不许重叠
    overlap = g & f
    if overlap:
        broken.append(
            "不变量1 破：%r 同时被登记成尺子和考卷——哪个轴变了都说不清"
            % (sorted(overlap),)
        )

    # 2) 登记的文件必须存在
    for rel in sorted(g | f):
        if not (root / rel).exists():
            broken.append("不变量2 破：轴里登记了不存在的文件 %r" % (rel,))
    if not g:
        unchecked.append("未查：GRADER_FILES 为空，这根轴在算空气")

    # 3) 登记册必须住在考卷轴
    for rel, name, n in registries:
        if rel in g:
            broken.append(
                "不变量3 破：%s 里的 %s（%d 条带 where 的来源账本）住在尺子轴上——"
                "它不参与 judge()，改它不该动 grader_hash（D-27 的形态）"
                % (rel, name, n)
            )
        elif rel not in f:
            broken.append(
                "不变量3 破：%s 里的 %s（%d 条）哪根轴都没登记——"
                "改它则两根轴都不动，等于改了账本没人知道"
                % (rel, name, n)
            )

    if not registries:
        unchecked.append(
            "未查：全仓没扫到任何 {k: {'where': ...}} 形态的登记册——"
            "要么真没有，要么扫描口径坏了，两种都不该当作「通过」"
        )

    return broken, unchecked


def main(argv):
    verbose = "--verbose" in argv
    if not (ROOT / "app" / "meta.py").exists():
        print("未看守：读不到 app/meta.py")
        return 3

    registries = find_registries()
    broken, unchecked = check_axis_boundary(GRADER_FILES, FIXTURE_FILES, registries)

    if broken:
        print("不一致：")
        for p in broken:
            print("  - " + p)
    if unchecked:
        print("未查（不等于通过）：")
        for p in unchecked:
            print("  - " + p)
    if broken:
        return 2
    if unchecked:
        return 3

    if verbose:
        print("尺子轴（%d）：%s" % (len(GRADER_FILES), ", ".join(GRADER_FILES)))
        print("考卷轴（%d）：%s" % (len(FIXTURE_FILES), ", ".join(FIXTURE_FILES)))
        for rel, name, n in registries:
            print("登记册：%s 的 %s（%d 条）→ 在考卷轴" % (rel, name, n))

    print("一致。两轴无重叠，登记册都在考卷轴上。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
