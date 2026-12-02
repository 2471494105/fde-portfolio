# -*- coding: utf-8 -*-
"""字段归属闸：State 里每个字段都必须说清"它属于哪一类"，没有归属就红。

为什么要有这个文件
------------------
`state.py` 里其实并存着两套机制：22 个字段在 `RESET_EACH_TURN` 里（每轮清零），
5 个带 reducer（跨轮累积）。剩下 12 个既不在表里也不累积——它们"靠单一节点
每轮全量写"来保证不污染本轮。第三套机制**没有登记处**，靠人记得。

真实风险不是现在这 12 个，是**第 13 个**：`understand` 一旦加一条早退分支
（超时、规则命中直接 return 部分字段），那批字段立刻跨轮污染，而所有指标全绿
——只有人逐字读结论才看得出"这一轮答的不是同一件事"。表存在的理由正是
"不依赖人记得加"，两套机制并存等于同时说"靠表"和"靠自觉"。

依据 CPython 文档（typing）：

    "The Python runtime does not enforce function and variable type annotations."

    "At runtime 'TypedDict instances' are simply dicts. … This expectation is
     not checked at runtime"

    "By default, a TypedDict is open, meaning that it may contain additional
     keys at runtime beyond those defined in the class body."

也就是说 State 的声明在运行期**不提供**任何"字段都归过类"的保证：新增一个键
就是 dict 又多一个键，谁都不会叫。这条闸补的就是这个保证。

判据（四条，都硬）
------------------
1. State 的每个字段必须恰好属于一类：
     每轮重置（在 `RESET_EACH_TURN`）/ 累积 reducer（注解是 `Annotated`）/
     单一写入者（`SINGLE_WRITER` 里登记了写入节点）/ 外部注入（`EXTERNAL_FIELDS`）。
   未归类 → 红。
2. 一个字段不许同时属于两类。半年前那批"一个键装几种钱"的教训同样适用：
   归属重叠意味着两个机制都在管它，改一个忘一个就是静默分叉。
3. `RESET_EACH_TURN` 里出现、但 State 没声明的键 → 红。表比 schema 宽时，
   那几行永远不会生效，删字段的人也不会知道表里还有它。
4. `SINGLE_WRITER` 登记的节点必须真的写它：AST 扫该函数体的 dict 字面量键
   与 `x["字段"] = …` 赋值，扫不到 → 红。防"登记了一个早就不写它的节点"——
   那等于把判据写在注释里。

为什么用 AST 读、不 import
--------------------------
CI 的 gates job 只装标准库（见 `.github/workflows/ci.yml`），import `app.*`
会直接挂在缺依赖上。AST 还能在"语法坏掉"时指名道姓报行号，比 traceback 好读。

反证（三条都真跑过，见 `scripts/prove_gates.py` 的 TABLE）
----------------------------------------------------------
1. 往 State 加 `probe_unregistered: int`、四处都不登记 → 红，点名该字段。
2. 从 `understand` 的 return 里删掉 `"intent_conf"` → 红，报"登记了没写"。
3. 把 `stop_reason` 同时加进 `SINGLE_WRITER`（它已在 RESET_EACH_TURN 里）
   → 红，报"一个字段两个归属"。

用法
----
    python scripts/check_state_fields.py
    python scripts/check_state_fields.py --json
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]        # fde-diagnosis-agent
STATE_PY = ROOT / "app" / "graph" / "state.py"
NODES_PY = ROOT / "app" / "graph" / "nodes.py"
BUILD_PY = ROOT / "app" / "graph" / "build.py"

# 「单一写入者」登记册：字段 → (写入它的节点函数名, 一份文件)。
#
# 这张表**只给闸用**，运行时没有任何代码读它——放 `state.py` 里会让人以为
# 它和 `RESET_EACH_TURN` 一样参与运行，而它不是：真正的写入各节点自己干。
# 判据第 4 条会去扫那个函数体，所以登记一个不写的节点会当场红。
#
# 为什么这些字段可以不入 RESET_EACH_TURN：它们的写入节点**每轮都会写全量**
# （`intake` 必写 device_id / turn；`understand` 只有一条 return）。
# 一旦哪个节点出现早退分支，第 4 条判据不红——它会红在"登记了没写"上，
# 因为早退那条 return 里根本没有这个键。这就是这张表真正在守的东西。
SINGLE_WRITER = {
    "state_ver": ("intake", NODES_PY),
    "device_id": ("intake", NODES_PY),
    "turn": ("intake", NODES_PY),
    "intent": ("understand", NODES_PY),
    "device_ids": ("understand", NODES_PY),
    "missing": ("understand", NODES_PY),
    "param_names": ("understand", NODES_PY),
    "intent_reason": ("understand", NODES_PY),
    "intent_conf": ("understand", NODES_PY),
    "intent_note": ("understand", NODES_PY),
    "last_question": ("ask_user", NODES_PY),
}

# 外部注入：不由任何节点写，由图的入口调用方直接放进第一次 invoke 的入参。
# 所以判据扫的是 `build.run()` 里 `init = {…}` 的字面量键，不是某个节点的 return。
EXTERNAL_FIELDS = {
    "user_msg": "build.run() 的 init 入参",
}


def _ann_is_annotated(node) -> bool:
    """注解是不是 `Annotated[...]`（含 `typing.Annotated[...]` 的写法）。"""
    if not isinstance(node, ast.Subscript):
        return False
    base = node.value
    if isinstance(base, ast.Name):
        return base.id == "Annotated"
    if isinstance(base, ast.Attribute):
        return base.attr == "Annotated"
    return False


def _state_fields(src: str) -> tuple[dict[str, bool], list[str]]:
    """State 的 {字段名: 是否带 Annotated}；第二个返回值是解析问题清单。"""
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "State":
            out: dict[str, bool] = {}
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    out[item.target.id] = _ann_is_annotated(item.annotation)
            return out, []
    return {}, ["找不到 class State"]


def _dict_keys(src: str, var_name: str) -> tuple[set[str], list[str]]:
    """模块级 `var_name = {…}` 的字符串键集合。"""
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == var_name for t in node.targets):
            if isinstance(node.value, ast.Dict):
                return ({k.value for k in node.value.keys
                         if isinstance(k, ast.Constant) and isinstance(k.value, str)}, [])
            return set(), [f"{var_name} 不是 dict 字面量，读不出键"]
    return set(), [f"找不到 {var_name}"]


def _written_keys(path: Path, func_name: str) -> tuple[set[str], list[str]]:
    """某个函数写了哪些字段键：dict 字面量的键 + `x["字段"] = …` 的键。

    只扫函数体，不扫它调用的辅助函数——`**fresh_reset_values()` 那种 unpack
    不进这里（它的键属于 RESET_EACH_TURN，由判据 1 单独认）。
    局限：如果将来有人把 `understand` 的 return 改成 `return _out` 这类
    先拼后返的写法，这里会扫不到而误报。届时应把登记改成真实写法，
    而不是放宽这条判据——放宽之后它就不再回答"这个节点还写不写它"了。
    """
    if not path.exists():
        return set(), [f"找不到 {path.name}"]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            keys: set[str] = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Dict):
                    keys |= {k.value for k in sub.keys
                             if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                elif isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) \
                                and isinstance(t.slice.value, str):
                            keys.add(t.slice.value)
            return keys, []
    return set(), [f"找不到函数 {func_name}()"]


def _init_keys(path: Path, func_name: str = "run") -> tuple[set[str], list[str]]:
    """`build.run()` 里 `init = {…}` 的键：外部注入字段的实际来源。"""
    if not path.exists():
        return set(), [f"找不到 {path.name}"]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "init" for t in sub.targets):
                    if isinstance(sub.value, ast.Dict):
                        return ({k.value for k in sub.value.keys
                                 if isinstance(k, ast.Constant) and isinstance(k.value, str)}, [])
            return set(), [f"{func_name}() 里找不到 init = {{…}}"]
    return set(), [f"找不到函数 {func_name}()"]


def audit() -> dict:
    notes: list[str] = []
    if not STATE_PY.exists():
        return {"ok": False, "fatal": f"找不到 {STATE_PY}", "rows": [], "notes": notes}

    state_src = STATE_PY.read_text(encoding="utf-8")
    fields, err = _state_fields(state_src)
    notes += err
    reset, err2 = _dict_keys(state_src, "RESET_EACH_TURN")
    notes += err2

    # 外部注入的实际来源：build.py 的 init
    ext_keys, err3 = _init_keys(BUILD_PY)
    notes += err3

    rows = []
    for name, has_reducer in sorted(fields.items()):
        owners = []
        if name in reset:
            owners.append("reset")
        if has_reducer:
            owners.append("reducer")
        if name in SINGLE_WRITER:
            owners.append("single_writer")
        if name in EXTERNAL_FIELDS:
            owners.append("external")
        row = {"field": name, "owners": owners}
        if len(owners) > 1:
            row["problem"] = "一个字段两个归属：" + " / ".join(owners)
        elif not owners:
            row["problem"] = "没有归属：不在 reset 表、没有 reducer、也没登记写入者"
        rows.append(row)

    # 判据 3：表比 schema 宽
    dead = sorted(reset - set(fields))

    # 判据 4：登记的写入者要真的写
    unwritten = []
    for name, (func, path) in SINGLE_WRITER.items():
        if name not in fields:
            unwritten.append({"field": name, "why": "登记在 SINGLE_WRITER，但 State 没声明"})
            continue
        keys, werr = _written_keys(path, func)
        if werr:
            unwritten.append({"field": name, "why": werr[0]})
        elif name not in keys:
            unwritten.append({"field": name, "why": f"{func}() 的 return/赋值里没有这个键"})

    # 外部注入也要能指到实处
    for name, where in EXTERNAL_FIELDS.items():
        if name in fields and ext_keys and name not in ext_keys:
            unwritten.append({"field": name, "why": f"登记为「{where}」，但 run() 的 init 里没有它"})

    problems = ([r for r in rows if r.get("problem")] +
                [{"field": d, "problem": f"在 RESET_EACH_TURN 里，但 State 没声明"} for d in dead] +
                [{"field": u["field"], "problem": u["why"]} for u in unwritten])
    return {"ok": not problems, "rows": rows, "dead_reset": dead,
            "unwritten": unwritten, "problems": problems, "notes": notes,
            "counts": {
                "fields": len(fields),
                "reset": len(reset & set(fields)),
                "reducer": sum(1 for v in fields.values() if v),
                "single_writer": len(SINGLE_WRITER),
                "external": len(EXTERNAL_FIELDS),
            }}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="State 每个字段都必须有归属")
    ap.add_argument("--json", action="store_true", help="机器可读")
    args = ap.parse_args(argv)

    res = audit()
    if res.get("fatal"):
        print(f"!! {res['fatal']}")
        return 2

    c = res["counts"]
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(f"State 字段 {c['fields']} 个")
        print(f"  每轮重置（RESET_EACH_TURN） {c['reset']}")
        print(f"  累积 reducer（Annotated）    {c['reducer']}")
        print(f"  单一写入者（SINGLE_WRITER）  {c['single_writer']}")
        print(f"  外部注入（EXTERNAL_FIELDS）  {c['external']}")
        for n in res["notes"]:
            print(f"  !! {n}")
        if res["problems"]:
            print(f"\n[FAIL] {len(res['problems'])} 处没有归属或归属不成立：")
            for p in res["problems"]:
                print(f"  - {p['field']}：{p['problem']}")
            print("\n  怎么修：加进 RESET_EACH_TURN（每轮清零）/ 给它 Annotated reducer"
                  "（跨轮累积）/ 在 SINGLE_WRITER 登记写入节点（单节点每轮全量写）。")
            return 1
    if not res["ok"]:
        return 1
    if not args.json:
        print("\n[OK] 每个字段都有且只有一个归属")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
