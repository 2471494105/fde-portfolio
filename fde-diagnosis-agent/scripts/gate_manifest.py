"""闸的门籍：由闸自己声明「跑在哪一环、要不要库、红了拦不拦人、谁该动、多久算超时」。

为什么（2026-12-13，`DOC-187`）
------------------------------
`run_gates.py` 原来把 13 道闸写死在 `GATES` 里。它能挡住「脚本不存在」，挡不住
「新加了一道闸、忘了写进表」——那一道永远不跑，汇总层照样显示「全过」。
同一种病在本仓库出现过三次（漏 CI 步骤、漏表登记、漏闸清单），治法一样：
**让机器扫，别让人记。**

做法：每道闸在自己的文件末尾写一个模块级字面量

    GATE = {"label": "文档规范", "ring": 0, "deps": "none", "severity": "block",
            "owner": "docs/", "promotion": "blocking", "budget_s": 60}

`run_gates.py` 扫 `scripts/check_*.py` 与 `eval/check_*.py`，用 AST 读出这个字典
（**不执行脚本**，避免 import 副作用）。读不到门籍的闸进「未分类」，逐条列出来，
对照 `data/mapping/gate_unclassified.json` 的基线——基线只许减。

一手依据（给了句子的才写进来）
------------------------------
- Bazel《Test encyclopedia》：timeout 表 `short 60 / moderate 300 / long 900 / eternal 3600`，
  「Tests which do not explicitly specify a timeout have one implied based on the test's
  `size`」，size 表 `small 20MB/1min、medium 100MB/5min、large 300MB/15min、enormous 800MB/60min`。
  四环的预算档照抄这张表，不自造刻度。
- AWS OPS05-BP02：「Each set of tests should complete in under ten minutes.」
  提交前整批上限取 10 分钟（`BATCH_BUDGET_S`）。
- Google《Software Engineering at Google》ch.14（TAP）：「only able to do so for tests that met
  TAP's eligibility requirements: hermetic tests buildable at a single change that could run on
  our build/test cluster within a maximum time limit」；够不上的「a separate post-submit
  continuous build」。所以 `deps="db"` 的闸结构上进不了 R0/R1——不是「暂时不进」。
- dbt《severity, error_if, and warn_if》：「It's possible to configure tests to return warnings
  instead of errors」。`severity` 是配置，不是环；`warn` 不拦人，但必须被报出来。
- OpenShift CI《Add a Job to TestGrid》：blocking / informing / broken 三档；Kubernetes
  《Platforms Guide》：「CI jobs get added to release-informing first and when these get to a
  point where they work really well, then they get promoted to release-blocking」。
  `promotion` 字段据此决定新闸先进哪一档。

失效条件
--------
- 只认模块级 `GATE = {...}` 字面量。写在函数里、用变量拼、或 import 时算出来的都读不到。
- 预算只做事后比对（跑完看耗时），不是看门狗：跑飞了它拦不住，只能报「超预算」。
- `gate_unclassified.json` 是「今天还没人认领的闸」的基线。分类完一批要同步删行，
  否则基线会退化成第二张手写清单——正是本文件要治的东西。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 环 → 预算档。数字全部来自 Bazel 那张 size→timeout 表，不是我拍的。
RINGS: dict[int, dict] = {
    0: {"name": "提交前", "budget_s": 60, "basis": "Bazel small→short 60s"},
    1: {"name": "合并门", "budget_s": 300, "basis": "Bazel medium→moderate 300s"},
    2: {"name": "真库契约", "budget_s": 900, "basis": "Bazel large→long 900s"},
    3: {"name": "周期/发布", "budget_s": 3600, "basis": "Bazel enormous→eternal 3600s"},
}

# 提交前整批的上限：AWS OPS05-BP02「Each set of tests should complete in under ten minutes.」
# 这是「一批」的上限，不是单道的；单道看上表。失效条件：闸数翻倍后 10 分钟装不下，
# 那时该做的是把慢闸往 R1/R2 挪，而不是把上限调大。
BATCH_BUDGET_S = 600

REQUIRED_KEYS = ("label", "judges", "ring", "deps", "severity", "owner", "promotion",
                 "budget_s")
DEPS = ("none", "db", "db-optional")
SEVERITIES = ("block", "warn")
PROMOTIONS = ("blocking", "informing")
# TAP 资格：只有 hermetic 的才允许进提交前/合并门。
HERMETIC_RINGS = (0, 1)

BASELINE_PATH = ROOT / "data" / "mapping" / "gate_unclassified.json"
GATE_GLOBS = ("scripts/check_*.py", "eval/check_*.py")

# 门籍里不属于「闸自己声明」的内部标注与可选字段。
# `prove`：这条闸的**反例**（一条真能把它顶红的用例），形如
# `tests.test_lock.VersionRangeTest.test_above_upper_bound_is_red`。
# 它不是注释：`check_gate_prove.py` 会 AST 解析到那个类那个方法，指不到就判红。
OPTIONAL_KEYS = ("path", "mutates", "prove")


def prove_parts(prove) -> tuple[str, str, str] | None:
    """`tests.<模块>.<类>.<方法>` → (模块, 类, 方法)；格式不对返回 None。"""
    if not isinstance(prove, str):
        return None
    parts = prove.split(".")
    if len(parts) != 4 or parts[0] != "tests" or not all(p.strip() for p in parts):
        return None
    return parts[1], parts[2], parts[3]


def _assert_kinds(fn: ast.FunctionDef) -> list[str]:
    """这个方法里出现过哪些「会失败」的调用名；空 = 没有任何断言。

    只认三类写法：`assert x`、`self.assertXxx(...)` / `self.fail(...)`、
    `with self.assertRaises(...)`。认不出的（自定义 helper、`expect()` 之类）会漏，
    这是刻意的：**宁可漏，不可误伤**——把真证判成白条，人只会去改证，改到骗子恰好认得为止。
    """
    found: list[str] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            found.append("assert")
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if name.startswith("assert") or name in ("fail", "failIf"):
                found.append(name)
        elif isinstance(node, ast.With):
            for item in node.items:
                call = item.context_expr
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                    if call.func.attr.startswith("assert"):
                        found.append(call.func.attr)
    return sorted(set(found))


def prove_problem(prove) -> str | None:
    """证指不到真实用例的原因；指得到返回 None。只读 AST，不执行测试。

    为什么要核对存在：`prove` 是「我这条闸能红」的唯一凭证。写一个不存在的用例，
    等于把凭证写成了一张白条——比没写更坏，因为它看起来已经证过了。

    为什么要核对「里面有断言」（2026-12-13 第三轮补）：只核存在的话，
    `def test_x(self): pass` 也能当证——它每次都会跑、永远绿、什么都不判。
    这一步只关掉**最便宜的那个洞**（空方法/只 print），关不掉「断言了不相干的东西」。
    更硬的做法是让闸自己把那条用例跑红（变异式），但那就成了 `mutates`，进不了 R0；
    这个取舍写在 `check_gate_prove.py` 头部，不假装已经解决。
    """
    parts = prove_parts(prove)
    if parts is None:
        return f"prove={prove!r} 要写成 tests.<模块>.<类>.<方法>（四段，第一段是 tests）"
    mod, cls, meth = parts
    path = ROOT / "tests" / f"{mod}.py"
    if not path.exists():
        return f"prove={prove!r} 指的 tests/{mod}.py 不存在"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:              # 该文件本身坏了，不是这条门籍的错，但也要说出来
        return f"prove={prove!r} 的 tests/{mod}.py 读不出来：{exc}"
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == meth:
                    if not _assert_kinds(item):
                        return (f"prove={prove!r}：{cls}.{meth} 里没有任何断言"
                                "——它每次都会跑、永远绿，证不了任何事")
                    return None
            return f"prove={prove!r}：{cls} 里没有 {meth}"
    return f"prove={prove!r}：tests/{mod}.py 里没有类 {cls}"


def gate_paths() -> list[str]:
    """磁盘上所有闸（相对仓库根的 posix 路径），已排序。"""
    out: list[str] = []
    for pat in GATE_GLOBS:
        out += [p.relative_to(ROOT).as_posix() for p in sorted(ROOT.glob(pat))]
    return out


def read_gate(rel: str) -> dict | None:
    """AST 读模块级 `GATE = {...}`；读不到或不是字面量就返回 None。不执行脚本。"""
    src = (ROOT / rel).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(t, ast.Name) and t.id == "GATE" for t in node.targets):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def problems(gate: dict, rel: str) -> list[str]:
    """门籍不合规的每一条。空列表 = 合规。"""
    missing = [k for k in REQUIRED_KEYS if k not in gate]
    if missing:
        return [f"{rel}: 缺字段 {'、'.join(missing)}"]

    bad: list[str] = []
    # `path` 是 load() 加的内部标注；`mutates` / `prove` 是可选字段。
    extra = [k for k in gate if k not in REQUIRED_KEYS and k not in OPTIONAL_KEYS]
    if extra:
        bad.append(f"{rel}: 多出字段 {'、'.join(extra)}")

    ring = gate["ring"]
    if ring not in RINGS:
        bad.append(f"{rel}: ring={ring!r} 不在 {sorted(RINGS)}")
    if gate["deps"] not in DEPS:
        bad.append(f"{rel}: deps={gate['deps']!r} 不在 {DEPS}")
    if gate["severity"] not in SEVERITIES:
        bad.append(f"{rel}: severity={gate['severity']!r} 不在 {SEVERITIES}")
    if gate["promotion"] not in PROMOTIONS:
        bad.append(f"{rel}: promotion={gate['promotion']!r} 不在 {PROMOTIONS}")

    if ring in HERMETIC_RINGS and gate["deps"] == "db":
        bad.append(f"{rel}: deps=db 进不了 R{ring}"
                   "（TAP 资格：hermetic 才进提交前/合并门）")
    if gate["severity"] == "warn" and gate["promotion"] == "blocking":
        bad.append(f"{rel}: severity=warn 却标 blocking——warn 不拦人（dbt：warning 不是 error）")

    # 可选字段 `mutates: true`：这道闸会**改源码再还原**（变异探针）。runner 据此在它前后
    # 各拍一张源码快照。依据 TAP 资格与 Google SWE ch.14：会改工作区的测试不是 hermetic 的，
    # 所以它结构上进不了 R0/R1——不是「暂时不进」。
    if "mutates" in gate:
        mutates = gate["mutates"]
        if not isinstance(mutates, bool):
            bad.append(f"{rel}: mutates={mutates!r} 只能是 true/false")
        elif mutates and ring in HERMETIC_RINGS:
            bad.append(f"{rel}: mutates=true 进不了 R{ring}"
                       "（TAP 资格：会改工作区的不是 hermetic 测试）")

    owner = gate["owner"]
    if not isinstance(owner, str) or not (ROOT / owner).exists():
        bad.append(f"{rel}: owner={owner!r} 不存在——失败时指不到该动的东西")

    cap = RINGS.get(ring, {}).get("budget_s", 0)
    budget = gate["budget_s"]
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        bad.append(f"{rel}: budget_s={budget!r} 必须是正整数秒")
    elif cap and budget > cap:
        bad.append(f"{rel}: budget_s={budget} 超过 R{ring} 的 {cap}s——该换环，不是调数字")

    label = gate["label"]
    if not isinstance(label, str) or not label.strip():
        bad.append(f"{rel}: label 空")

    # 可选字段 `prove`：这条闸的反例（一条真能把它顶红的用例）。只核「指得到」，
    # 不核「是不是真在证它」——后者机器核不了，见 check_gate_prove.py 头部。
    # 谁必须有 prove（R0/R1 里 severity=block 且不是薄壳）由 check_gate_prove.py 判，
    # 不写在这里：门籍这一层只回答「写下的东西是不是真的」。
    if "prove" in gate:
        why = prove_problem(gate["prove"])
        if why:
            bad.append(f"{rel}: {why}")

    # 受判对象：`实体:维度`。同一个键只许一道闸声明（由 check_gate_claims.py 查撞车）。
    # 聚合闸（`check_schema` / `check_eval` / `check_sync`）判的不是一件事，是十几件：
    # 每一节都是一把独立的尺子。所以 `judges` 允许写成**列表**，一个元素一节，
    # 元素的维度必须与聚合闸里那一节同名——薄壳的 `delegate:<闸>#<节>` 靠这个对上话
    # （见 `check_gate_claims.py`）。写成一条 `schema:all` 等于把十四把尺子记成一把，
    # 撞车就永远查不出来。
    judges = gate["judges"]
    items = [judges] if isinstance(judges, str) else judges
    if not isinstance(items, list) or not items:
        bad.append(f"{rel}: judges={judges!r} 要写成 实体:维度 或 实体:维度 的列表")
    else:
        for one in items:
            if not isinstance(one, str) or one.count(":") != 1:
                bad.append(f"{rel}: judges 里的 {one!r} 要写成 实体:维度（如 client_table:claimed）")
                continue
            ent, dim = one.split(":")
            if not ent.strip() or not dim.strip():
                bad.append(f"{rel}: judges 里的 {one!r} 的实体或维度为空")

    return bad


def load() -> tuple[list[dict], list[str]]:
    """(有门籍的闸, 没有门籍的闸)。有门籍的按 (环, 标签) 排序，即跑的顺序。"""
    classified: list[dict] = []
    unclassified: list[str] = []
    for rel in gate_paths():
        gate = read_gate(rel)
        if gate is None:
            unclassified.append(rel)
        else:
            classified.append({**gate, "path": rel})
    classified.sort(key=lambda g: (g.get("ring", 99), str(g.get("label", ""))))
    return classified, unclassified


def baseline() -> list[str]:
    """还没分类的闸的基线。文件缺失返回空表（等价于「一道都不许未分类」）。"""
    if not BASELINE_PATH.exists():
        return []
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["baseline"]
