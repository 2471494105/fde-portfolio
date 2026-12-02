# -*- coding: utf-8 -*-
"""图拓扑的机器断言：把「为什么 D-7 这样改是对的」变成每次 push 都能复核的东西。

守四条不变量。任何一条破了，`plan --预算/时间耗尽--> verify` 这条降级路径就静默退化，
而且**全部现有闸都不会红**——因为图还能跑、用例还能绿、27 条还是 27 条。

    1. `plan` 实际可达的节点里**没有 finalize**，且必须有 verify；
    2. `finalize` 的入边只有 `verify`——`final` 只有 verify 写，多一条边就是空结论的入口；
    3. `route_*` 实际 return 的集合与 `ROUTE_*` 声明的键**完全相同**——
       多出来的是死键（开着一条不该走的路），少掉的是静默错路；
    4. `verify` 的调用闭包不碰模型——它必须保持「不要钱」。这条一旦破，
       「预算耗尽时跳过 check、保留 verify」的论证就反过来：变成耗尽之后又烧两次模型。

第 3 条是这个闸第一次运行时抓到的真实缺陷：`ROUTE_PLAN` 留着 `"finalize": "finalize"`，
而 `route_after_plan` 早就不返回它了。声明开着的门，谁改回去都不会红。

第 4 条是重点，也是最容易做假的一条：`verify` 的被调函数**不在 nodes.py**，
而在 `io.py`（`_visible_evidence` / `_current_final`）和 `compose.py`
（`_merge_conflicts` / `_unknown_from_evidence`）。所以闭包必须**跨模块**追，
否则会得出「闭包里没有模型调用」这种什么都没查的结论——本文件用
`REQUIRED_IN_VERIFY_CLOSURE` 把这一点钉死：闭包没追到 `_visible_evidence` 就报「未查」。

为什么看函数的 return、不看声明表
    `add_conditional_edges` 的第三参数只声明「允许出去哪些」，实际走哪条由路由函数
    的返回值决定。只看表，会把「声明留着但已经不用」的死键误判成活边；
    只看 return，又漏掉「表里少一个键」的静默错路。两边都要，且必须相等。

为什么用 AST 读源码、不 import
    import `app.graph.build` 会连带拉起 `app.graph.llm`（读环境变量、拼 base_url），
    这个闸要能在干净 runner（无库、无 key）上跑，所以零 import、只读源码。

退出码

    0  四条不变量都成立，且闭包确实追进去了
    2  有不变量被破坏（逐条打印是哪条、哪个节点）
    3  有「未查」项——读不到源码、解析失败、闭包追不进去。**未查不等于通过**

用法
    python -X utf8 scripts/check_graph_topology.py
    python -X utf8 scripts/check_graph_topology.py --verbose
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GRAPH_DIR = ROOT / "app" / "graph"
BUILD_PY = GRAPH_DIR / "build.py"
CLAIMS_PY = GRAPH_DIR / "claims.py"

# 模型客户端的根标识符。verify 的闭包里出现任何一个，就说明它开始要钱了。
# 依据：`nodes.verify` 的 docstring 明写「程序级校验只剩装配」，判定口径全在
# `claims.py`；`build.py` 用它论证「跳过 check 不等于跳过 verify」。
# 失效条件：verify 哪天合法地需要一次模型兜底 → 这条黑名单和 D-7 的改法要一起重议。
MODEL_ROOTS = frozenset({
    "llm", "client", "model_client", "openai", "anthropic",
    "requests", "httpx", "urllib", "aiohttp",
})

# 三张路由表 → 对应的路由函数。第 3 条不变量要两两对上。
ROUTE_PAIRS = (
    ("ROUTE_UNDERSTAND", "route_after_understand"),
    ("ROUTE_PLAN", "route_after_plan"),
    ("ROUTE_CHECK", "route_after_check"),
)

# verify 闭包里必须出现的函数。少一个就说明追踪断了，而不是「没有模型调用」。
# 依据：`nodes.verify` 的第一件事就是 `ev = _visible_evidence(state)`，
# 证据取不到就不可能有校验。它住在 io.py，正好用来验证跨模块追踪是否生效。
REQUIRED_IN_VERIFY_CLOSURE = frozenset({"_visible_evidence"})

# 调用闭包往下追几层。verify → _visible_evidence → 更深；实测两层够，
# 留 3 是给「包装一层再包一层」。
CLOSURE_DEPTH = 3

# 追闭包时忽略的裸调用：内建函数没有定义体，报成「未查」只是噪音。
_BUILTINS = frozenset({
    "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple",
    "min", "max", "sorted", "sum", "abs", "round", "isinstance", "getattr",
    "hasattr", "any", "all", "enumerate", "zip", "range", "print", "repr",
    "type", "iter", "next", "map", "filter", "open",
})


def _load(path):
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _root_names(node):
    """收集一个 AST 子树里所有表达式用到的根标识符。

    `llm.chat(...)` → {"llm"}；`self.client.x` → {"self"}；`a.b.c` → {"a"}。
    只取根，因为黑名单是按模块名写的。
    """
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            base = n
            while isinstance(base, ast.Attribute):
                base = base.value
            if isinstance(base, ast.Name):
                out.add(base.id)
    return out


def _idx_defs(sources):
    """{函数名: [(模块名, FunctionDef)]}。

    跨模块按**函数名**索引，不按 import 关系——这个项目的私有函数名全带前缀，
    全仓唯一。同名多定义不猜，直接报歧义（见 `_closure_model_refs`）。
    """
    idx = {}
    for mod, src in sources.items():
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef):
                idx.setdefault(n.name, []).append((mod, n))
    return idx


def _returns_of_node(fn):
    """收集一个函数里所有 `return` 能交出来的字符串常量。

    走 **Return 的子树**，不走整个函数体：`check_action == "retry"` 这种比较用的
    字符串不是出口，收进来会误报成「多了一个出口」。走子树同时能正确处理三元
    return——`route_after_check` 的 `return by if by in ("knowledge","lookup") else "plan"`
    两个分支都在 Return 下面，能完整展开成三个出口。

    已知局限：若写成 `return by if by in ("a","b") else "plan"` 而 a/b 不是节点名，
    这里会把它们当出口报 missing。报错是对的——说明路由规则要人工再过一遍。
    """
    out = set()
    for n in ast.walk(fn):
        if not isinstance(n, ast.Return) or n.value is None:
            continue
        for sub in ast.walk(n.value):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                out.add(sub.value)
    return out


def _func_returns(idx, fname):
    """按函数名取 return 集合；同名多定义返回 None（歧义，由调用方报）。"""
    cands = idx.get(fname) or []
    if len(cands) != 1:
        return None
    return _returns_of_node(cands[0][1])


def _route_tables(build_tree):
    tables = {}
    for n in build_tree.body:
        if not isinstance(n, ast.Assign):
            continue
        if len(n.targets) != 1 or not isinstance(n.targets[0], ast.Name):
            continue
        name = n.targets[0].id
        if not name.startswith("ROUTE_"):
            continue
        try:
            value = ast.literal_eval(n.value)
        except ValueError:
            continue
        if isinstance(value, dict):
            tables[name] = value
    return tables


def _edges(build_tree, idx):
    """把 add_edge / add_conditional_edges 展开成 (src, dst) 对。

    条件边用「路由函数实际 return 的常量」，不用 `TBL.values()`：表只是声明，
    实际落点由函数决定。拿不到 return 集合的记进 unresolved，不静默。
    """
    pairs, unresolved = [], []
    for n in ast.walk(build_tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        if n.func.attr == "add_edge" and len(n.args) >= 2:
            a, b = n.args[0], n.args[1]
            if isinstance(a, ast.Constant) and isinstance(b, ast.Constant):
                pairs.append((a.value, b.value))
        elif n.func.attr == "add_conditional_edges" and len(n.args) >= 3:
            src, fn = n.args[0], n.args[1]
            if not (isinstance(src, ast.Constant) and isinstance(fn, ast.Name)):
                continue
            rets = _func_returns(idx, fn.id)
            if rets is None:
                unresolved.append((src.value, fn.id))
                continue
            for dst in rets:
                pairs.append((src.value, dst))
    return pairs, unresolved


def _closure_model_refs(idx, entry="verify", depth=CLOSURE_DEPTH):
    """从 entry 出发跨模块追调用，返回 (命中的模型根名, 追到的函数, 歧义, 未查)。

    只追「Call 的 func 是裸函数名」这一种，`obj.method()` 不追——跨模块对象追不动，
    也容易把 `trace.emit` 之类误报成外部依赖。

    未查 = 以 `_` 开头（项目私有函数约定）但全仓找不到定义，或同名多定义。
    内建函数进 `_BUILTINS`，不算未查。
    """
    hits, seen, ambiguous, missing = set(), set(), set(), set()
    frontier = [entry]
    for _ in range(depth + 1):
        nxt = []
        for fname in frontier:
            if fname in seen or fname in ambiguous:
                continue
            cands = idx.get(fname) or []
            if not cands:
                if fname != entry and fname.startswith("_") and fname not in _BUILTINS:
                    missing.add(fname)
                continue
            if len(cands) > 1:
                ambiguous.add(fname)
                continue
            seen.add(fname)
            hits |= (_root_names(cands[0][1]) & MODEL_ROOTS)
            for n in ast.walk(cands[0][1]):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                    nxt.append(n.func.id)
        frontier = nxt
    return hits, seen, ambiguous, missing


def check_topology(sources):
    """纯判定：返回 (broken, unchecked)，两个列表都空才是通过。

    - broken：不变量被破坏，exit 2
    - unchecked：这一项没查到，不能当通过，exit 3

    抽成纯函数是为了能测——一个只会说「一致」的闸，和没有是一样的。
    """
    broken, unchecked = [], []

    build_src = sources.get("build.py")
    if build_src is None:
        return [], ["未查：读不到 build.py"]
    try:
        build_tree = ast.parse(build_src)
    except SyntaxError as e:
        return [], ["未查：build.py 解析失败（%s）" % e]

    idx = _idx_defs(sources)
    tables = _route_tables(build_tree)

    # 不变量 3：声明 == 实现。
    for tname, fname in ROUTE_PAIRS:
        if tname not in tables:
            unchecked.append("未查：build.py 里找不到 %s" % tname)
            continue
        rets = _func_returns(idx, fname)
        if rets is None:
            unchecked.append("未查：拿不到 %s 的唯一 return 集合（缺失或同名多定义）" % fname)
            continue
        decl = set(tables[tname])
        dead, lack = decl - rets, rets - decl
        if dead:
            broken.append(
                "不变量3 破：%s 声明了 %s 从不返回的出口 %r——死键开着一条不该走的路"
                % (tname, fname, sorted(dead))
            )
        if lack:
            broken.append(
                "不变量3 破：%s 返回 %r 但 %s 没声明——langgraph 会把返回值直接当节点名，静默照跑"
                % (fname, sorted(lack), tname)
            )
        if decl != set(tables[tname].values()):
            broken.append(
                "不变量3 破：%s 不是恒等映射 %r"
                % (tname, {k: v for k, v in tables[tname].items() if k != v})
            )

    pairs, unresolved = _edges(build_tree, idx)
    for src, fname in unresolved:
        unchecked.append("未查：%s 的条件边用了 %s，拿不到 return 集合" % (src, fname))

    plan_out = {dst for src, dst in pairs if src == "plan"}
    finalize_in = {src for src, dst in pairs if dst == "finalize"}

    # 不变量 1
    if "finalize" in plan_out:
        broken.append(
            "不变量1 破：plan 有一条可达 finalize 的边——绕过 verify，"
            "而 final 只有 verify 写（D-7 的原始形态）"
        )
    if "verify" not in plan_out:
        broken.append("不变量1 破：plan 没有通向 verify 的边——预算/时间耗尽时结论无处物化")

    # 不变量 2
    extra = finalize_in - {"verify"}
    if extra:
        broken.append("不变量2 破：finalize 的入边除 verify 外还有 %r" % (sorted(extra),))
    if "verify" not in finalize_in:
        broken.append("不变量2 破：finalize 没有来自 verify 的入边，图走不到终点")

    # 不变量 4
    hits, seen, ambiguous, missing = _closure_model_refs(idx)
    if "verify" not in seen:
        unchecked.append("未查：全仓找不到唯一的 def verify")
    else:
        lost = REQUIRED_IN_VERIFY_CLOSURE - seen
        if lost:
            unchecked.append(
                "未查：verify 闭包没追到 %r——追踪断了，不能据此判定「无模型调用」"
                % (sorted(lost),)
            )
        if ambiguous:
            unchecked.append("未查：闭包里这些函数同名多定义 %r" % (sorted(ambiguous),))
        if missing:
            unchecked.append("未查：闭包里这些私有函数找不到定义 %r" % (sorted(missing),))
        if hits:
            broken.append(
                "不变量4 破：verify 闭包出现模型/网络根名 %r（追到 %d 个函数 %r）——"
                "verify 一旦要钱，「跳过 check 保留 verify」的论证就反过来"
                % (sorted(hits), len(seen), sorted(seen))
            )

    # 附加：claims.py 是纯判定模块，不应依赖网络/模型客户端
    claims_src = sources.get("claims.py")
    if claims_src is None:
        unchecked.append("未查：读不到 claims.py")
    else:
        try:
            claims_tree = ast.parse(claims_src)
        except SyntaxError as e:
            unchecked.append("未查：claims.py 解析失败（%s）" % e)
        else:
            bad = set()
            for n in ast.walk(claims_tree):
                if isinstance(n, ast.Import):
                    bad |= {a.name.split(".")[0] for a in n.names} & MODEL_ROOTS
                elif isinstance(n, ast.ImportFrom) and n.module:
                    bad |= {n.module.split(".")[0]} & MODEL_ROOTS
            if bad:
                broken.append(
                    "不变量4 破：claims.py import 了 %r——判定模块不该有网络/模型依赖"
                    % (sorted(bad),)
                )

    return broken, unchecked


def _graph_sources():
    """app/graph/*.py 全部源码（不含 __pycache__）。"""
    out = {}
    for p in sorted(GRAPH_DIR.glob("*.py")):
        s = _load(p)
        if s is not None:
            out[p.name] = s
    return out


def main(argv):
    verbose = "--verbose" in argv
    sources = _graph_sources()
    if not sources:
        print("未看守：app/graph 下读不到任何 .py")
        return 3

    broken, unchecked = check_topology(sources)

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
        idx = _idx_defs(sources)
        build_tree = ast.parse(sources["build.py"])
        pairs, _ = _edges(build_tree, idx)
        print("plan 可达: %s" % ", ".join(sorted({d for s, d in pairs if s == "plan"})))
        print("finalize 入边: %s" % ", ".join(sorted({s for s, d in pairs if d == "finalize"})))
        for tname, fname in ROUTE_PAIRS:
            rets = _func_returns(idx, fname) or set()
            print("%s == %s: 是（%d 个出口）" % (tname, fname, len(rets)))
        _, seen, _, _ = _closure_model_refs(idx)
        print("verify 闭包（%d 个函数，跨 %d 个模块）: %s"
              % (len(seen), len({m for m, _ in sum(
                  (idx[f] for f in seen if f in idx), [])}), ", ".join(sorted(seen))))
        print("verify 闭包内模型根名: 无")

    print("一致。四条不变量都成立，verify 闭包已追到 %d 个函数。"
          % len(_closure_model_refs(_idx_defs(sources))[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
