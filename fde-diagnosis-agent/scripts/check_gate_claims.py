"""闸之间不许重判：同一个受判对象，只许一道闸声明。

为什么（2026-12-13，`DOC-187` P0）
---------------------------------
`DOC-187` 把 49 道闸分了环，但只分了「在哪跑」，没分「判什么」。于是同一个病会以两道闸的
形式出现：一道判「这张表有没有人认领」，另一道也判「这张表登记了没有」——两次红、两个人修、
一个事实。这就是本仓库的「两把尺子判同一件事」。

机器判不出语义上是否重判，只能判**声明的受判对象是否撞车**。所以门籍里加了第八个字段
`judges`（形如 `client_table:claimed`：被判决的实体 + 维度），本闸把它按对象归类，
同一个键出现两次就报出来。

一手依据
--------
- Google SRE《Monitoring Distributed Systems》：「Every page should be actionable.」
  「If a page merely merits a robotic response, it shouldn't be a page.」同一件事响两次，
  第二次必然是机器式响应——人只会照着上次的处理方式再来一遍。
- Kubernetes《test/e2e》：「the test must be owned by one and only one SIG」。
  抄它的意思：一个受判对象，只许一个闸做主。
- 本仓库 `DOC-170` 的「两把尺子判同一件事」静态闸（`check_dual_rulers.py`）判的是**评测用例**，
  本闸判的是**闸之间**——两者不互替。

退出码：0 没有撞车 / 1 有撞车（同一 `judges` 键被 ≥2 道闸声明）。
本闸门籍标 `severity="warn"`、`promotion="informing"`：新规矩先只报不拦，跑满一批再谈晋升。

失效条件
--------
- 只能查「声明相同」。两道闸声明不同的键、实际判同一件事，本闸看不见——这一层只能靠分类的人读一遍。
- 未分类的闸没有 `judges`，本闸对它们一无所知（只打印条数）。
- 如果某个对象确实需要两道闸（例如写侧与读侧），正确做法是把键拆成两个维度
  （`x:write` / `x:read`），而不是给同一键放行——放行就等于把重复合法化。
"""

from __future__ import annotations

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


def main() -> int:
    gates, unclassified = gm.load()
    by_judges: dict[str, list[dict]] = defaultdict(list)
    shells: list[dict] = []
    for g in gates:
        key = g.get("judges")
        if not isinstance(key, str) or not key.strip():
            continue
        # 薄壳（判据在聚合闸某一节里，文件只为旧路径保留）声明 `delegate:<闸>#<节>`。
        # 它们不参与撞车统计：否则 27 个壳会和 1 个聚合闸假装成 27 次「两把尺子」。
        if key.startswith("delegate:"):
            shells.append(g)
            continue
        by_judges[key].append(g)

    dup = {k: v for k, v in by_judges.items() if len(v) > 1}
    print(f"[gate_claims] 有门籍 {len(gates)} 道 / 真判事的受判对象 {len(by_judges)} 个 / "
          f"薄壳（转发）{len(shells)} 道 / 未分类 {len(unclassified)} 道（它们没有 judges）")

    bad = 0
    if dup:
        for key, group in sorted(dup.items()):
            names = "、".join(f"{g['label']}（{g['path']}）" for g in group)
            print(f"  [黄] {key} 被 {len(group)} 道闸声明：{names}")
        bad += len(dup)

    # 薄壳必须指向一道真的有门籍的闸，否则「转发」是转发给空气。
    # 分类期例外：聚合闸（check_schema / check_eval / check_sync）要等 P3 后面几批才写门籍，
    # 这段时间只提示、不判黄；补完它们，这行提示会自己消失。
    known = {g["path"] for g in gates}
    by_target: dict[str, list[str]] = defaultdict(list)
    pending: dict[str, int] = defaultdict(int)
    for g in shells:
        target = g["judges"][len("delegate:"):].split("#", 1)[0]
        by_target[target].append(g["path"])
        if f"scripts/{target}.py" not in known:
            pending[target] += 1
            bad += 1

    for target, paths in sorted(by_target.items()):
        print(f"  转发 → {target}：{len(paths)} 道壳（" +
              "、".join(p.split("/")[-1][:-3] for p in sorted(paths)) + "）")

    if pending:
        # 见过一次就够，别每道壳报一行。
        for target, n in sorted(pending.items()):
            print(f"  [提示] {n} 道壳转发给 {target}，它还没门籍——P3 后面几批补上；"
                  "补上之前这些壳判的节不在任何一环里")
        bad -= sum(pending.values())

    if not bad:
        tail = f"；薄壳目标待补 {len(pending)} 个（见上，P3 补完即消失）" if pending else "，薄壳都指向有门籍的闸"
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
# 实测 0.2 s（只读 13 份 AST）。失效条件：闸数涨到几百道后 AST 全扫会超 60 s，那时按目录分片。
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
