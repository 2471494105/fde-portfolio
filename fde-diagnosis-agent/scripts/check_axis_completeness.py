# -*- coding: utf-8 -*-
"""评测链上每个文件都得有归属：四根轴之外不许有「谁都看不见」的文件。

为什么需要它（D-4）
------------------
四根轴各自覆盖一部分文件，但**没有任何一关在看「轴本身漏没漏」**。
D-4 就是这么漏的：`mock_qms/server.py` 决定 W3 的建单判决（幂等键含不含日期、
去重 WHERE 的状态黑名单、返回体 `code` 那套 200+业务码陷阱），而它不在 `app/`
下，历次「把工具层登记干净」的讨论都不会想到它。改它，四个指纹一格不动，
报告继续声称「与旧基线可比」。

同一形状更荒唐的一例是 `app/ds/__init__.py`：七个数据源文件早就在行为轴里了，
唯独**决定「选哪个源」的开关**在轴外——分支不记账、叶子记账。

判据（四条，任一不成立即红）
----------------------------
1. 闭包里每个 `.py` 必须有归属：四轴之一，或 `OFF_AXIS` 白名单（带理由）。
2. `OFF_AXIS` 每项必须写明理由——白名单不许空着进。
3. `OFF_AXIS` 每项必须**真的在**闭包里。否则它挡住的是一条永远走不到的路，
   白名单就成了垃圾桶：以后任何人往里塞东西都不会有人再看它一眼。
4. 轴上登记的每个文件必须存在。文件不存在时 `meta._bytes_of` 会退化成
   「对文件名取 hash」，那根轴就在算一个字符串，而没有任何提示。

另外打一段**不判红**的可见输出：「轴内但已不在闭包里」的文件。
为什么不能判红：`BEHAVIOR_FILES` 合法地覆盖了评测链以外的东西——
`app/ds/mapping.py`、`incremental.py`、`delete_sync.py` 是被装载脚本用的，
`run_eval` 根本不 import 它们。它们该在轴里，但不在这个闭包里。
把这条判红，等于逼人把它们从轴里删掉，正好反向。

已知局限（写出来，不假装覆盖）
------------------------------
- **闭包只有两个根**：`eval/run_eval.py` 与 `mock_qms/server.py`。Web 生产链
  （`app/web/server.py`）与飞书入口不在里面——它们改了同样会改「客户看到的
  结论」，但由 `git_commit` + 部署记录兜，不由这几根轴兜。刻意如此：把线上
  那条链塞进 `code_hash`，会让「改一句飞书渲染」作废评测基线，两种口径就混了。
- **看不见动态 import**。`importlib` / `__import__(变量)` 一律追不到。
  `mock_qms/server.py` 里的 `__import__("json")` 是 stdlib，无害；形状一样，
  哪天有人动态加载项目内模块，这道闸会安静地放过它。
- **只按 import 关系算**。`eval/reference.py` 这种「被 import 但不产 verdict」
  的文件靠 `OFF_AXIS` 的理由声明，不靠代码证明——理由写错，闸不会红。
- **`app/meta.py` 自己不在任何轴里**（它定义四轴）。所以「改 `_bytes_of` 的
  归一化规则」这件事，这道闸看不见。

反证（真跑过，2026-12-02）
--------------------------
`scripts/prove_gates.py` 里有三条，都是在临时副本里跑：控制组绿、弄坏后红、红在预期那一条。
1. 把 `mock_qms/server.py` 从 `BEHAVIOR_FILES` 删掉 → 不变量1 破，点名它（这就是 D-4 没修的状态）。
2. 把白名单里 `app/ds/base.py` 的理由清空 → 不变量2 破。
3. 往 `OFF_AXIS` 塞一条 `app/ghost.py` → 不变量3 破。
另有一条是它自己在真仓库上的第一次运行：`app/meta.py` 被判为「在链上、却不在任何轴里」——
**它定义四轴，自己却不属于四轴**，所以进了白名单。

退出码

    0  四条都成立
    2  有违反
    3  读不到源码 / 闭包为空——未看守，不等于通过

用法
    python -X utf8 scripts/check_axis_completeness.py
    python -X utf8 scripts/check_axis_completeness.py --verbose
    python -X utf8 scripts/check_axis_completeness.py --json
"""

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.meta import (BEHAVIOR_FILES, FIXTURE_FILES,  # noqa: E402
                      GRADER_FILES, SEED_FILES)

# 闭包的根：一次正式评测会真的走到的那两个入口。
# 只认「跑起来的第一行」，不认「可能被人的脚本用到」——后者无法枚举，也没有边界。
ROOTS = ("eval/run_eval.py", "mock_qms/server.py")

