"""夹具的期望值由判据现算，人只批准「这句话答得对不对」。

为什么不是手抄：期望值手写等于给同一个判断存了两份事实，改判据或改用例时
两份各自漂移，谁也不知道哪份是当前的。这里把「人判」与「机算」分开：

- 人写的：`final_text`（这句话本身）、`source`（synthetic / real）、`why`（为什么它该判过/判死）
- 机算的：`expect`（kw_rate / kw_hit / reversed / soft），来自 `judge_conclusion`

`expect` 仍然落盘，因为它承担另一件事：**快照**。判据一旦退化，现算值会与
这份「人批准过的旧值」不同，check_verdict 立刻红。这就是 approval testing 的
received/approved 关系——不是两份事实，是一份事实的「当前值」与「上次批准值」。

用法：
    python eval/fixtures_build.py --check   # 不写盘，只 diff；exit 1 = 快照已过期
    python eval/fixtures_build.py --write   # 人看过 diff 后再执行，重写 expect 与头

头的 `grader_hash` 记的是批准这批快照时判据代码的指纹。判据改了而没重批，
check_verdict 会红：旧尺子的期望值不能拿来验新尺子。
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import meta  # noqa: E402
from eval.conclusion_rules import judge_conclusion, norm  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "verdict_cases.json"

# 每条快照的字段顺序固定，避免 --write 之后整份文件 diff 全是噪声。
FIELDS = ("kw_rate", "kw_hit", "reversed", "soft")


def derive(case, traj):
    """按当前判据算这条夹具的期望值。"""
    kw_hit, kw_rate, rev, soft = judge_conclusion(
        traj.get("final_keywords"), traj.get("final_reversed"), norm(case["final_text"]))
    exp = {
        "kw_rate": None if kw_rate is None else round(kw_rate, 3),
        "kw_hit": kw_hit,
        "reversed": rev,
        # 空也写出来：字段恒在，diff 才可比；缺字段和空列表是同一件事的两种写法。
        "soft": [x["phrase"] for x in soft],
    }
    return exp


def _field_equal(f, old, new):
    """期望值逐项比。kw_rate 用三位小数比，None 与 0 必须分开。"""
    if f == "kw_rate":
        if old is None or new is None:
            return old is None and new is None
        return round(float(old), 3) == round(float(new), 3)
    return old == new


def diff(data):
    """返回 [(case_id, 字段, 快照值, 现算值)]。"""
    traj = {t["id"]: t for t in TRAJECTORIES}
    out = []
    for c in data["cases"]:
        t = traj.get(c.get("case_id"))
        if t is None:
            continue  # 用例不存在由 check_verdict 报，这里只算数
        now = derive(c, t)
        for f in FIELDS:
            old, new = c["expect"].get(f), now.get(f)
            if not _field_equal(f, old, new):
                out.append((c["id"], f, old, new))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true", help="重写 expect 与 grader_hash")
    ap.add_argument("--check", action="store_true", help="只 diff（默认行为，写出来是为了命令自解释）")
    args = ap.parse_args(argv)

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    curl_hash = meta.grader_hash()
    outdated = diff(data)
    head_stale = data.get("grader_hash") != curl_hash

    if args.write:
        traj = {t["id"]: t for t in TRAJECTORIES}
        for c in data["cases"]:
            t = traj.get(c.get("case_id"))
            if t is not None:
                c["expect"] = derive(c, t)
        data["grader_hash"] = curl_hash
        data["approved_at"] = date.today().isoformat()
        # 这份 expect 不是人抄的，是判据现算后被人批准的值。写在文件头，
        # 是为了让后来的人一眼看出该改文本还是该怀疑判据。
        data.setdefault("expect_source", "derived:judge_conclusion")
        FIXTURE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
        print(f"已写入 {len(data['cases'])} 条快照，grader_hash={curl_hash}")
        return 0

    if not outdated and not head_stale:
        print(f"一致：{len(data['cases'])} 条快照按现判据重算全部相同，grader_hash={curl_hash}")
        return 0
    if head_stale:
        print(f"头里的 grader_hash={data.get('grader_hash')}，当前={curl_hash}"
              "——判据改过，快照必须重批")
    for cid, f, old, new in outdated:
        print(f"过期 {cid} · {f}: 快照 {old!r} → 现算 {new!r}")
    print(f"\n{len(outdated)} 处不一致。先看 diff，确认是判据改动而不是夹具写错，"
          "再跑 --write")
    return 1


if __name__ == "__main__":
    sys.exit(main())
