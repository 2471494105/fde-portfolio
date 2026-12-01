# -*- coding: utf-8 -*-
"""Scanner 的 Validation：字面扫描到底漏了多少。

Scanner（`eval/fixture_scan.py`）只做字面包含判断，所以它的结论
永远只能回答"报了的一定在题面"（精确率），回答不了"该报的都报了"（召回率）。
Inspect 的 Scanner 有 validation 概念，指的就是后者；没有它，8.3% 这个数字
既可能是"真少"，也可能是"漏报多"，两者报表上长得一样。

做法：人工把 27 条用例的每个判据词标一遍（`eval/fixture_labels.json`）：
- literal  字面出现在题面（Scanner 应该抓到）
- semantic 改写/同义/由用户描述的现象能直接推出（Scanner 结构上抓不到）
- clean    不查数据推不出来（Scanner 不该报）

于是可以算三个数：
- precision = 报出来的词里，真正便宜的占比。低于 1 说明 Scanner 误报。
- recall    = 便宜的词里，报出来的占比。这条是字面扫描的上限，不会提高，
              只会因为题面/判据变化而下降——所以要钉住的是"别下降"。
- gate_free = required 整组都便宜（按标注，不按字面）。这是硬伤：
              硬闸全部可复述，这条用例测的不是查到了没有。

语义类漏报**不能自动修**：判断"A4 的『阈值』算不算白送"需要读语义，
程序做不到。所以这里只算账、只报警，改题仍然是人的决定。

用法
    python -X utf8 eval/fixture_validate.py
    python -X utf8 eval/fixture_validate.py --json
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.fixture_scan import _words, scan  # noqa: E402

LABELS_PATH = ROOT / "eval" / "fixture_labels.json"
CHEAP = ("literal", "semantic")


def load_labels(path=LABELS_PATH):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def label_words(trajs, labels):
    """每条用例 → {词: 标签}，只含有标签的那些。"""
    per_case = (labels.get("labels") or {})
    out = {}
    for t in trajs:
        cid = t.get("id")
        words = _words(t.get("final_keywords")) + _words(t.get("final_required"))
        got = per_case.get(cid) or {}
        out[cid] = {w: got[w] for w in dict.fromkeys(words) if w in got}
    return out


def coverage(trajs, labels):
    """标注覆盖检查：没标过的词、标了但不存在的词。

    返回 (missing, stale)，元素形如 "A2:阈值"。
    有 missing 时 recall 是假的——分母少了一块，所以调用方必须先拦。
    """
    per_case = (labels.get("labels") or {})
    missing, stale = [], []
    for t in trajs:
        cid = t.get("id")
        words = list(dict.fromkeys(_words(t.get("final_keywords"))
                                   + _words(t.get("final_required"))))
        got = per_case.get(cid) or {}
        for w in words:
            if w not in got:
                missing.append("%s:%s" % (cid, w))
        for w in got:
            if w not in words:
                stale.append("%s:%s" % (cid, w))
    return missing, stale


def compare(trajs, labels):
    """核心对账：Scanner 结果 × 人工标注。

    flagged: Scanner 报出来的（keywords + required 两处合并去重）
    cheap:   标注为 literal/semantic 的
    """
    by_case = label_words(trajs, labels)
    flagged = {}
    for h in scan(trajs):
        cid = h.get("id")
        flagged[cid] = sorted(set(h.get("leaked") or []) | set(h.get("required_leaked") or []))

    flagged_n = 0
    cheap_n = 0
    hit_n = 0
    false_pos = []
    missed = []
    gate_free = []
    soft_kw = []
    for t in trajs:
        cid = t.get("id")
        lab = by_case.get(cid) or {}
        f = set(flagged.get(cid) or [])
        cheap = {w for w, v in lab.items() if v in CHEAP}
        flagged_n += len(f)
        cheap_n += len(cheap)
        hit_n += len(f & cheap)
        false_pos.extend("%s:%s" % (cid, w) for w in sorted(f - cheap))
        missed.extend("%s:%s" % (cid, w) for w in sorted(cheap - f))

        req = list(dict.fromkeys(_words(t.get("final_required"))))
        if req and all(lab.get(w) in CHEAP for w in req):
            gate_free.append(cid)

        kw = list(dict.fromkeys(_words(t.get("final_keywords"))))
        if kw and all(lab.get(w) in CHEAP for w in kw):
            soft_kw.append(cid)

    return {
        "n_flagged": flagged_n,
        "n_cheap": cheap_n,
        "n_hit": hit_n,
        "precision": round(hit_n / flagged_n, 3) if flagged_n else 1.0,
        "recall": round(hit_n / cheap_n, 3) if cheap_n else 1.0,
        "false_pos": false_pos,
        "missed": missed,
        "gate_free": sorted(gate_free),
        "soft_kw": sorted(soft_kw),
        "by_case": by_case,
        "flagged": flagged,
    }


def main(argv):
    from eval.trajectories import TRAJECTORIES

    labels = load_labels()
    missing, stale = coverage(TRAJECTORIES, labels)

    if "--json" in argv:
        r = compare(TRAJECTORIES, labels)
        r.pop("by_case", None)
        r["coverage_missing"] = missing
        r["coverage_stale"] = stale
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    r = compare(TRAJECTORIES, labels)
    print("人工标注 vs 字面扫描（%d 条用例）" % len(TRAJECTORIES))
    print("  标注覆盖：缺 %d 个词，多余 %d 个词" % (len(missing), len(stale)))
    if missing:
        print("    缺：" + ", ".join(missing))
    if stale:
        print("    多余：" + ", ".join(stale))
    print("  便宜的判据词 %d 个，扫描器报出 %d 个" % (r["n_cheap"], r["n_flagged"]))
    print("  精确率 %.1f%%（报出来的都是真便宜）" % (r["precision"] * 100))
    print("  召回率 %.1f%%（便宜的词里报出了这么多）" % (r["recall"] * 100))
    print("")
    if r["false_pos"]:
        print("  误报（标了 clean 却被报）：")
        for x in r["false_pos"]:
            print("    " + x)
    if r["missed"]:
        print("  漏报（便宜但字面不含，扫描器结构上抓不到）：")
        for x in r["missed"]:
            print("    " + x)
    if r["gate_free"]:
        print("  !! 硬闸整组可复述：" + ", ".join(r["gate_free"]))
    if r["soft_kw"]:
        print("  ~  关键词整组可复述（只报不红）：" + ", ".join(r["soft_kw"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