# 算闭包时扫哪些目录。只扫可能被这两条链 import 的地方。
SCAN_DIRS = ("app", "eval", "mock_qms")

# 闭包里但**不属于任何一根轴**的文件，必须在这里登记并写清理由。
# 白名单放在闸脚本里而不是 app/meta.py：运行期没有读者，
# 放 meta.py 会让人误以为它参与运行（与 check_state_fields.py 同一条理由）。
OFF_AXIS = {
    "app/__init__.py":
        "空文件，包标记，没有一行可执行内容。",
    "app/graph/__init__.py":
        "空文件，包标记。",
    "app/ds/base.py":
        "只声明 DataSource 的 Protocol，运行期没有任何一处读它的成员；"
        "真正取数的是 app/ds/pg.py（已在行为轴）。改它不影响任何一次查询的返回。",
    "app/meta.py":
        "它定义四根轴本身。把它塞进自己算的轴里，「调整登记范围」就会伪装成"
        "「代码变了」——两种改动在四轴上长得一样，hash 分不开，只能靠人看 diff。"
        "代价：改 _bytes_of 的归一化规则不会被任何闸点名（已知残余）。",
    "app/trace.py":
        "只写 JSONL（runs/），评测链上一行都不读它。改落盘格式会改轨迹文件的形状，"
        "不改任何一条 verdict；若进行为轴，「调一句落盘注释」就会作废基线。",
    "eval/check_criteria.py":
        "拿夹具重判 claims 的判据，产出的是「判据退化没退化」，不是某条用例的 verdict。"
        "跑它不改 judge()。",
    "eval/check_verdict.py":
        "同上：夹具重判器，不进 judge()。",
    "eval/fixture_scan.py":
        "只提供数词/扫词的纯函数，被 run_eval 用来产报告 meta 里的白送扫描，"
        "不参与任何一条用例的 pass/fail。",
    "eval/reference.py":
        "参考解重判：拿一份已知好答案重判，验的是「判据会不会把好答案判死」，"
        "结果进报告 meta 的漂移信号，不参与正式 verdict。",
    # ---- 2026-12-02（晚）：reset.py 进评测链后，把数据质检这一族也带了进来 ----
    #
    # 链路：run_eval → mock_qms.reset → app.ds.status_policy → app.ds.checks
    #       → app.ds.field_checks。reset 与 status_policy 已登记进行为轴
    #       （它们决定起点和建单去重口径，真的改数字）；这两个不登记，理由如下。
    "app/ds/checks.py":
        "数据质检判据（状态词折法、看板关闭词、契约计数），只决定 preflight 里"
        "「数据健康 ok 不 ok」——不 ok 就拒跑，ok 则任何一条 verdict 都不读它。"
        "改它不会让一份已经跑起来的报告换个数字，只会让报告跑不成。"
        "已知残余：它读的 data/mapping/check_rules.json 不在任何轴里（账本 D-34），"
        "所以「只放宽规则、不放宽代码」会让脏行进库而指纹不动——那时影响的是"
        "agent 查到的值，不是这里的判定。",
    "app/ds/field_checks.py":
        "同上，行级字段判据（0–100、未来时间）。由 data/mapping/field_rules.json"
        "驱动，只进数据健康计数，不改 verdict；同一个已知残余（D-34）。",
}


def module_index(root):
    """模块名 → 相对路径。包标记文件（`__init__.py`）按包名登记。"""
    idx = {}
    for d in SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            rel = p.relative_to(root).as_posix()
            mod = rel[:-3].replace("/", ".")
            if mod.endswith(".__init__"):
                mod = mod[: -len(".__init__")]
            idx[mod] = rel
    return idx


