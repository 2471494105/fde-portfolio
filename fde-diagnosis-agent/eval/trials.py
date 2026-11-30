"""pass^k：同一条用例跑 N 轮，报"稳住没"而不是"这次过没过"。

一手依据（Anthropic《Demystifying evals for AI agents》）：

    Because model outputs vary between runs, we run multiple trials, and
    evaluate each one. ... **pass@k** (at least one success in k trials) vs
    **pass^k** (all k trials succeed). 一个单次 75% 的任务，跑 3 次全过的
    概率只有 0.75^3 ≈ 42%。

为什么这套系统必须有它
----------------------
2026-11-30 实测：同一份合并后代码，H1/I8/M2 在两次全量之间互换红绿；
`--only=H1,I8,M2` 连跑 3 次的结果是 H1 3/3 绿、M2 3/3 绿、**I8 0/3 红**。
也就是说 24/27 这个数字里混着三种东西：稳定的绿、稳定的红、会抖的绿。
只报一次全量＝把"运气"当成"能力"，而答辩现场被追问一句"再跑一次还是这个数吗"
就答不上来。

这个脚本干两件事：
1. **隔离**：每轮开跑之前把库复位到种子态（`reset.py` 备份并清空 work_orders，
   再重放 `data/seed/002_data.sql`）。不隔离就串联——Anthropic 原文：
   "Unnecessary shared state between runs ... can cause correlated failures"，
   并且"Shared state can also artificially inflate performance"。
2. **聚合**：把 N 份报告按用例对齐，算 pass@1 / pass@k / pass^k，并列出
   flaky（抖的）与 stable_red（稳红）两份名单。

注意：**每轮是一次独立的子进程**，不是在同一进程里循环。checkpointer 与
若干单例在进程内共享，循环会污染第二轮；而且子进程崩溃不会带走前几轮结果。

用法：
    python eval/trials.py --n=3                      # 全量跑 3 轮（约 3 × 350 s）
    python eval/trials.py --n=3 --only=H1,I8,M2      # 只跑 3 条（约 3 × 40 s）
    python eval/trials.py --n=3 --no-reset           # 已知库是种子态时跳过复位

输出：
    eval/trials_<时间戳>.json      聚合结果（含每轮报告路径与四轴）
    eval/trials_<时间戳>_<i>.log   每轮 run_eval 的完整输出

退出码：0 = 跑完且聚合成功；1 = 某一轮跑挂；3 = 复位失败（起点不确定，不许继续）。
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DSN = "postgresql://postgres:postgres@localhost:5432/fde_rag"
SEED_SQL = ROOT / "data" / "seed" / "002_data.sql"
REPORT_DIR = ROOT / "eval"

# 种子重放之后应有的行数。与 scripts/preflight.py 的 SEED_COUNTS 同一口径；
# 这里再写一遍是刻意的：那条链断过一次（"文档写着已复位、实测 work_orders=4"），
# 两个地方各自断言，才有机会在其中一个失守时被另一个抓住。
SEED_COUNTS = {"devices": 5, "work_orders": 1, "defect_logs": 1000, "alarms": 8}

AXES = ("model", "code_hash", "cases_hash", "seed_hash", "grader_hash")


class ResetError(RuntimeError):
    """复位失败。单独一类：起点不确定时不是"这一轮没过"，是"这组数字不成立"。"""


# ---- 复位 -----------------------------------------------------------------

def reset_to_seed(dsn=DSN, sql_path=SEED_SQL) -> dict:
    """清空并重放种子，返回重放后的四表行数。失败抛异常，不静默继续。

    顺序是"先备份清空、再重放"而不是直接重放：`002_data.sql` 里带 TRUNCATE，
    直接重放会让上一轮建出来的工单无声消失；先走 reset.py 至少留一份
    `mock_qms/backups/*.json`。
    """
    from mock_qms.reset import reset_work_orders
    reset_work_orders(dry=False, backup=True)

    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dsn, autocommit=True) as conn:
        # ClientCursor 走简单查询协议，能整段执行带 BEGIN/COMMIT 的脚本；
        # 普通 cursor 是扩展协议，多语句会直接报错。注意它不是 conn.cursor() 的参数，
        # 而是拿连接直接构造（psycopg3 的接口就是这样）。
        cursor = psycopg.ClientCursor(conn)
        cursor.execute(sql_path.read_text(encoding="utf-8"))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT (SELECT count(*) FROM devices) AS devices,"
                " (SELECT count(*) FROM work_orders) AS work_orders,"
                " (SELECT count(*) FROM defect_logs) AS defect_logs,"
                " (SELECT count(*) FROM alarms) AS alarms")
            counts = {k: int(v) for k, v in cur.fetchone().items()}
    return counts


def seed_mismatch(counts):
    """行数与种子态不符的地方，返回人话列表（空 = 已复位）。"""
    return [f"{k}={counts.get(k)}，种子态应为 {want}"
            for k, want in SEED_COUNTS.items() if counts.get(k) != want]


# ---- 聚合（纯函数：用现成报告就能验，不必真跑） ----------------------------

def aggregate(reports):
    """把 N 份报告按用例对齐，算 pass@1 / pass@k / pass^k。

    `reports` 是已解析的报告列表（每个含 meta / results）。
    某一份里缺某条用例时记 None（未评测），既不算过也不算红——
    把它当红会把"没跑"记到模型头上，当绿则等于白送一次。
    """
    order = []
    for r in reports:
        for item in r.get("results") or []:
            if item["id"] not in order:
                order.append(item["id"])
    n_trials = len(reports)

    cases = []
    for cid in order:
        outcomes = []
        for r in reports:
            hit = next((x for x in r.get("results") or [] if x["id"] == cid), None)
            outcomes.append(None if hit is None else bool(hit.get("semantic_ok")))
        judged = [o for o in outcomes if o is not None]
        # 缺轮不等于红，也不等于绿：评不全就不能声称"稳"（pass^k 置 None），
        # 但 pass@1 / pass@k 仍可算，口径写在字段名里。
        complete = bool(judged) and len(judged) == n_trials
        cases.append({
            "id": cid,
            "outcomes": outcomes,
            "judged": bool(judged),
            "complete": complete,
            "pass_at_1": bool(judged[0]) if judged else None,
            "any_pass": any(judged) if judged else None,
            "all_pass": all(judged) if complete else None,
        })

    n_cases = len([c for c in cases if c["judged"]])
    # 抖 = 既过过、也红过；稳红 = 一次没过。判定只拿"真评到的轮次"算，
    # 缺测的轮次不进任何一边——把它当红是记到模型头上，当绿是白送一次。
    flaky = [c["id"] for c in cases
             if c["complete"] and c["any_pass"] and not c["all_pass"]]
    stable_red = [c["id"] for c in cases if c["complete"] and not c["any_pass"]]
    stable_green = [c["id"] for c in cases if c["all_pass"]]
    incomplete = [c["id"] for c in cases if c["judged"] and not c["complete"]]

    axes = {}
    for k in AXES:
        vals = sorted({str((r.get("meta") or {}).get(k)) for r in reports})
        axes[k] = vals

    return {
        "n_trials": n_trials,
        "n_cases": n_cases,
        "cases": cases,
        "flaky": flaky,
        "stable_red": stable_red,
        "stable_green": stable_green,
        # 评不全的条数：只跑了部分轮次（例如中途某轮漏跑），不能声称"稳"。
        "incomplete": incomplete,
        # 三档口径必须分开报：只有 pass@1 会把运气当能力，
        # 只有 pass^k 会掩盖"某条其实经常过"。
        "pass_at_1_rate": _rate([c["pass_at_1"] for c in cases]),
        "pass_at_k_rate": _rate([c["any_pass"] for c in cases]),
        "pass_caret_k_rate": _rate([c["all_pass"] for c in cases]),
        "axes": axes,
        "axes_mixed": [k for k, v in axes.items() if len(v) > 1],
    }


def _rate(flags):
    vals = [bool(f) for f in flags if f is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


# ---- 编排 -----------------------------------------------------------------

def _pick_report(prev_mtime):
    """挑出这一轮写出的报告。

    判据是"mtime 严格晚于开跑前所有报告的 mtime 最大值"，不用"新增了哪个
    文件名"：`run_eval` 的文件名精度是分钟，两轮落在同一分钟会覆盖同名文件。
    也不要用 `time.time()` 减出来的时间窗——上一轮的落盘时刻正好贴着下一轮的
    开跑时刻，窗口边界会把上一轮的产物算进来（2026-11-30 第一版就死在这里：
    第 2 轮命中了第 1 轮和它自己的两份报告）。
    `report_eval.json` 是"最新一次全量"的副本，不算这一轮的产物。
    """
    hits = [p for p in REPORT_DIR.glob("report_*.json")
            if p.name != "report_eval.json" and p.stat().st_mtime > prev_mtime]
    return sorted(hits, key=lambda p: p.stat().st_mtime)


def run_trials(n, pass_args, reset=True, label=""):
    """跑 n 轮，返回 (聚合结果, 每轮报告路径)。任何一轮跑挂就抛异常。"""
    paths = []
    for i in range(1, n + 1):
        print(f"\n===== 第 {i}/{n} 轮 =====")
        if reset:
            try:
                counts = reset_to_seed()
            except Exception as exc:
                raise ResetError(f"第 {i} 轮复位失败：{type(exc).__name__}: {exc}") from exc
            bad = seed_mismatch(counts)
            if bad:
                raise ResetError("复位后库不是种子态：" + "；".join(bad))
            print("库已复位：" + " ".join(f"{k}={v}" for k, v in counts.items()))

        log_path = REPORT_DIR / f"trials_{label}_{i}.log"
        prev_mtime = max([p.stat().st_mtime for p in REPORT_DIR.glob("report_*.json")]
                         or [0])
        started = time.time()
        with log_path.open("w", encoding="utf-8") as log:
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "eval" / "run_eval.py"),
                 *pass_args],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8")
            log.write(proc.stdout or "")
        print((proc.stdout or "").strip()[-1200:])
        if proc.returncode != 0:
            raise RuntimeError(
                f"第 {i} 轮 run_eval 退出码 {proc.returncode}；完整输出见 {log_path.name}")

        hits = _pick_report(prev_mtime)
        if len(hits) != 1:
            raise RuntimeError(f"第 {i} 轮没有产出唯一一份报告，实际命中："
                               f"{[p.name for p in hits]}")
        # 立刻存一份带轮次的副本：同名覆盖、后续清理都不能影响已跑完的那一轮。
        keep = REPORT_DIR / f"trials_{label}_r{i}.json"
        shutil.copyfile(hits[0], keep)
        print(f"第 {i} 轮完成，用时 {time.time() - started:.1f}s，报告 {hits[0].name}")
        paths.append(keep)

    reports = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    return aggregate(reports), paths


def print_report(agg, paths):
    print("\n=== pass^k 汇总 ===")
    print(f"轮数 {agg['n_trials']}   用例 {agg['n_cases']}")

    def pct(x):
        return "未评测" if x is None else f"{x * 100:.1f}%"

    print(f"pass@1      {pct(agg['pass_at_1_rate'])}   （只跑第一轮会得到的数）")
    print(f"pass@k      {pct(agg['pass_at_k_rate'])}   （k 轮里至少过一次，乐观口径）")
    print(f"pass^k      {pct(agg['pass_caret_k_rate'])}   （k 轮全过；这才是稳定性）")
    if agg["axes_mixed"]:
        print(f"!! 各轮的四轴不一致：{agg['axes_mixed']}——这 N 轮不该横向合并，"
              "先查哪一轮换了代码/判据/库")
    print()
    print("用例    " + " ".join(f"第{i + 1}轮" for i in range(agg["n_trials"]))
          + "  判定")
    for c in agg["cases"]:
        cells = ["  -  " if o is None else (" 绿  " if o else " 红  ")
                 for o in c["outcomes"]]
        if not c["judged"]:
            tag = "未评测"
        elif not c["complete"]:
            tag = "评不全"
        elif c["all_pass"]:
            tag = "稳定绿"
        elif c["any_pass"]:
            tag = "抖动"
        else:
            tag = "稳定红"
        print(f"{c['id']:<6}  " + " ".join(cells) + f"  {tag}")

    if agg["flaky"]:
        print(f"\n抖动（{len(agg['flaky'])} 条）：{', '.join(agg['flaky'])}")
        print("  这批要按 pass^k 报；单轮绿不能当成能力。")
    if agg["stable_red"]:
        print(f"稳定红（{len(agg['stable_red'])} 条）：{', '.join(agg['stable_red'])}")
        print("  稳定红是真缺陷，不是抖动——改判据只会把假红洗干净，不会让它真过。")
    if agg.get("incomplete"):
        print(f"评不全（{len(agg['incomplete'])} 条）：{', '.join(agg['incomplete'])}")
        print("  缺轮次的那几条不进 pass^k 的分子也不进分母，别把它们算成绿或红。")
    for k, v in agg["axes"].items():
        print(f"  {k}: {', '.join(v)}")


def main(argv):
    ap = argparse.ArgumentParser(description="同一条用例跑 N 轮，报 pass^k")
    ap.add_argument("--n", type=int, default=3, help="轮数（默认 3）")
    ap.add_argument("--only", default=None, help="透传给 run_eval 的用例 id 列表")
    ap.add_argument("--no-reset", action="store_true",
                    help="已知库是种子态时跳过复位（会打印 !! 留痕）")
    args, rest = ap.parse_known_args(argv)

    pass_args = list(rest)
    if args.only:
        pass_args.append(f"--only={args.only}")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    label = f"{stamp}" + ("_only" if args.only else "")
    if args.no_reset:
        print("!! 跳过了每轮复位：多轮之间共享 work_orders，建单类用例会串联，"
              "这组数字不能当 pass^k 引用\n")

    try:
        agg, paths = run_trials(args.n, pass_args, reset=not args.no_reset,
                                label=label)
    except ResetError as exc:
        print(f"\n!! {exc}")
        print("   起点不确定，后续轮次不再继续；先修复位再来。")
        return 3
    except RuntimeError as exc:
        print(f"\n!! {exc}")
        return 1
    except Exception:
        traceback.print_exc()
        return 1

    print_report(agg, paths)
    out = REPORT_DIR / f"trials_{label}.json"
    out.write_text(json.dumps({
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "trials": [p.name for p in paths],
        "aggregate": agg,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n聚合结果已写入 {out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
