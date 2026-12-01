# -*- coding: utf-8 -*-
"""Scanner：扫题目本身，不扫模型。

对应 Inspect AI 的 Scanners 那一层——它独立于 Scorer，专门发现"这个结果
可能不可信"，结论写进独立的 scans/，**不计入分数**。理由很直接：判据坏了
的时候，分数仍然会算出来，而且看起来很合理。

这个文件只做一件事：**找出判据里那些不用查库就能写出来的词**。

为什么这是问题（tau2-bench 1.0.1 修过同形的 bug）：夹具里写着
`(SHOULD BE FREE - 1ST OF 2)`，等于直接告诉 agent 哪些费用是错的。我的形态
更像——`final_keywords` 里的词如果原样出现在题面，模型把用户的话复述一遍
就能命中，于是这条判据测的不是"查到了没有"，是"会不会重复用户的话"。

举例（2026-12-01 首扫）：M1 三轮里第 2 轮是"cx-104 标定漂移是什么意思"，
而它当时的 `final_keywords` / `final_required` 正好都是 `["标定", "漂移"]`——
两个词 100% 来自题面，硬闸等于没有。当日已改为绑定实测值 `["0.42"]`，
留着这段是因为它是这个扫描器存在的理由。

判定口径
- 只看 `final_keywords` / `final_required`，不看 `forbid_*`：后者是"不许出现"，
  出现在题面反而说明闸装对了。
- 词长 >= 2 才算：单字（"光""线"）在中文里遍地都是，报了也是噪音。
- 命中即报，不改分。**要不要改题目是人的决定**：有些词（如设备号 E-101）
  本来就该复述，只是它占了关键词名额、抬高了分数底。

用法
    python -X utf8 eval/fixture_scan.py
    python -X utf8 eval/fixture_scan.py --json
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MIN_LEN = 2  # 单字词在中文里几乎必然命中题面，不计


def _body(traj):
    """题面全文：input + 每轮 turns（兼容 dict 与 str 两种写法）。"""
    parts = [str(traj.get("input") or "")]
    for turn in traj.get("turns") or []:
        if isinstance(turn, dict):
            parts.append(str(turn.get("input") or ""))
            parts.append(str(turn.get("content") or ""))
        else:
            parts.append(str(turn))
    return "\n".join(parts)


def _words(field):
    """关键词字段可能是 str、也可能是同义词组 list，统一展开。"""
    out = []
    for k in field or []:
        if isinstance(k, (list, tuple)):
            out.extend(str(x).strip() for x in k)
        else:
            out.append(str(k).strip())
    return [w for w in out if len(w) >= MIN_LEN]


def scan(trajs):
    """返回每条用例的扫描结果（只含有命中的那些）。

    {"id":..., "leaked": [...], "total": n, "ratio": 0.0~1.0,
     "required_leaked": [...], "required_total": n}
    """
    out = []
    for t in trajs:
        body = _body(t)
        kws = _words(t.get("final_keywords"))
        req = _words(t.get("final_required"))
        leaked = sorted({w for w in kws if w in body})
        req_leaked = sorted({w for w in req if w in body})
        if not leaked and not req_leaked:
            continue
        out.append({
            "id": t.get("id"),
            "leaked": leaked,
            "required_leaked": req_leaked,
            "total": len(kws),
            "ratio": round(len(leaked) / len(kws), 3) if kws else 0.0,
            "required_total": len(req),
        })
    return out


def summary(trajs):
    """给报告 meta 用的紧凑形态：只留比例与 id，不放全文。

    `final_required` 单独统计：它和 final_keywords 的后果不一样。
    keywords 只是"同义任选、阈值 0.5"，白送一个还能被另一个挡住；
    required 是"缺一即失败"的硬闸，如果它全线落在题面，这条用例的
    硬约束就完全是复述题面——比 keywords 泄露严重一级，所以不并进同一个比例。
    """
    hits = scan(trajs)
    leaked_n = sum(len(h["leaked"]) for h in hits)
    # 分母是**全部用例的全部关键词**，不是"有命中的那几条的关键词"。
    # 第一版这里写错了：只对命中的用例求和，于是 5 条里 6/11 被印成
    # "全部关键词中题面可得的比例 54.5%"，把 27 条说成了 5 条。
    total_n = sum(len(_words(t.get("final_keywords"))) for t in trajs)
    req_total_n = sum(len(_words(t.get("final_required"))) for t in trajs)
    req_leaked_n = sum(len(h["required_leaked"]) for h in hits)
    return {
        "n_cases": len(trajs),
        "n_flagged": len(hits),
        "n_words": total_n,
        "n_words_leaked": leaked_n,
        "word_leak_ratio": round(leaked_n / total_n, 3) if total_n else 0.0,
        "n_required": req_total_n,
        "n_required_leaked": req_leaked_n,
        "required_leak_ratio": round(req_leaked_n / req_total_n, 3) if req_total_n else 0.0,
        "flagged": {h["id"]: h["leaked"] for h in hits if h["leaked"]},
        "required_flagged": {h["id"]: h["required_leaked"]
                             for h in hits if h["required_leaked"]},
        # 整条白送：关键词 100% 来自题面，或 required 硬闸整组落在题面。
        # 只有这几种才算"这条判据测的是复述能力"，其余（半弱词）只报不红。
        "severe": sorted({h["id"] for h in hits
                          if (h["total"] and h["ratio"] >= 1.0) or _req_gate_free(h)}),
    }


def _req_gate_free(hit):
    """硬闸有没有全白送：required 非空且每一个都能在题面里找到。"""
    return (hit["required_total"] > 0
            and len(hit["required_leaked"]) >= hit["required_total"])


def main(argv):
    from eval.trajectories import TRAJECTORIES

    if "--json" in argv:
        print(json.dumps(summary(TRAJECTORIES), ensure_ascii=False, indent=2))
        return 0

    s = summary(TRAJECTORIES)
    print(f"题目 {s['n_cases']} 条，关键词来自题面的 {s['n_flagged']} 条；"
          f"全部关键词中题面可得的比例 {s['word_leak_ratio']:.1%}")
    print(f"硬闸(final_required) {s['n_required']} 词，其中落在题面 "
          f"{s['n_required_leaked']} 词（{s['required_leak_ratio']:.1%}）")
    print("")
    for h in scan(TRAJECTORIES):
        free = _req_gate_free(h)
        mark = "!!" if (h["ratio"] >= 1.0 or free) else "  "
        print(f"  {mark} {h['id']:<4} {h['ratio']:>5.0%}  "
              f"({len(h['leaked'])}/{h['total']})  {h['leaked']}")
        if h["required_leaked"]:
            gate = "，硬闸全白送" if free else ""
            print(f"       其中 required 也落在题面{gate}：{h['required_leaked']}")
    print("")
    print("!! = 关键词 100% 来自题面，或 required 硬闸全部来自题面——"
          "这两种情况下这条判据测的是'会不会复述用户的话'。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
