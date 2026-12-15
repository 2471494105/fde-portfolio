"""判据回归：已知答案的样本，本地秒级复算。

为什么单独有这个：动 nodes.py 的判据代码只有两条验证路——
跑单测（只覆盖当场想到的形状）、重跑全量（3000 秒）。
中间这层是空的。太贵所以不会每次都跑，所以判据退化了下一次才发现。

这份夹具存的是 32704d4 那轮的真实 final + evidence，期望值人工核对过原文；
2026-12-02 起补的 7 条是合成的，只为把没走到过的判据分支钉住。
它抓的不是"判据能判对"，是"判据没退回去"。

覆盖按「判据分支」算，不按「用例 × 正反两半」算（与 check_verdict 同一口径）：
每条夹具声明它证明哪个分支，门的职责是「每个分支至少一条、且这条真的落在
那条分支上」。依据是 ALCE 的 citation recall（引了不等于引对：被引段落必须
蕴含这句话）与 Anthropic 的 balanced problem sets（该发生与不该发生都要有样本）。

用法：
    python eval/check_criteria.py            # 通过/失败 + 退出码
    python eval/check_criteria.py -v         # 附带每条的实际计数

约定：动 app/graph/claims.py 里判据相关代码（_value_match / _match_item /
_verify_claims / _get_path）之前先跑这个。

上面这个文件路径 2026-12-01 更正过：本文早期版本写的是 app/graph/nodes.py。
DOC-95 修复①把这条判据链从 nodes.py 整体抽成了 claims.py，抽完没人回头改
这里的指引，于是照着旧文去改，会打开一个已经一行判据都没有的文件——
四个函数实测全在 claims.py（136 / 482 / 857 / 919 行）。

覆盖边界（写出来，免得"全绿"被当成"全套已验证"）：
- 覆盖：单值/多值/引文命中、值不符、字段缺失、出处格式错、引用歧义、
  工具返回不在视野（cite_oob）、派生算式成立/不成立、未溯源；
  每个分支至少一条样本，且样本声明的分支必须真的落在那个计数器上。
- 区间判绿（range_ok）已于 D-71 登记：H1 的「上升 10%-25%」区间文字 claim
  指 degradation_estimate 文本、两端都能找到，复算即 range_ok>0。
  区间判红（range_bad）、证据被压缩（cite_cut）、定性三态（qual_ok /
  qual_bad / qual_unsourced）已于 D-73 登记：D-range-bad / D-cite-cut /
  D-qual 三条合成样本 + H2 的定性 claim，expect 先手写再复算零差异。
- 仍不覆盖：ref:ambiguous 的真歧义口径（值恰好等于两次返回的同一个数）——
  改判法属行为轴，D-70 冻结中；缺口写在 eval/FIXTURES.md §七，
  不靠"表里没登记"假装覆盖。
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.graph.nodes import _new_stats, _verify_claims  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "criteria_cases.json"


# 覆盖按「判据分支」算，不按「用例 × 正反两半」算——与 check_verdict 同一口径。
# 每个分支 = 判据的一条去向 + 一个能证伪它的计数器；mode 决定这条该是什么颜色：
#   green 命中即"可核验" / red 命中即"判红" / gray 命中是"标灰放行、不判死"。
# 依据（一手）：
#   ALCE（Gao et al., EMNLP 2023）的 citation recall——被引段落必须蕴含这句话，
#   指到另一条记录就是"不支撑"，召回记 0；所以"值对但下标错"判红不是过严。
#   Anthropic《Demystifying evals for AI agents》的 balanced problem sets——
#   该发生与不该发生的两个方向都要有样本，单边覆盖会造出单边优化。
# 失效条件：claims.py 新增一条判据去向（新的 stats 计数器 / 新的放行口径）时
# 必须同步加行；漏登记等于漏覆盖，"表里没有"不等于"不需要"。
BRANCHES = {
    "path:ok": ("引用路径成立、有值可核（单值 / 多值 / 引文 / 定性都算）",
                "path_ok", "green"),
    "path:value-bad": ("字段取得到，但值既不在所指记录、也不在任何同级记录里（真编数）",
                       "path_bad", "red"),
    # 值在候选里、只是指错了一行 → 软失。这条分界是 2026-12-03 补的：
    # 旧口径把 A1/M2 这类和"值真不在候选"压成同一个红，于是同一句正确的话
    # 多写一个出处反而判死（M2 的 2255 红 / 2333 删掉那句就绿）。
    # 它的见证条件与红分支相反：计数器 > 0 **且 misquoted 为空**。
    # 软失一旦偷偷变回硬失（有人把 _fail(soft=True) 改掉），这条闸立刻红。
    "path:locate-off": ("值在候选的同级记录里，但不在所指那一行 → 软失（单列，不否决）",
                        "path_bad", "soft"),
    # 值在**所指的那个结构内部**（ref 写成整段数组/对象），只是没有指到具体字段。
    # 和上一条的区别：定位偏是"指错了一行"，形状错是"指大了，指到整段"。
    # 判定依据同样在 claims.py：递归收集结构里的标量再比，值找不到就落回 value_mismatch。
    "path:shape-off": ("ref 指向数组/结构，值在结构里 → 软失（不否决，靠 cite_floor 兜底）",
                       "shape_off", "soft"),
    # 值核到了、身份却是按数组位置写的。它不是失败，也**不许进否决栏**——
    # 这条闸守的是"趋势线不能被当成罚单"：有人把 index_ref 接进 misquoted，
    # 这里立刻红（见 hit=soft 的见证条件：mis_n 必须为 0）。
    "path:index-ref": ("ref 用 [n] 下标指记录、值核到了 → 趋势线（只计数，不否决）",
                       "index_ref", "soft"),
    # 选择器命中多条记录：判据核不了指的是哪一条，判硬。与 value_mismatch 的区别在
    # 修法——这里该换唯一的值，不是去查数编没编。
    "path:dup-key": ("{字段=值} 命中多条同级记录 → 无法唯一定位，判失败",
                     "ref_dup_key", "red"),
    "path:miss": ("工具对、字段路径在返回里取不到",
                  "path_miss", "red"),
    "ref:format": ("ref 不是 工具名#路径（编号写法 / 不存在的工具名）",
                   "ref_bad", "red"),
    "ref:ambiguous": ("同工具本轮多组参数各调一次，ref 没写指纹且值对不上任何一次",
                      "ref_ambiguous", "red"),
    "cite:oob": ("工具真实存在，但本轮视野内没有它的返回（多为上下文本裁剪）",
                 "cite_oob", "gray"),
    "derived:ok": ("没给 ref，但算式重算对得上", "derived_ok", "green"),
    "derived:bad": ("给了算式但对不上", "derived_bad", "red"),
    "quote:ok": ("引文逐字出现在 ref 指向的原文里", "quote_ok", "green"),
    "quote:bad": ("引文在所指原文里找不到 / ref 指向的不是文本", "quote_bad", "red"),
    "multi:ok": ("items 每条「标识+数值」都配到了正确记录", "multi_ok", "green"),
    "multi:bad": ("items 有记录配错（值在数组里但配错 key）", "multi_bad", "red"),
    # 区间文字：claim 带 value_max，ref 指文本字段，原文两端 lo/hi 都能找到。
    # 与 quote:ok 的区别——这里核的是区间两个端点数值都落在原文，不是逐字引文。
    # 见证条件同绿分支：range_ok > 0。H1 的「上升 10%-25%」指 degradation_estimate。
    # 失效条件：claims.py 把区间双端匹配（_value_match 两端）改成单端或放宽，
    # 这条闸立刻红。区间判红 range_bad 已于 D-73 登记（D-range-bad）。
    "range:ok": ("区间文字两端都在 ref 指向的原文里找到 → 可核验", "range_ok", "green"),
    # 区间判红：三条触发各一条 claim（上下界写反 / ref 指数值字段 / 两端对不上）。
    # 来源：claims.py 的三个 _fail（range_inverted / range_ref_numeric /
    # range_mismatch）；依据：与 range:ok 成对（balanced problem sets）——
    # 只钉判绿不钉判红，把双端匹配放宽时闸不会红。
    # 失效条件：claims.py 改区间判红触发（新增/合并 _fail 名）时同步改夹具。
    "range:bad": ("区间上下界写反 / ref 指数值字段 / 两端与原文对不上 → 判红",
                  "range_bad", "red"),
    # 证据被压缩：工具真实存在、返回体过大被裁，字段没保留 → 标灰放行不判死。
    # 来源：claims.py 两处 any_truncated 分支；生产证据带 truncated 标记
    # （nodes.py 1188-1190），夹具 evidence 用对象条目 {"raw","truncated"} 还原。
    # 失效条件：压缩标记改存法（如移进 result 文本）时 rebuild_ev 必须同步。
    "cite:cut": ("证据返回体被压缩、字段未保留 → 标灰放行（不是模型写错）",
                 "cite_cut", "gray"),
    # 定性三态：没有数字/items/引文的 claim，ref 是唯一凭据。
    # 来源：claims.py 无 ref→灰 / ref 取不到→红 / 指得到→绿（计入 path_ok）。
    # 依据：qual_ok 已由 H2 真实样本走到（D-73 扫描确认），补标签即可；
    # 红/灰两侧用合成样本钉住。注意 ref 字段整条漏写 ≠ ref:null：
    # 漏写判契约违规红（探针实测），显式 null 才走灰。
    # 失效条件：定性判定改口径（如引入新字段互斥规则）时三态样本须重核。
    "qual:ok": ("定性 claim 的 ref 指得到 → 可核验（计入 path_ok）", "qual_ok", "green"),
    "qual:bad": ("定性 claim 的 ref 取不到 → 结论悬空，判红", "qual_bad", "red"),
    "qual:unsourced": ("定性 claim 显式 ref:null → 标灰不判死", "qual_unsourced", "gray"),
    "unsourced": ("有数字、没 ref、也没算式", "unsourced", "gray"),
}


def _witness(name, stats, mis_n):
    """这条夹具是不是真的落在它声明的分支上；不是就返回说明。

    一条夹具可以同时证明绿、红两条分支（A4 就是一条对、一条错），所以颜色
    只在**该分支自己的计数器**上判，不要求整条夹具只有一种颜色：
    - 绿分支：计数器 > 0（这条真的被认成了可核验）
    - 红分支：计数器 > 0 且 misquoted 非空（判红必须留下原因；否则"红"只是
      一个没人读的计数）
    - 灰分支：计数器 > 0（放行本来就不该有 misquoted 那一条）
    只查标签存在，等于让标签本身变成第二份手写期望值。
    """
    _, key, mode = BRANCHES[name]
    if not stats.get(key):
        return f"{name} 要求 {key} > 0，实际 {stats.get(key)}"
    if mode == "red" and not mis_n:
        return f"{name} 是红分支，但 misquoted 是空的（判红没留下原因）"
    if mode == "soft" and mis_n:
        return f"{name} 是软分支，但 misquoted 有 {mis_n} 条（软失被当硬失否决了）"
    return ""


def rebuild_ev(strings):
    """把 history.jsonl 里 "[工具名{指纹}] {json}" 的字符串还原成 evidence 结构。

    verify 侧要的字段是 result（原始返回文本）、tool（身份）、sig（参数指纹）。
    生产代码里 result 带着 "[工具名] " 前缀（_TOOL_TAG 会剥掉），这里按同格式补上，
    否则走的是另一条解析路径，验的就不是生产行为。
    """
    ev = []
    for s in strings:
        # D-73：允许对象条目 {"raw": "[工具名{指纹}] {json}", "truncated": true}。
        # 生产 evidence 是带 truncated 标记的 dict（nodes.py 1188-1190），
        # 纯字符串装不下这个标记；cite_cut 分支必须靠它才走得到。
        truncated = False
        if isinstance(s, dict):
            truncated = bool(s.get("truncated"))
            s = s["raw"]
        i = s.find("}] ")
        if i < 0:
            continue
        head, body = s[1:i], s[i + 3:]
        tool = head.split("{")[0]
        # head 截到 "}" 之前，本身已不含花括号。再 -1 会吃掉指纹最后一个字符：
        # group_by=station 变成 group_by=statio，与真实指纹永远匹配不上，
        # 指纹收窄整层静默失效，全靠"值比较 + 逐数组试"兜着，验的就不是生产行为。
        ev.append({"tool": tool, "sig": head[len(tool) + 1:],
                   "result": f"[{tool}] {body}", "turn": 1,
                   "truncated": truncated})
    return ev


def as_doc(final):
    if isinstance(final, dict):
        return final
    t = str(final or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        d = json.loads(t)
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def check(case):
    doc = as_doc(case["final"])
    stats = _new_stats()
    blocked, misquoted = [], []
    _verify_claims(doc, rebuild_ev(case["evidence"]), stats, blocked, misquoted)

    exp = case["expect"]
    fails = []
    # 比的键必须覆盖"分母与分子的构成"。
    # 原来只比 multi_ok/path_bad/ref_ambiguous，于是发生过的两件事都抓不到：
    #   1) 引文型 claim 不进 qty —— 一条引文用例 qty=0，看着"没样本"，实际有 10 条
    #   2) evidence 前缀丢了 → 全部落进 cite_oob → 判据空转，而 expect 全是 0 时照样 PASS
    # cite_oob 单独锁，就是为了让"证据还原失败"这件事变红，而不是安静通过。
    # index_ref / ref_dup_key 是 D-60 批 1 新加的两个去向，也必须进比对：
    # 只登记分支、不比对计数器，等于期望值那一半是手写的自我声明。
    for k in ("multi_ok", "multi_bad", "path_ok", "path_bad", "path_miss",
              "ref_bad", "ref_ambiguous",
              "qty", "cited_ok", "derived_ok", "derived_bad", "unsourced",
              "quote_ok", "quote_bad", "cite_oob",
              "index_ref", "ref_dup_key",
              # D-73：区间/压缩/定性六个计数器进比对。只登记分支不比对计数器，
              # 期望值那一半就是手写的自我声明（D-60 批 1 对 index_ref 的同款修法）。
              "range_ok", "range_bad", "cite_cut",
              "qual_ok", "qual_bad", "qual_unsourced"):
        if k in exp and stats[k] != exp[k]:
            fails.append(f"{k}={stats[k]}，期望 {exp[k]}")
    if "misquoted_count" in exp and len(misquoted) != exp["misquoted_count"]:
        fails.append(f"misquoted 共 {len(misquoted)} 条，期望 {exp['misquoted_count']} 条")
    for frag in exp.get("misquoted_has") or []:
        if not any(frag in m for m in misquoted):
            fails.append(f"报错里没有「{frag}」，实际：{misquoted[:1]}")
    return fails, stats, misquoted


def run(fixture=None):
    """跑全部夹具，返回 (明细列表, 总条数)。

    明细每条是 {"id", "why", "fails", "actual", "mis"}；`fails` 非空即这条
    被判定据退化。形状与 `check_verdict.run()` 一致，是为了让全量前的
    `_fixture_preflight()` 用同一份判定（而不是另写一遍、两处各说各话）。

    两条元检查：`<branch-tags>`（每条夹具声明的分支必须真的落在那个计数器上）、
    `<coverage>`（每个登记分支至少有一条样本）。分开列，是因为"标签写假"和
    "分支没人碰"是两种缺口，修法不同：前者删标签或改夹具，后者补夹具。
    """
    path = Path(fixture) if fixture else FIXTURE
    data = json.loads(path.read_text(encoding="utf-8"))
    details, seen = [], {}
    for c in data["cases"]:
        fails, stats, misquoted = check(c)
        seen[c["id"]] = (stats, len(misquoted))
        details.append({"id": c["id"], "why": c.get("covers", ""),
                        "fails": fails, "actual": stats, "mis": misquoted})

    tag_fails, unknown, untagged = [], [], []
    for c in data["cases"]:
        tags = c.get("branches")
        if not tags:
            untagged.append(c["id"])
            continue
        stats, mis_n = seen[c["id"]]
        for t in tags:
            if t not in BRANCHES:
                unknown.append(f"{c['id']}:{t}")
                continue
            w = _witness(t, stats, mis_n)
            if w:
                tag_fails.append(f"{c['id']} 声明 {w}")
    if untagged:
        tag_fails.append(f"这些夹具没声明 branches（它证明哪条分支没人知道）：{untagged}")
    if unknown:
        tag_fails.append(f"这些 branches 没在 BRANCHES 登记（名字写错等于没覆盖）：{unknown}")
    details.append({"id": "<branch-tags>",
                    "why": "每条夹具声明的分支都真的落在那个计数器上",
                    "fails": tag_fails, "actual": None, "mis": []})

    covered = set()
    for c in data["cases"]:
        stats, mis_n = seen[c["id"]]
        for t in c.get("branches") or []:
            if t in BRANCHES and not _witness(t, stats, mis_n):
                covered.add(t)
    missing = [f"分支 {n} 没有夹具（{desc}）"
               for n, (desc, _k, _m) in BRANCHES.items() if n not in covered]
    details.append({"id": "<coverage>",
                    "why": f"分支覆盖 {len(BRANCHES)} 条",
                    "fails": missing, "actual": None, "mis": []})
    return details, len(details)


def main(argv):
    verbose = "-v" in argv
    details, total = run()
    bad = 0
    for d in details:
        if d["fails"]:
            bad += 1
            print(f"FAIL  {d['id']}  {d['why']}")
            for f in d["fails"]:
                print(f"        - {f}")
        else:
            print(f"PASS  {d['id']}  {d['why']}")
        if verbose and d["actual"] is not None:
            s = d["actual"]
            print(f"        multi={s['multi_ok']}/{s['multi_bad']} "
                  f"path_ok={s['path_ok']} path_bad={s['path_bad']} "
                  f"miss={s['path_miss']} amb={s['ref_ambiguous']} "
                  f"misq={len(d['mis'])}")
            for m in d["mis"]:
                print(f"        ! {m[:90]}")
    print()
    print(f"{total - bad}/{total} 通过")
    if bad:
        print("\n判据退化了。先看上面哪条 FAIL，再去动 app/graph/claims.py。")
    return 1 if bad else 0



if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 2.1 s，
# 留约 29 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "引用校验",
    "judges": "report:citation",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "eval/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_grader_gates.ClaimFixtureTest.test_missing_branch_is_caught",
}
