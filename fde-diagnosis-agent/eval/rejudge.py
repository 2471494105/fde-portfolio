# -*- coding: utf-8 -*-
"""对已落盘的判据输入重新打分：改判据不用重跑模型。

判据（eval.run_eval.judge）只读 (traj, state)、不查库，所以把这两个入参
存进 eval/replays/<run>/ 之后，改判据只需要重判，不必再花约 3 小时重跑 27 条。

它只回答一个问题：**这次改判据，把哪几条的结论翻过来了。**
不回答"新判据对不对"——那是参考解（eval/reference）和变异测试的事。

三种结局分开报（对齐 Inspect 的 scoring policy）：
    判了        新判据给出 pass / fail
    判据异常     judge 抛异常 = 判分代码坏了，既不算模型过也不算模型错
    不可比       快照里的题与当前代码里的题指纹不同，新旧判定不是同一道题

用法：
    python -X utf8 -m eval.rejudge              # 最新一份快照
    python -X utf8 -m eval.rejudge --list       # 列出所有快照
    python -X utf8 -m eval.rejudge --dir eval/replays/20261201_1430
    python -X utf8 -m eval.rejudge --json       # 机器可读
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REPLAY_ROOT = ROOT / "eval" / "replays"


def _latest_dir():
    if not REPLAY_ROOT.is_dir():
        return None
    dirs = [d for d in REPLAY_ROOT.iterdir() if d.is_dir()]
    if not dirs:
        return None
    return max(dirs, key=lambda d: d.name)


def _load(rdir):
    """读一份快照目录，返回 (条目列表, 读取失败列表)。"""
    items, broken = [], []
    for p in sorted(rdir.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            broken.append(f"{p.name}:{type(exc).__name__}")
            continue
        if not isinstance(d, dict) or "id" not in d or "state" not in d:
            broken.append(f"{p.name}:缺id或state")
            continue
        items.append(d)
    return items, broken


def main(argv=None):
    ap = argparse.ArgumentParser(description="对快照重新跑判据，不跑模型")
    ap.add_argument("--dir", default="", help="快照目录；空 = 最新一份")
    ap.add_argument("--list", action="store_true", help="只列出有哪些快照")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    if args.list:
        if not REPLAY_ROOT.is_dir():
            print("还没有任何快照：先跑一次 run_eval（会顺手落盘）")
            return 0
        dirs = sorted([d for d in REPLAY_ROOT.iterdir() if d.is_dir()], key=lambda d: d.name)
        if not dirs:
            print("eval/replays/ 为空：先跑一次 run_eval")
            return 0
        for d in dirs:
            print(f"  {d.name}   {len(list(d.glob('*.json')))} 条")
        return 0

    rdir = Path(args.dir) if args.dir else _latest_dir()
    if rdir is None or not rdir.is_dir():
        print("找不到快照目录：先跑一次 run_eval（会顺手落盘），或用 --list 看有哪些")
        return 2

    items, broken = _load(rdir)
    if not items:
        print(f"{rdir.name} 里没有可用的快照（坏文件 {len(broken)} 个）")
        for b in broken:
            print("  !", b)
        return 2

    # 判据在跑模型之外单独 import：只为了拿到最当前的 judge()，
    # 不触发任何一次模型调用。
    from eval.run_eval import judge
    from eval.reference import fingerprint
    from eval.trajectories import TRAJECTORIES

    by_id = {t["id"]: t for t in TRAJECTORIES}

    rows, flipped, errored, incomparable, missing = [], [], [], [], []
    unscored = []
    for d in items:
        cid = d["id"]
        traj_snap = d.get("traj") or {}
        state = d.get("state") or {}
        old = bool(d.get("verdict_at"))

        # 题目比对：快照里的题 vs 当前代码里的题。
        # 不一致说明改的是题不是尺子，新旧判定不能当"同一个东西的前后"比。
        cur = by_id.get(cid)
        if cur is None:
            missing.append(cid)
            same_case = False
        else:
            same_case = (fingerprint(traj_snap) == fingerprint(cur)
                         and d.get("traj_fp") == fingerprint(traj_snap))

        try:
            r = judge(traj_snap, state)
            verdict = r.get("verdict") or ("pass" if r.get("semantic_ok") else "fail")
            reasons = r.get("reasons") or []
            exc = ""
        except Exception as e:                      # 判分代码本身坏了
            verdict, reasons, exc = None, [], f"{type(e).__name__}: {e}"

        new = None if verdict is None else (verdict == "pass")
        row = {
            "id": cid, "old": old, "new": new, "verdict": verdict,
            "reasons": reasons, "exception": exc,
            "same_case": same_case, "flip": (new is not None and new != old),
        }
        rows.append(row)
        if exc:
            errored.append(row)
        elif verdict == "unscored":
            # 新判据说"这条判不出"：它既不是翻转成红，也不是翻转成绿。
            # 混进 flipped 会让人以为模型变差了，实际是仪器说不清。
            unscored.append(row)
        elif not same_case:
            incomparable.append(row)
        elif new != old:
            flipped.append(row)

    scored = [r for r in rows if r["new"] is not None and r["verdict"] != "unscored"]
    old_ok = sum(1 for r in scored if r["old"])
    new_ok = sum(1 for r in scored if r["new"])

    if args.json:
        print(json.dumps({
            "dir": str(rdir), "n": len(rows), "scored": len(scored),
            "old_ok": old_ok, "new_ok": new_ok,
            "flipped": flipped, "errored": errored,
            "unscored": [r["id"] for r in unscored],
            "incomparable": [r["id"] for r in incomparable],
            "missing": missing, "broken_files": broken,
        }, ensure_ascii=False, indent=1))
        return 0

    print(f"快照目录    {rdir}")
    print(f"用例        {len(rows)} 条（判了 {len(scored)}）")
    if broken:
        print(f"坏文件      {len(broken)} 个：{', '.join(broken)}")

    if flipped:
        print(f"\n翻转 {len(flipped)} 条（旧判定 → 新判定）：")
        for r in flipped:
            a, b = ("绿" if r["old"] else "红"), ("绿" if r["new"] else "红")
            tail = f"  reasons={r['reasons']}" if r["reasons"] else ""
            print(f"  {r['id']:<4} {a} → {b}{tail}")
    else:
        print("\n翻转        0 条（这次改判据没有改变任何一条的结论）")

    if incomparable:
        print(f"\n不可比 {len(incomparable)} 条（题改过，新旧不是同一道题）："
              f"{', '.join(r['id'] for r in incomparable)}")
    if unscored:
        print(f"\n判不出 {len(unscored)} 条（新判据说这条不进分母，既不算过也不算错）：")
        for r in unscored:
            print(f"  {r['id']:<4} {r['verdict']}  reasons={r['reasons'][:1]}")
    if errored:
        print(f"\n判据异常 {len(errored)} 条（判分代码自己坏了，不算模型过也不算错）：")
        for r in errored:
            print(f"  {r['id']:<4} {r['exception']}")
    if missing:
        print(f"\n当前代码里没有这些用例：{', '.join(missing)}")

    if scored:
        print(f"\n通过率      旧 {old_ok}/{len(scored)}"
              f"  →  新 {new_ok}/{len(scored)}")
    if len(scored) < len(rows):
        print(f"            分母只算判了的 {len(scored)} 条；"
              f"另有 {len(rows) - len(scored)} 条不进分子也不进分母")
    print("\n这份结果只说明判据改动让哪几条翻了，不说明新判据更对；"
          "后者要用 eval/reference 与变异测试确认。")
    return 0 if not errored else 1


if __name__ == "__main__":
    raise SystemExit(main())
