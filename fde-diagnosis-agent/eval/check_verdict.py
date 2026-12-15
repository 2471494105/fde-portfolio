"""结论层判据回归：关键词落点（同义组）+ 反向断言，本地秒级复算。

为什么要有这个：judge 只有两条验证路——跑单测（只覆盖当场想到的形状）和
重跑全量（约 350 s）。中间那层空着，判据退化就只能等下一次全量才发现。
`check_criteria.py` 管的是引用校验（_verify_claims），**不管**结论落点；
这个脚本补的正是结论那一半。

它抓的不是"模型答得对"，是"判据没被放宽成答反了也能过"。
夹具里的 final 是合成的，期望值由 judge_conclusion 现算、落盘成人批准的快照
（`eval/fixtures_build.py`），不是手抄的第二份事实。

用法：
    python eval/check_verdict.py            # 通过/失败 + 退出码
    python eval/check_verdict.py -v         # 附带每条实际命中

约定：动 eval/conclusion_rules.py，或改 trajectories.py 里的
`final_keywords` / `final_reversed`，之后必须跑一遍，且要重批快照
（`eval/fixtures_build.py --write`）。

覆盖边界（写出来，免得"全绿"被当成"全套已验证"）：
- 覆盖：同义组命中 / 反向断言硬命中 / 元否定豁免（soft）/ 没设关键词返回 None /
  跨用例不串扰 / 每个有 final_keywords 的用例至少一条正例 / 判据指纹与快照同代
- 不覆盖：final_required、forbid_words、forbid_regex、steps_range、引用校验
  （claim 层的分支由 eval/check_criteria.py 管）
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import meta  # noqa: E402
from eval.conclusion_rules import judge_conclusion, norm  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "verdict_cases.json"


# 覆盖按「判据分支」算，不按「用例 × 正反两半」算。
# 依据（一手）：OpenAI evals 把一条样本拆成 input / ideal / 打分器三段，覆盖问的是
# 「打分器的每条路走过没有」，不是「每个 input 配几个 ideal」；Inspect AI 的
# Score.unscored 也把「判不了」单列一格。按用例×2 铺，铺到 42 条也仍在同一个
# 分支上反复打转——2026-12-02 的审计正是这个结果（17 条只碰过 5 个用例）。
# 失效条件：判据新增分支（如「部分命中算不算过」的口径变化）时，这张表要同步加行，
# 否则新分支没有样本也不会红——表就是覆盖的定义，漏登记等于漏覆盖。
BRANCHES = {
    "kw:all": ("关键词全落点命中（kw_rate=1.0）",
               lambda e, t: e.get("kw_rate") == 1.0),
    "kw:partial": ("关键词部分命中（0 < kw_rate < 1）",
                   lambda e, t: isinstance(e.get("kw_rate"), (int, float))
                   and 0 < float(e["kw_rate"]) < 1),
    "kw:none": ("用例没设关键词（kw_rate=None，判不了 ≠ 0 分）",
                lambda e, t: e.get("kw_rate") is None),
    "rev:hard": ("反向断言硬命中（判死）",
                 lambda e, t: bool(e.get("reversed"))),
    "rev:soft": ("反向断言被元否定包住（不判死，只进 review_flags）",
                 lambda e, t: bool(e.get("soft"))),
    "rev:absent": ("用例有 final_reversed 而这句话没触发（证明没误杀）",
                   lambda e, t: bool(t.get("final_reversed")) and not e.get("reversed")),
}


def _positive(case, traj):
    """这条夹具算不算该用例的「正例」（答对了，判据不该杀它）。

    有 final_keywords 的用例，正例必须全落点命中；没有关键词的用例，
    正例就是 kw_rate 为 None 且不触发反向断言。
    带 soft 的不算正例：它没被判死，但判据自己标了「像是答反了」，
    拿它证明「不误杀」会把 review_flags 的噪声算成清白。
    """
    e = case["expect"]
    if e.get("reversed") or e.get("soft"):
        return False
    if traj.get("final_keywords"):
        return e.get("kw_rate") == 1.0
    return e.get("kw_rate") is None


def _coverage(cases, traj):
    """分支覆盖 + 每用例正例，返回失败说明列表。"""
    fails = []
    for name, (desc, pred) in BRANCHES.items():
        if not any(pred(c["expect"], traj.get(c["case_id"]) or {}) for c in cases):
            fails.append(f"分支 {name} 没有夹具（{desc}）")

    # 只要求「有 final_keywords 的用例」有正例：没有判据的用例杀不掉任何答案，
    # 给它配正例只是为了凑数。依据见 eval/FIXTURES.md D2。
    lacking = []
    for t in TRAJECTORIES:
        if not t.get("final_keywords"):
            continue
        ok = any(c["case_id"] == t["id"] and _positive(c, t) for c in cases)
        if not ok:
            lacking.append(t["id"])
    if lacking:
        fails.append(f"这些用例有 final_keywords 却一条正例都没有（判据误杀时无人报警）：{lacking}")
    return fails


def _self_check():
    """没设关键词必须返回 None（判不了 ≠ 0 分）。

    函数层这一支在这里验；夹具层现在也有真实样本（I3 没有 final_keywords），
    两者都要，因为夹具证明的是「用例走到这一支」，自检证明的是「函数不依赖用例」。
    """
    empty = judge_conclusion([], [], norm("任意文本"))
    if empty[0] != [] or empty[1] is not None or empty[2] != [] or empty[3] != []:
        return [f"空关键词组的返回不对：{empty}"]
    return []


def check(case, traj):
    """判一条夹具，返回 (失败说明列表, (kw_hit, kw_rate, rev_hit))。

    期望值逐项比，不是只比"过没过"：`kw_rate` 相同而 `reversed` 变了，
    正是"答反了也能过"的形态，只看总数会漏掉。
    """
    kw_hit, kw_rate, rev, soft = judge_conclusion(
        traj.get("final_keywords"), traj.get("final_reversed"), norm(case["final_text"]))
    exp = case["expect"]
    fails = []
    exp_rate = exp.get("kw_rate")
    if exp_rate is None:
        if kw_rate is not None:
            fails.append(f"kw_rate={kw_rate}，期望 None（这条用例没设关键词）")
    elif kw_rate is None or round(kw_rate, 3) != round(float(exp_rate), 3):
        fails.append(f"kw_rate={kw_rate}，期望 {exp_rate}")
    if kw_hit != exp.get("kw_hit"):
        fails.append(f"kw_hit={kw_hit}，期望 {exp.get('kw_hit')}")
    if rev != exp.get("reversed"):
        fails.append(f"reversed={rev}，期望 {exp.get('reversed')}")
    # 软命中（被元否定包住、不判死）也要逐条比：放松一处误杀，
    # 最容易的副作用是把真反话一起放过，那会表现为 reversed 少了一项。
    if "soft" in exp:
        got = [x["phrase"] for x in soft]
        if got != exp["soft"]:
            fails.append(f"soft={got}，期望 {exp['soft']}")
    return fails, (kw_hit, kw_rate, rev)


def run(fixture=None):
    """跑全部夹具，返回 (明细列表, 总条数)。

    明细每条是 {"id", "why", "fails", "actual"}；`fails` 非空即这条被判定据退化。
    做成可导入的形状，是为了让 `run_eval._fixture_preflight()` 能在全量之前
    用同一份判定（而不是另写一遍、两处各说各话）。
    """
    path = Path(fixture) if fixture else FIXTURE
    data = json.loads(path.read_text(encoding="utf-8"))
    traj = {t["id"]: t for t in TRAJECTORIES}
    # 夹具来源必须机器可查：2026-12-01 的 H2 误杀，12 条夹具（全是照规则编的
    # 形状）一条都没抓到。只造不抄，覆盖的是"写夹具的人想到的句式"。
    # 门槛取 2 的依据：至少一条是"曾被判死的真实句"（H2 那句），
    # 另一条是别的真实答法，两条就能暴露"规则只对编出来的形状有效"。
    # 失效条件：真实轨迹全部消失（replays 不随仓库走）时，这条只剩标注，
    # 不代表这些句子当时真的来自模型。
    details = [{
        "id": "<self-check>",
        "why": "没设关键词 → kw_rate 为 None（判不了 ≠ 0 分）",
        "fails": _self_check(),
        "actual": None,
    }]
    for c in data["cases"]:
        t = traj.get(c["case_id"])
        if t is None:
            details.append({
                "id": c["id"],
                "why": c["why"],
                "fails": [f"用例 {c['case_id']} 不在 trajectories.py 里"],
                "actual": None,
            })
            continue
        fails, actual = check(c, t)
        details.append({"id": c["id"], "why": c["why"],
                        "fails": fails, "actual": actual})

    unmarked = [c["id"] for c in data["cases"]
                if c.get("source") not in ("synthetic", "real")]
    real_n = sum(1 for c in data["cases"] if c.get("source") == "real")
    src_fails = []
    if unmarked:
        src_fails.append(f"这些夹具没标 source（synthetic / real）：{unmarked}")
    if real_n < 2:
        src_fails.append(f"真实轨迹句子只有 {real_n} 条，要求 ≥2（只造不抄的夹具抓不到误杀）")
    details.append({"id": "<fixture-source>",
                    "why": f"夹具来源：real {real_n} 条 / 共 {len(data['cases'])} 条",
                    "fails": src_fails, "actual": None})

    # 快照必须与当前尺子同代。SWE-bench 的 FAQ 明说同一个 run_id 换 patch 会复用
    # 旧结果——身份不含内容，结果就不可信。这里反过来用：内容变了，批准值必须重批，
    # 否则「判据被验证过」这句话指的是上一版判据。
    # 失效条件：判据改动确实不影响结论层（如只改了步骤预算），会误报一次；
    # 那时重跑 fixtures_build.py --write 即可，误报的代价是一次确认，不是一条漏网。
    cur = meta.grader_hash()
    head_fails = []
    if data.get("grader_hash") != cur:
        head_fails.append(
            f"快照批准的判据指纹是 {data.get('grader_hash')}，当前是 {cur}"
            "——判据改过，旧期望值不能验新尺子，跑 eval/fixtures_build.py --write 重批")
    details.append({"id": "<grader-hash>",
                    "why": "夹具快照与判据同代",
                    "fails": head_fails, "actual": None})

    details.append({"id": "<coverage>",
                    "why": f"分支覆盖 {len(BRANCHES)} 条 + 有用例的正例",
                    "fails": _coverage(data["cases"], traj), "actual": None})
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
                kw_hit, kw_rate, rev = d["actual"]
                print(f"        kw_rate={kw_rate} kw_hit={kw_hit} reversed={rev}")

    print()
    print(f"{total - bad}/{total} 通过")
    if bad:
        print("\n结论判据退化了。先看上面哪条 FAIL，再去动 eval/conclusion_rules.py"
              " 或 trajectories.py。")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 0.2 s，
# 留约 300 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "报告版面",
    "judges": "report:layout",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "eval/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_grader_gates.VerdictFixtureTest.test_expectation_drift_is_caught",
}
