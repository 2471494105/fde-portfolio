"""闸之间不许重判：同一个受判对象，只许一道闸声明。

为什么（2026-12-13，`DOC-187` P0）
---------------------------------
`DOC-187` 把 49 道闸分了环，但只分了「在哪跑」，没分「判什么」。于是同一个病会以两道闸的
形式出现：一道判「这张表有没有人认领」，另一道也判「这张表登记了没有」——两次红、两个人修、
一个事实。这就是本仓库的「两把尺子判同一件事」。

机器判不出语义上是否重判，只能判**声明的受判对象是否撞车**。所以门籍里加了第八个字段
`judges`（形如 `client_table:claimed`：被判决的实体 + 维度），本闸把它按对象归类，
同一个键出现两次就报出来。

三件事一起查（P3 批 2 起）
--------------------------
1. **撞车**：同一 `实体:维度` 被 ≥2 道闸声明。
2. **转发是否落地**：薄壳写 `delegate:<闸>#<节>`，那一道闸必须真的有门籍，且它的
   `judges` 里真有一节叫这个名字。壳指错一节，等于这道闸在库里没有一环管着它。
3. **节名对不对**：聚合闸的 `judges` 是**列表**（一节一把尺子），列表里的节名要与代码里
   真实的节清单一致——`SECTIONS` 元组或 docstring 的编号清单。改了节名没改门籍，
   这里会红。

一手依据
--------
- Google SRE《Monitoring Distributed Systems》：「Every page should be actionable.」
  「If a page merely merits a robotic response, it shouldn't be a page.」同一件事响两次，
  第二次必然是机器式响应——人只会照着上次的处理方式再来一遍。
- Kubernetes《test/e2e》：「the test must be owned by one and only one SIG」。
  抄它的意思：一个受判对象，只许一个闸做主。
- 本仓库 `DOC-170` 的「两把尺子判同一件事」静态闸（`check_dual_rulers.py`）判的是**评测用例**，
  本闸判的是**闸之间**——两者不互替。

退出码：0 没有撞车、转发都落地、节名都对得上 / 1 有一处不成立。

失效条件
--------
- 只能查「声明相同」。两道闸声明不同的键、实际判同一件事，本闸看不见——这一层只能靠分类的人读一遍。
- 节名核对只认两种写法：模块级 `SECTIONS = (...)` 字面量、docstring 里 `1. xxx` 这类编号清单。
  用别的写法声明节（例如运行时拼出来的表）的聚合闸，只能核到「壳指的那一节有没有被声明」。
- 未分类的闸没有 `judges`，本闸对它们一无所知（只打印条数）。
- 如果某个对象确实需要两道闸（例如写侧与读侧），正确做法是把键拆成两个维度
  （`x:write` / `x:read`），而不是给同一键放行——放行就等于把重复合法化。
"""

from __future__ import annotations

import ast
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from scripts import gate_manifest as gm
except ImportError:  # 以脚本方式跑
    sys.path.insert(0, str(ROOT / "scripts"))
    import gate_manifest as gm  # type: ignore[no-redef]

# docstring 里的节清单写成 `1. \`docs_index\`  —— 一句说明`（`check_docs.py`）或
# `1. seed_coverage`（`check_schema.py`）。两种都认。
_NUMBERED = re.compile(r"^\s*\d+\.\s*`?([a-z_][a-z0-9_]*)`?(?=[\s`—-]|$)", re.M)

DELEGATE = "delegate:"


def judges_of(gate: dict) -> list[str]:
    """门籍里的受判对象，一律当列表看。聚合闸写列表，单闸写一个字符串。"""
    value = gate.get("judges")
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v.strip()]
    return []


def code_sections(rel: str) -> list[str] | None:
    """聚合闸代码里真实的节清单。认不出就返回 None（不装作核对过）。"""
    src = (ROOT / rel).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "SECTIONS" in names:
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                break
            if isinstance(value, (tuple, list)):
                names = [v for v in value if isinstance(v, str)]
                if len(names) == len(value):  # 纯字符串元组，如 check_sync
                    return names
                # (节名, 函数) 对，如 check_docs 的 SECTIONS
                pairs = [v[0] for v in value
                         if isinstance(v, tuple) and len(v) >= 2 and isinstance(v[0], str)]
                if len(pairs) == len(value):
                    return pairs
            break
    names = _NUMBERED.findall(ast.get_docstring(tree) or "")
    return names or None


