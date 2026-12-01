# -*- coding: utf-8 -*-
"""G 判据：一条用例不许用两把尺子判同一件事。

为什么要有这个文件
------------------
2026-12-01 的 I3 事故：1801/1841 两次全量里，I3 的结论是「设备台账中查不到
CX-106」。判据这边有两条：
    ① 措辞尺  final_keywords 里的「不在台账 / 查无此设备 / 台账中没有」
    ② 结构尺  expect_unknown = ["device_not_found"]（工具真的返回了这个状态）
同一件事，①判 0.0（差一个字），②判真。于是 verdict=pass、kw_rate=0.963——
一条绿、一条红，红的那条只污染了聚合值，看报告的人以为模型措辞不稳，
实际是判据自己拿两把尺子量同一根木头（DOC-113）。

修法是把重复的那把撤掉。但「撤掉」只在这一次有人想到了；下一次给别的用例
补结构期望时，很可能顺手再补一组「意思一样」的措辞——事故就复发了。
这个脚本把那条修法变成机器能查的规则。

判据
----
硬（会红，退出码 1）：一条用例同时
    ① 设了 `expect_unknown`（结构期望：必须产出「查无」这类事实）
    ② `final_keywords` 里出现表达「不存在」的自然语言说法
即「措辞与结构事实讲同一件事」——两者必有一把是多余的。
默认口径就红，**不设 --strict**：现在基线是 0 条，新增一条就是回归，
闸应该当场叫，而不是等人记得加参数。

覆盖边界（写出来，免得「全绿」被当成「没有两把尺子」）：
- 只覆盖 expect_unknown ↔ 否定存在词 这一种组合（I3 踩过的那一种）；
- 不覆盖 expect_tools ↔ 结论里复述工具名/工单号（那是另一件事：
  建单成功要写 WO- 号，不算重复判据）；
- 不覆盖「两个字段判同一件事但用词完全无关」——语义相似度做静态判断
  会误报，误报的闸活不过一周。这一档靠 review_flags 与人工读报告。

反证（这条闸自己怎么被证明会红，真跑过）
----------------------------------------
给 `eval/trajectories.py` 的 I3 加回一行
`"final_keywords": [["不在台账", "查无此设备"]],`
→ 红，报「I3 措辞组与 expect_unknown 讲同一件事：不在台账/查无此设备」。
删掉该行 → 绿（0 条）。这两步都真跑过，不是设想。

用法
----
    python scripts/check_dual_rulers.py
    python scripts/check_dual_rulers.py --json
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]        # fde-diagnosis-agent
TRAJ_PY = ROOT / "eval" / "trajectories.py"


def load_trajectories(path: Path = TRAJ_PY) -> list[dict]:
    """静态读 TRAJECTORIES，不 import。

    为什么不 import：CI 的 gates job 不装运行依赖、不设模型 key，
    `from eval.trajectories import ...` 会让一台静态闸绑到运行环境上——
    哪天 import 链上多了一个要连库的模块，这个闸就跟着崩，而它要查的事
    跟运行环境无关。trajectories.py 是纯字面量列表，`ast.literal_eval` 就够，
    且不执行文件里的任何代码。

    读不出来时不猜、也不返回空表（空表会让下面印成「0 条，全干净」）：
    直接抛错，由 main 转成明确失败。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "TRAJECTORIES"
                for t in node.targets):
            return ast.literal_eval(node.value)
    raise RuntimeError(f"{path.name} 里找不到 TRAJECTORIES = [...] 字面量")

# 「不存在」的自然语言说法。取自 1841 / 1926 两次实测里模型真实写过的句子
# （「查不到 CX-106 这个编号」「不在设备台账中」）以及原本 I3 措辞组里的写法。
# 依据：这些词与 expect_unknown 的 kind（device_not_found / not_found）
# 指同一件事——工具返回「查无」，结论说「查无」。两者留一个就够。
# 失效条件：模型换一种说法（如「没这台设备」）而词表没跟上 → 漏报（漏放，
# 不误杀）；词表里混进「设备存在」这类正向词 → 会把正确结论误判成重复。
_ABSENT_WORDS = ("不存在", "不在台账", "未登记", "查无", "查不到", "找不到",
                 "未找到", "没有这台设备", "无此设备", "台账中没有", "没有这个编号")


def scan(trajs) -> tuple[list[dict], int]:
    """返回 (重复判据的用例, 设了 expect_unknown 的条数)。

    第二个数必须一起给：0 条重复有两种可能——「全部干净」和「根本没有
    适用用例」。只印前者等于把没测说成测过了。
    """
    rows = []
    n_unk = 0
    for t in trajs:
        unk = t.get("expect_unknown") or []
        if not unk:
            continue
        n_unk += 1
        kws = t.get("final_keywords") or []
        hits = []
        for k in kws:
            alts = [k] if isinstance(k, str) else [a for a in (k or []) if isinstance(a, str)]
            for a in alts:
                if any(w in a for w in _ABSENT_WORDS):
                    hits.append(a)
        if hits:
            rows.append({"id": t.get("id"), "expect_unknown": list(unk),
                         "keywords": hits})
    return rows, n_unk


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="一条用例不能同时用措辞尺和结构尺判同一件事")
    ap.add_argument("--json", action="store_true", help="机器可读")
    args = ap.parse_args(argv)

    try:
        trajs = load_trajectories()
    except Exception as exc:
        # 读不出来就是这台闸自己坏了。退 1 而不是 0：一个读不懂用例的闸
        # 报「绿」比报红更危险（DOC-111 节点 3 的「判断在、出口没接上」）。
        print(f"[FAIL] 读不到用例：{type(exc).__name__}: {exc}")
        return 1

    rows, n_unk = scan(trajs)
    if args.json:
        print(json.dumps({"cases": len(trajs), "with_unknown": n_unk,
                          "dual": rows}, ensure_ascii=False, indent=1))
    else:
        print(f"用例 {len(trajs)} 条，其中设了 expect_unknown 的 {n_unk} 条")
        print(f"重复判据 {len(rows)} 条（措辞组与结构事实讲同一件事）")
        if rows:
            for r in rows:
                print(f"  - {r['id']}: expect_unknown={r['expect_unknown']}，"
                      f"措辞组里还有 {','.join(r['keywords'])}")
            print("  留一把：结构事实由工具返回决定，措辞由模型口语决定。"
                  "两把都留，模型换个说法就会被判 0——这不是模型不稳，是尺子重复。")
    if rows:
        print(f"\n[FAIL] {len(rows)} 条用例有两把尺子")
        return 1
    if n_unk == 0:
        # 一条都没设 expect_unknown 时，这个闸什么都测不到；说清楚，别拿绿当结论。
        print("\n[WARN] 没有任何用例设 expect_unknown：这台闸本轮没有适用的判据")
        return 0
    print(f"\n[OK] {n_unk} 条设了结构事实期望的用例都没有重复的措辞尺")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
