"""结论层判据回归：关键词落点（同义组）+ 反向断言，本地秒级复算。

为什么要有这个：judge 只有两条验证路——跑单测（只覆盖当场想到的形状）和
重跑全量（约 350 s）。中间那层空着，判据退化就只能等下一次全量才发现。
`check_criteria.py` 管的是引用校验（_verify_claims），**不管**结论落点；
这个脚本补的正是结论那一半。

它抓的不是"模型答得对"，是"判据没被放宽成答反了也能过"。
夹具里的 final 是合成的，期望值人工判定，不是从模型输出里抄的。

用法：
    python eval/check_verdict.py            # 通过/失败 + 退出码
    python eval/check_verdict.py -v         # 附带每条实际命中

约定：动 eval/conclusion_rules.py，或改 trajectories.py 里的
`final_keywords` / `final_reversed`，之后必须跑一遍。

覆盖边界（写出来，免得"全绿"被当成"全套已验证"）：
- 覆盖：同义组命中 / 反向断言命中 / 没设关键词返回 None / 跨用例不串扰
- 不覆盖：final_required、forbid_words、forbid_regex、steps_range、引用校验
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.conclusion_rules import judge_conclusion, norm  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "verdict_cases.json"


def _self_check():
    """没设关键词必须返回 None（判不了 ≠ 0 分）。

    27 条用例现在都设了关键词，夹具里没有这种真实样本，所以这一支只能在这里验。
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
