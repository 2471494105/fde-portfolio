"""闸：claims 契约里的「内容型字段」必须在人可见的正文里有落点。

为什么需要这条闸：2026-12-01 A4 第 2 轮判红，根因是模型把三种缺陷的率写成
一条 text + items，而 `_render_claims` 只渲 text/advice，items 整个丢掉——
契约层（multi_ok）全绿、正文层判缺。当时 863 条单测没一条发现它，因为
单测只测"渲染长什么样"，不测"契约里的内容有没有全落地"。

依据（一手）：Anthropic《Building effective agents》把 transparency 列为
agent 设计三原则之一，ACI 要靠 thorough tool documentation and testing；
证据留在系统里、人看不见，等于违反了这条原则。

判法两条：

1. **落点**：构造一份把每个内容型字段都填满的结论，渲染后逐字段断言值出现。
   抓的是"表里有的字段没落地"——A4 那次就是这个形状（items 有值，正文没有）。
2. **源码消费**：扫 `_render_claims` 这个函数体，断言它确实读了 CONTENT 里的
   每个字段名。抓的是"有人把渲染分支删了但数据还在"——落点测试用的是同一份数据，
   分支删了它也红，但只有这条能指出"是渲染函数不再读这个字段"。

**这条闸抓不到的**：契约新增一个字段、却既没加进 CONTENT 也没加进渲染——
落点测试不知道它存在。那一类只能靠评审，规矩写在 DOC-117：
新增 claim 字段时，同一个提交里必须决定它是否进正文，并同步 CONTENT 表。

失效条件：渲染迁到别的模块，或 claim 变量改名（源码扫描按 `_render_claims`
函数体内的 `.get("<字段>")` 写法，换写法就扫不到，那时第 2 条会空转）。
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.graph.claims import _render_claims  # noqa: E402

# 必须出现在正文里的字段：读者看到的观点要么来自 text，要么来自 items。
CONTENT = ("text", "items")
# 只供核验的字段：数值、单位、引文、算式——正文已经用 text 表达，核验靠它们。
VERIFY = ("value", "unit", "quote", "expr", "range")
# 产出出处标记的字段：渲染成 [工具名] / [无出处]，值本身不进正文。
MARK = ("ref",)

CLAIMS_PY = ROOT / "app" / "graph" / "claims.py"


def _render_reads():
    """`_render_claims` 函数体里实际读到的 claim 字段名（ast 扫）。

    只扫这一个函数：整模块扫会把 evidence 记录的同名变量（`for c in cands`）
    误当成 claim 字段——2026-12-01 实测扫出 `sig` / `value_max` 两个假字段。
    """
    tree = ast.parse(CLAIMS_PY.read_text(encoding="utf-8"))
    seen = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "_render_claims"):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            if not (isinstance(f, ast.Attribute) and f.attr == "get"):
                continue
            if not (isinstance(f.value, ast.Name) and f.value.id == "c"):
                continue
            if sub.args and isinstance(sub.args[0], ast.Constant):
                seen.add(sub.args[0].value)
    return seen


def _sample_doc():
    return {
        "conclusion": "1号工位误判率偏高，指向镜头/防护窗污染",
        "claims": [
            {"text": "三种缺陷的误判率分别是", "ref": "inspect_device#defect.groups",
             "items": [{"key": "污渍", "field": "rate", "value": 0.0667},
                       {"key": "尺寸超差", "field": "rate", "value": 0},
                       {"key": "凹坑", "field": "rate"}]},
            {"text": "1号工位误判率 19.8%", "ref": "inspect_device#defect.groups[0].rate"},
            {"text": "产线登记为 3号线", "ref": ""},
        ],
        "advice": ["先清洁镜头再复测", "把 11-06 前后的标定记录调出来"],
    }


def _check_landing():
    doc = _sample_doc()
    text = _render_claims(doc)
    fails = []
    if doc["conclusion"] not in text:
        fails.append("conclusion 没落进正文")
    for c in doc["claims"]:
        if c["text"] not in text:
            fails.append(f"claim.text 没落进正文：{c['text']}")
        for it in c.get("items") or []:
            if it["key"] not in text:
                fails.append(f"items.key 没落进正文：{it['key']}")
            if it.get("value") is not None:
                from app.graph.claims import _fmt_num
                if _fmt_num(it["value"]) not in text:
                    fails.append(f"items.value 没落进正文：{it['key']}={it['value']}")
        if c["ref"] == "" and "[无出处]" not in text:
            fails.append("没有 ref 的 claim 没有 [无出处] 标记")
    for a in doc["advice"]:
        if a not in text:
            fails.append(f"advice 没落进正文：{a}")
    return fails


def _check_source_consumes():
    reads = _render_reads()
    missing = [f for f in CONTENT if f not in reads]
    if missing:
        return [f"_render_claims 不再读这些内容型字段：{missing}（正文会少东西）"]
    return []


def main():
    fails = _check_landing() + _check_source_consumes()
    if fails:
        print("[FAIL] claims 渲染契约：")
        for f in fails:
            print("  -", f)
        return 1
    print(f"[OK] 内容型字段 {len(CONTENT)} 个都有落点，且 _render_claims 仍在读它们")
    return 0


if __name__ == "__main__":
    sys.exit(main())