def main() -> int:
    gates, unclassified = gm.load()
    by_path = {g["path"]: g for g in gates}
    by_judges: dict[str, list[dict]] = defaultdict(list)
    shells: list[dict] = []
    rulers = 0
    for g in gates:
        for key in judges_of(g):
            # 薄壳（判据在聚合闸某一节里，文件只为旧路径保留）声明 `delegate:<闸>#<节>`。
            # 它们不参与撞车统计：否则 27 个壳会和 1 个聚合闸假装成 27 次「两把尺子」。
            if key.startswith(DELEGATE):
                shells.append(g)
                continue
            by_judges[key].append(g)
            rulers += 1

    dup = {k: v for k, v in by_judges.items() if len(v) > 1}
    print(f"[gate_claims] 有门籍 {len(gates)} 道 / 受判对象 {len(by_judges)} 个"
          f"（声明 {rulers} 条）/ 薄壳（转发）{len(shells)} 道 / 未分类 {len(unclassified)} 道")

    bad = 0
    for key, group in sorted(dup.items()):
        names = "、".join(f"{g['label']}（{g['path']}）" for g in group)
        print(f"  [黄] {key} 被 {len(group)} 道闸声明：{names}")
        bad += 1

    # ① 壳转发的目标必须真有门籍；② 目标真声明了这一节。
    by_target: dict[str, list[str]] = defaultdict(list)
    for g in shells:
        target = judges_of(g)[0][len(DELEGATE):].split("#", 1)[0]
        by_target[target].append(g["path"])
    pending: dict[str, int] = defaultdict(int)
    for target, paths in sorted(by_target.items()):
        print(f"  转发 → {target}：{len(paths)} 道壳（" +
              "、".join(p.split("/")[-1][:-3] for p in sorted(paths)) + "）")
        if f"scripts/{target}.py" not in by_path:
            pending[target] = len(paths)

    for g in shells:
        key = judges_of(g)[0]
        target, _, section = key[len(DELEGATE):].partition("#")
        if target in pending:
            continue  # 分类期：目标还没门籍，只提示一次（下面统一打）
        declared = {j.split(":", 1)[1] for j in judges_of(by_path[f"scripts/{target}.py"])}
        if not section:
            print(f"  [黄] {g['path']} 的 judges 少了 #节名：{key!r}")
            bad += 1
        elif section not in declared:
            print(f"  [黄] {g['path']} 转发给 {target}#{section}，"
                  f"但那道闸没声明这一节（它声明的是 {'、'.join(sorted(declared))}）")
            bad += 1

    if pending:
        for target, n in sorted(pending.items()):
            print(f"  [提示] {n} 道壳转发给 {target}，它还没门籍——P3 后面几批补上；"
                  "补上之前这些壳判的节不在任何一环里")

    # ③ 聚合闸声明的节 vs 代码里真实的节。
    for g in gates:
        keys = [k for k in judges_of(g) if not k.startswith(DELEGATE)]
        if len(keys) < 2:
            continue
        declared = [k.split(":", 1)[1] for k in keys]
        truth = code_sections(g["path"])
        if truth is None:
            print(f"  [提示] {g['path']} 声明了 {len(declared)} 节，但代码里读不出节清单，"
                  "只核了壳，没核节名")
            continue
        missing = [s for s in truth if s not in declared]
        extra = [s for s in declared if s not in truth]
        if missing or extra:
            print(f"  [黄] {g['path']} 的节清单与代码对不上：" +
                  (f"门籍漏了 {'、'.join(missing)}；" if missing else "") +
                  (f"门籍多了 {'、'.join(extra)}；" if extra else "") +
                  "改节名要同时改门籍与转发它的壳")
            bad += 1

    if not bad:
        tail = f"；薄壳目标待补 {len(pending)} 个（见上，P3 补完即消失）" if pending else "，壳与节名都对得上"
        print(f"  [OK] 没有两道闸声明同一个受判对象{tail}")
        return 0
    print(f"  问题 {bad} 处。撞车要么合并成一道、要么把键拆成两个维度——"
          "放行等于把重复合法化。")
    return 1


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# ring=0 且 severity=warn：新规矩先只报不拦（OpenShift：release-informing → release-blocking），
# 跑满一批、撞车判据被实际用过再谈晋升。budget_s=60 是 Bazel 的 small→short 档，
# 实测 0.2 s（只读 AST）。失效条件：闸数涨到几百道后 AST 全扫会超 60 s，那时按目录分片。
GATE = {
    "label": "闸之间不重判",
    "judges": "gate:claim_collision",
    "ring": 0,
    "deps": "none",
    "severity": "warn",
    "owner": "scripts/",
    "promotion": "informing",
    "budget_s": 60,
}
