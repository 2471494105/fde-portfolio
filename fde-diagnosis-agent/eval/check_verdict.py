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


def main(argv):
    verbose = "-v" in argv
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    traj = {t["id"]: t for t in TRAJECTORIES}
    total = len(data["cases"]) + 1
    bad = 0

    # 自检：没设关键词的用例必须返回 None（判不了 ≠ 0 分）。
    # 27 条用例现在都设了关键词，夹具里没有这种真实样本，所以这一支在这里单测。
    empty = judge_conclusion([], [], norm("任意文本"))
    if empty[0] != [] or empty[1] is not None or empty[2] != []:
        print(f"FAIL  <self-check>  空关键词组的返回不对：{empty}")
        bad += 1
    else:
        print("PASS  <self-check>  没设关键词 → kw_rate 为 None（判不了 ≠ 0 分）")

    for c in data["cases"]:
        t = traj.get(c["case_id"])
        if t is None:
            print(f"FAIL  {c['id']}  用例 {c['case_id']} 不在 trajectories.py 里")
            bad += 1
            continue
        kw_hit, kw_rate, rev = judge_conclusion(
            t.get("final_keywords"), t.get("final_reversed"), norm(c["final_text"]))
        exp = c["expect"]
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

        if fails:
            bad += 1
            print(f"FAIL  {c['id']}  {c['why']}")
            for f in fails:
                print(f"        - {f}")
        else:
            print(f"PASS  {c['id']}  {c['why']}")
            if verbose:
                print(f"        kw_rate={kw_rate} kw_hit={kw_hit} reversed={rev}")

    print()
    print(f"{total - bad}/{total} 通过")
    if bad:
        print("\n结论判据退化了。先看上面哪条 FAIL，再去动 eval/conclusion_rules.py"
              " 或 trajectories.py。")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
