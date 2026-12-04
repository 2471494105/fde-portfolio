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

## 第二个维度：锚型（2026-12-04，DOC-142）

上面的 literal/semantic/clean 回答"只读题面写不写得出这个词"——**白送率**。
它答不了另一个问题：这个词绑的到底是什么，数据换代时它还成不成立。
同一个 `final_keywords` 里混着三种脆度完全不同的东西：

- 概念（「光衰」）：换说法仍成立 —— `semantic`
- 结构（「工位」这个维度）：与具体几号无关 —— `structural`
- 具体值（`1号工位` / `0.42` / `B20261105`）：数据换代就换人 —— `identity`

锚型登记在 `eval/fixture_labels.json` 的 `anchors` 段，闸是 `anchor_problems()`，
四条全部**默认拒绝**（没标 = 红，不是跳过）。一个词可以同时是 literal 和 identity
（题面就有、同时绑值），两个维度互不覆盖。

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

# 锚型（2026-12-04，DOC-142）。与上面 literal/semantic/clean 是**两个维度**：
#   literal/semantic/clean 回答「只读用户这句话，写不写得出这个词」（白送率）；
#   semantic/structural/identity 回答「这个词绑的是什么」（脆不脆、数据换代还成不成立）。
# 一个词可以同时是 literal（题面就有）和 identity（绑具体值）——两者不冲突。
ANCHORS = ("semantic", "structural", "identity")
_RE_ANCHOR = "re:"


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


def _groups(field):
    """把 final_keywords / final_required 还原成"组"：str 是单元素组，list 是 OR 组。"""
    out = []
    for k in field or []:
        if isinstance(k, (list, tuple)):
            out.append([str(x).strip() for x in k])
        else:
            out.append([str(k).strip()])
    return out


def anchor_problems(trajs, labels, literals):
    """锚型闸：说不清绑的是什么，就不许写进判据（四条，全部默认拒绝）。

    1. 每个判据词必须标锚型，且只能是 ANCHORS 里的三类。
       缺标注、或写了第四类（包括历史遗留的 "literal"），直接报——
       "没标" 不等于 "没问题"，那是默认放行。
    2. identity 词必须有看守，二选一：
       a) 在 eval/criterion_literals.py 登记来源（数据换代时对账会红）；
       b) 与本组某个 semantic 词同组（OR 冗余：标识锚失效时语义锚照样命中）。
       两个都没有，就是一条静默失效的判据。
    3. 硬闸（final_required）的某一组不许整组都是**未登记**的 identity：
       硬闸缺一即红，没有"语义锚兜底"这一说（同组 OR 只对 keywords 成立），
       所以硬闸绑值的唯一可接受形式是登记——登记了数据换代时对账会红（响），
       没登记就是数据换代时对谁都是红（静默判死正确答案）。
       批号类用例（A1/A3/A5/I8）属前者：批号就是结论的实质，题目换代时期望也得换，
       登记册负责把"数据动了"这件事变成一条红。
    4. `re:` 格式锚必须是 structural。前缀说"这是形状"，锚型说"它绑结构"。

    参数 literals 传 CRITERION_LITERALS；不在这里 import，是为了让测试能喂假登记册。
    """
    reg = literals or {}
    anchors = labels.get("anchors") or {}
    problems = []

    for t in trajs:
        cid = t.get("id")
        m = anchors.get(cid) or {}
        kw_groups = _groups(t.get("final_keywords"))
        req_groups = _groups(t.get("final_required"))
        words = list(dict.fromkeys([w for g in kw_groups + req_groups for w in g]))

        # 1) 缺锚 / 非法锚
        for w in words:
            a = m.get(w)
            if a is None:
                problems.append(f"{cid}:{w} 没标锚型——说不清绑的是概念、结构还是值，判据不许留这种词")
            elif a not in ANCHORS:
                problems.append(f"{cid}:{w} 锚型 {a!r} 不合法——只认 {list(ANCHORS)}，字面锚不合法")

        # 2) identity 的看守
        for g in kw_groups + req_groups:
            for w in g:
                if m.get(w) != "identity":
                    continue
                if w in reg:
                    continue
                if any(m.get(x) == "semantic" for x in g if x != w):
                    continue
                problems.append(
                    f"{cid}:{w} 是标识锚，既没在 CRITERION_LITERALS 登记来源，"
                    f"同组也没有语义锚兜底——数据换代时它静默失效")

        # 3) 硬闸整组绑值且没登记
        for g in req_groups:
            if g and all(m.get(w) == "identity" for w in g) \
                    and not any(w in reg for w in g):
                problems.append(
                    f"{cid}: 硬闸 {g} 整组都是未登记的标识锚——硬闸没有语义兜底，"
                    f"数据换代时这条用例对谁都是红，量的不是模型能力")

        # 4) 格式锚与锚型必须一致
        for w in words:
            is_shape = w.startswith(_RE_ANCHOR)
            if is_shape and m.get(w) and m.get(w) != "structural":
                problems.append(
                    f"{cid}:{w} 是格式锚却标成 {m.get(w)!r}——形状绑的是结构，不是值")
            if (not is_shape) and m.get(w) == "structural" and w in reg \
                    and reg[w].get("where") == "shape":
                problems.append(
                    f"{cid}:{w} 标成 structural 且登记为 shape，但不带 re: 前缀——"
                    f"引擎不会按格式锚解析它")
    return problems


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

    # 锚型闸（DOC-142）：白送率回答"这个词题面有没有"，锚型回答"它绑的是什么"。
    # 两者都要过——一个词可以既白送又稳（"工位"维度），也可以既不白送又脆
    # （批号：题面没有，但数据换代就换人）。
    from eval.criterion_literals import CRITERION_LITERALS
    ap = anchor_problems(TRAJECTORIES, labels, CRITERION_LITERALS)
    print("")
    print("  锚型闸：%d 个问题" % len(ap))
    for x in ap:
        print("  !! " + x)
    return 1 if ap else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