def deps_of(rel, text, index):
    """这个文件 import 了哪些**项目内**模块。

    相对 import（`from . import x`）按「所在包」解析：对 `app/graph/io.py`
    level=1 指向 `app.graph`，对 `app/graph/__init__.py` 也指向 `app.graph`——
    两者的包是同一个，所以直接用「路径去掉文件名」当基准。

    解析失败的候选（`from app.x import SomeClass` 里的 SomeClass）由 `index`
    过滤掉，不需要在白名单里区分「是模块还是符号」。
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    pkg = rel[:-3].split("/")[:-1]
    cands = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            cands.extend(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                keep = len(pkg) - (n.level - 1)
                base = ".".join(pkg[:keep]) if keep > 0 else ""
                mod = f"{base}.{n.module}" if (base and n.module) else (n.module or base)
            else:
                mod = n.module or ""
            if mod:
                cands.append(mod)
                cands.extend(f"{mod}.{a.name}" for a in n.names if a.name != "*")
    return {c for c in cands if c in index}


def closure(root, roots=ROOTS):
    """从入口出发，找出评测链能走到的全部文件（相对路径）。"""
    index = module_index(root)
    if not index:
        return set()
    seen, stack = set(), []
    for r in roots:
        mod = r[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        if mod not in index:
            raise LookupError(f"入口 {r} 不在模块索引里——闭包起不来")
        stack.append(mod)
    while stack:
        m = stack.pop()
        if m in seen:
            continue
        seen.add(m)
        rel = index[m]
        for d in deps_of(rel, (root / rel).read_text(encoding="utf-8"), index):
            if d not in seen:
                stack.append(d)
    return {index[m] for m in seen}


def axis_table():
    """四根轴 → {相对路径: 轴名}。同一个文件不该落在两根轴里，那由轴分界线闸管。"""
    out = {}
    for name, files in (("行为", BEHAVIOR_FILES), ("尺子", GRADER_FILES),
                        ("考卷", FIXTURE_FILES), ("种子", SEED_FILES)):
        for rel in files:
            out.setdefault(rel, name)
    return out


def audit(closure_rel, axis, off_axis, root=None):
    """纯判定：返回 (broken, notes)。

    `closure_rel` / `axis` / `off_axis` / `root` 都可注入，供单测指向假集合。
    """
    root = root or ROOT
    broken, notes = [], []

    # 1) 闭包里每个 .py 都要有归属
    orphans = sorted(set(closure_rel) - set(axis) - set(off_axis))
    for rel in orphans:
        broken.append(
            "不变量1 破：%s 在评测链上，却不在任何一根轴里，也不在 OFF_AXIS——"
            "改它，四个指纹一格不动（D-4 的形态）" % rel)

    # 2) 白名单必须写理由
    for rel, why in sorted(off_axis.items()):
        if not (why or "").strip():
            broken.append("不变量2 破：OFF_AXIS 里的 %s 没写理由" % rel)

    # 3) 白名单必须在闭包里
    for rel in sorted(set(off_axis) - set(closure_rel)):
        broken.append(
            "不变量3 破：OFF_AXIS 里的 %s 不在评测链上——"
            "白名单成了垃圾桶，它挡住的是一条永远走不到的路" % rel)

    # 4) 轴上登记的文件必须存在
    for rel in sorted(axis):
        if not (root / rel).exists():
            broken.append(
                "不变量4 破：%s 登记在「%s」轴上，文件却不存在——"
                "那根轴在算一个文件名（_bytes_of 会退化成对路径取 hash）"
                % (rel, axis[rel]))

    # 不判红：轴内但已不在闭包里。轴合法地覆盖评测链以外的东西。
    notes.append("轴内但不在评测闭包里（合法，仅列出）：%s"
                 % ", ".join(sorted(r for r in axis
                                    if r.endswith(".py") and r not in set(closure_rel))))
    return broken, notes


def main(argv):
    verbose = "--verbose" in argv
    as_json = "--json" in argv

    if not (ROOT / "app" / "meta.py").exists():
        print("未看守：读不到 app/meta.py")
        return 3
    try:
        rels = closure(ROOT)
    except (LookupError, OSError) as exc:
        print("未看守：闭包起不来（%s）" % (exc,))
        return 3
    if not rels:
        print("未看守：闭包为空——要么入口没了，要么扫描口径坏了，两种都不算通过")
        return 3

    axis = axis_table()
    broken, notes = audit(rels, axis, OFF_AXIS)

    if as_json:
        print(json.dumps({"ok": not broken, "closure": len(rels),
                          "axis": len(axis), "off_axis": len(OFF_AXIS),
                          "broken": broken, "notes": notes},
                         ensure_ascii=False, indent=1))
    else:
        if broken:
            print("不一致：")
            for p in broken:
                print("  - " + p)
        if verbose:
            for n in notes:
                print("提示：" + n)
            print("闭包 %d 个文件：轴内 %d，白名单 %d"
                  % (len(rels), len(set(rels) & set(axis)),
                     len(set(rels) & set(OFF_AXIS))))
        if not broken:
            print("一致。评测链 %d 个文件全部有归属（轴内 %d + 白名单 %d）。"
                  % (len(rels), len(set(rels) & set(axis)),
                     len(set(rels) & set(OFF_AXIS))))
    return 2 if broken else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
