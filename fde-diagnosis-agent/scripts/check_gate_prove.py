"""证：每道会拦人的闸，要指一条「它真能红」的反例。

为什么（2026-12-13，`DOC-187` 的 P4）
------------------------------------
到现在为止，门籍回答了三件事：这道闸**跑在哪一环**（`ring`）、**判什么**（`judges`）、
**红了拦不拦人**（`severity`）。它没回答第四件，也是唯一能证明它不是一个摆设的那件：
**它有没有红过一次？**

`DOC-143` 数过一次：20 个闸「有出口、没有变异体」。那时的处理是记下来。
可真要命的是它的反面——一道**永远绿**的闸，和一道**永远没跑**的闸，在汇总里长得一模一样。
`run_gates.py` 已经能区分「跑了但没判」（退 2/3 进未观测），但区分不了「跑了、绿了、因为判据是哑的」。

所以 `prove` 不是再加一条注释，是给每条会拦人的闸配一条**反例证据**：
一条会把它顶红的用例。指得到，就说明「这道闸红起来是什么样」是有据可查的；
指不到，或者写成白条（指向不存在的用例），就判红。

三条规矩（`main()` 里的 ①②③）
------------------------------
1. **谁必须有**：`severity=block`、且不是薄壳（`judges` 全为 `delegate:`）。
   薄壳不自己判事，证由它转发的那个聚合闸承担——这正是薄壳存在的理由，不该在这里重复要一遍。
   **环不参与门槛**（2026-12-13 同日改）：第一版只要求 R0/R1，是把两件事混成了一件——
   「闸自己跑不跑得起来」（要库、要 mock、要模型）与「证跑不跑得起来」。证是 `tests/` 里的 hermetic 单测，
   一道要真库的闸，它的反例照样能在 R0 跑。所以 R2/R3 的 block 闸也要证，缺的正是数据侧那几道。
2. **写了就必须指得到，而且里面得有断言**：`gate_manifest.prove_problem()` 用 AST 解析到那个类那个方法，
   并检查方法体里至少有一个 `assert` / `self.assertXxx` / `self.fail` / `assertRaises`。
   指不到 = 白条；指到了却一句断言都没有（`def test_x(self): pass`）= 也是白条——它每次都会跑、永远绿、什么都不判。
   判红（比没写更坏：它看起来已经证过了）。
3. **一条证只证一道闸**：同一个 `prove` 被两道闸共用 → 判红。
   共用会让「两条闸各自能红」变成一句空话：证红的只有一条，另一条跟着沾光。

它会什么、不会什么（写清楚，别让人高估它）
------------------------------------------
- 会：挡住「新闸没证」「证指向空气」「证是个空壳」「两条闸共用一条证」。
- 不会：判断那条断言**是不是在断这道闸该红的那件事**。机器只核「存在、有断言、会被跑」；
  语义对不对要人读一遍。这是一处**已知的假绿入口**，写在这里，不假装已经解决
  （`assertEqual(1, 1)` 照样过关——这一步关掉的是最便宜的那个洞，不是全部的洞）。
- 不会：替人跑那条用例。它本来就在 `tests/` 里，`unittest` 那一步每次都会跑——
  所以「证是绿的」这件事由全量单测承担，不需要这道闸再跑一遍（跑一遍也只是让 R0 变慢）。
- 不会：替人判断「这道闸判的那件事，值不值得一条闸」。那是 `judges` 与设计的问题。

为什么现在只 `warn`/`informing`
------------------------------
50 道闸一次要齐证不现实，先把机制跑通（本项目对 `check_gate_claims` 也是这么做的：
Kubernetes《Platforms Guide》「CI jobs get added to release-informing first and when these
get to a point where they work really well, then they get promoted to release-blocking」）。
`tests/test_gate_prove.py` 里那条「真实仓库里所有会拦人的闸一条都不许缺证」是硬拦：
缺了它，这道闸自己就红——机制的严格性先由单测兜住，等真跑稳了再升 `block`。

失效条件
--------
- 只认 `tests.<模块>.<类>.<方法>` 这一个形状。参数化/嵌套类/异步用例都表达不了；
  真需要时先改 `gate_manifest.prove_parts()`，别在门籍里写变体。
- 「一证一闸」只查字面字符串相等。同一件事写成两条不同路径的用例，它看不见。
- 认的是「测试存在」，不是「测试断言了红」。谁把一条永远绿的测试挂上来，它照样通过。
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import gate_manifest as gm  # noqa: E402

DELEGATE = "delegate:"


def judges_of(gate: dict) -> list[str]:
    """门籍里的受判对象，统一成列表。"""
    judges = gate.get("judges")
    return [judges] if isinstance(judges, str) else list(judges or [])


def is_shell(gate: dict) -> bool:
    """薄壳：只转发，不自己判事。"""
    items = judges_of(gate)
    return bool(items) and all(str(j).startswith(DELEGATE) for j in items)


def needs_proof(gate: dict) -> bool:
    """会拦人的闸（任何环 + block），减去薄壳。

    环不参与门槛：证是 `tests/` 里的 hermetic 单测，闸自己要不要库与「证跑不跑得起来」是两件事。
    """
    return gate.get("severity") == "block" and not is_shell(gate)


def audit(gates: list[dict]) -> tuple[list[str], list[str], list[str]]:
    """(缺证, 白条, 一证多用)。前两条是名单，第三条是「一个证被几条闸用」。"""
    want = [g for g in gates if needs_proof(g)]
    missing = [f"{g['path']}（{g['label']}）" for g in want if "prove" not in g]

    fake: list[str] = []
    for g in want:
        if "prove" not in g:
            continue
        why = gm.prove_problem(g["prove"])
        if why:
            fake.append(f"{g['path']}: {why}")

    used = Counter(g["prove"] for g in want if "prove" in g)
    shared = [f"{p} 被 {n} 道闸共用" for p, n in sorted(used.items()) if n > 1]
    return missing, fake, shared


def main() -> int:
    gates, _unclassified = gm.load()
    missing, fake, shared = audit(gates)

    if fake or shared:
        for one in fake:
            print(f"[red] 白条：{one}")
        for one in shared:
            print(f"[red] 一证多用：{one}——一条证只证一道闸，共用等于两条都只证了一半")
        print(f"[FAIL] {len(fake) + len(shared)} 条不合规")
        return 1

    total = sum(1 for g in gates if needs_proof(g))
    if missing:
        print(f"[warn] {len(missing)}/{total} 道会拦人的闸还没有证（写进 GATE 的 \"prove\"）：")
        for one in missing:
            print(f"        - {one}")
        print("[warn] 只提示、不判红：机制先跑通，等这一批补齐再升 block（见本文件头部）")
        return 0

    print(f"[OK] {total} 道会拦人的闸都有证，都是真用例，没有一证多用")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# ring=0 / deps=none / budget_s=60：只读 manifest 与 tests/*.py 的 AST，哪台机器都能跑，
# 实测 0.6 s；60 是 Bazel 的 small→short 档，留 100 倍余量。
# severity=warn + promotion=informing：现在还有闸没补证，先不拦人；
# 等 `test_real_repo_block_gates_all_have_proof` 连绿若干轮再升 block/blocking。
GATE = {
    "label": "闸有没有反例",
    "judges": "gate:proof",
    "ring": 0,
    "deps": "none",
    "severity": "warn",
    "owner": "tests/",
    "promotion": "informing",
    "budget_s": 60,
}
