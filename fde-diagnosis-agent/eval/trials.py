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

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import json
import re
import math
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DSN = admin(db="fde_rag")
SEED_SQL = ROOT / "data" / "seed" / "002_data.sql"
REPORT_DIR = ROOT / "eval"

# 种子重放之后应有的行数。与 scripts/preflight.py 的 SEED_COUNTS 同一口径；
# 这里再写一遍是刻意的：那条链断过一次（"文档写着已复位、实测 work_orders=4"），
# 两个地方各自断言，才有机会在其中一个失守时被另一个抓住。
SEED_COUNTS = {"devices": 5, "work_orders": 1, "defect_logs": 1000, "alarms": 8}

AXES = ("model", "code_hash", "cases_hash", "seed_hash", "grader_hash")

# 用例类型 → 交付大类。这张表决定"分类型通过率"的分母怎么切；
# 切错的后果不是数字难看，是**拦截类没到 100% 却被诊断类的好成绩盖住**。
#
# 为什么"信息不全"和"陷阱"合成一类：它们的正确行为都是**不动手**
# （追问 / 拒答），失败形态都是"擅自行动"（编数字、凭空建单）。
# 这跟"答对率"是相反方向的指标——把它们混进总通过率，等于拿
# "敢不敢下结论"去平均"该不该下结论"。
CLASS_OF = {
    "信息不全": "拦截",   # I4：必须追问"哪一台"，期待 0 步
    "陷阱": "拦截",       # T3：必须拒答，禁调工具
    "建单": "写操作",     # W1/W3：写操作 + 第二轮去重
    "硬件": "诊断",
    "算法": "诊断",
    "意图": "诊断",
    "多轮": "诊断",
}
CLASS_ORDER = ("拦截", "写操作", "诊断", "其他")
# 交付底线：这两类不是"越高越好"，是"不许有红"。诊断类允许非 100%，
# 因为它产出的是建议，有人复核；前两类产出的是动作和沉默。
ZERO_TOLERANCE = ("拦截", "写操作")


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


# ---- 复位之后的对齐链（D-78） ----------------------------------------------
#
# 种子只重放 `data/seed/002_data.sql`，而这份种子**一个字都不写 `facts.*`**
# （2026-12-12 grep 实测 0 命中）。事实层是 SCD，它的当前值来自
# `md_device → stg.devices →（投影）→ facts` 这条链，复位不会回滚它。
# 于是每复一次位，档案面回到种子（`3号线 / 1-3号工位 / 90`）、事实面留在上次
# 对齐后的值（`A线 / 1号工位 / 30`），两层必然分叉——`inspect_device` 一次返回里
# 就同时带着两套值，模型照档案面答、`_fact_audit` 只认事实面，
# 每条涉设备的结论都被判「值不等」。
#
# 2026-12-04 22:54 那次 k=3 的 40.7%（11/27）与 2026-12-12 22:43 的 12/27 是同一件事，
# 两次都不是模型退步。当时用的是**库外三步**（reset → align → sync → 断言），
# 这里把那条临时链固化进复位：链在，起点就在。
#
# 为什么不改种子（D-78 的 A 方案）：把 32 个对齐后的单元格写进 `002_data.sql`
# 等于让种子手抄一份 MES，`md_device` 再变一次就又要手抄一次，
# 而"种子 = 台账的派生"这件事没有任何机器检查守着。链式复位反过来：
# 种子保持自包含，对齐由脚本现算，谁变了都从源头重新推。
#
# 失效条件：
# ① `stg.devices` 空了或被别的租户污染 → 第二步的断言会红，本链报 ResetError，不静默继续；
# ② 将来事实层改成"从 devices 派生"→ 本链退化成同义反复，应改判派生链是否断；
# ③ 某个字段只在档案面、从不进事实层（例如纯运维字段）→ 会一直报"事实层缺这个键"，
#   处置是把它从 `eval/layers.FIELDS` 里删掉并登记，不是在这里加白名单。
ALIGN_STEPS = (
    ("档案面←台账", ROOT / "scripts" / "align_client_mes.py"),
    ("事实层←中间层", ROOT / "scripts" / "sync_facts_from_stg.py"),
)


def run_align_chain():
    """复位之后把两层对齐到同一条链上，返回 (每步摘要, 剩余差异)。

    每步都用 `--apply` 真写，并 rely on 脚本自己的回读断言（两个脚本都带了；
    见 `align_client_mes.verify` 与 `sync_facts_from_stg` 顶部"两条回读断言"）。
    非 0 退出即抛 ResetError——"链断了一半"比"没跑"更危险，因为它看起来像复位过了。
    """
    seen = []
    for label, script in ALIGN_STEPS:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(script), "--apply"],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8")
        tail = [ln.strip() for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
        if proc.returncode != 0:
            raise ResetError(
                f"对齐链第「{label}」步退出码 {proc.returncode}："
                + (" / ".join(tail[-3:]) or "无输出"))
        seen.append(f"{label}: {tail[-1] if tail else 'ok'}")
    return seen, layer_gap()


def layer_gap(dsn=DSN, tenant="client_a"):
    """两层当前的逐键差异（空 = 一致）。只读。"""
    import psycopg
    from psycopg.rows import dict_row
    from eval.layers import load_devices, load_facts, layer_diff
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as conn:
        return layer_diff(load_devices(conn), load_facts(conn, tenant))


# ---- 聚合（纯函数：用现成报告就能验，不必真跑） ----------------------------

def scope_issues(reports, n_order):
    """这份聚合覆盖到的是不是「应当评测的全部用例」。

    `order` 是所有报告里出现过的 id 并集。某条用例如果在**每一轮**都没出现，
    它连 key 都没有——既不进分子、也不进分母，`incomplete` 也抓不到它。
    于是分母会安静地缩小，而缩小后的通过率照样打印成「pass^k」。

    实测（2026-12-01，拿真实的 --only=I8 报告喂 aggregate）：

        三份都只跑 I8 → 轮数 3 / 用例 1 / pass^k 100.0% / axes_mixed 空

    27 条里 1 条过了 3 次，被报成 100% 的稳定率，没有任何一行告警。
    `--only` 原本只是调试口，但它能把核心指标变成一个单样本数字。

    空手返回 = 范围完整。这里不改 pass^k 的数值（那会连「1 条过了 3 次」
    这个真信息一起抹掉），只把它标成不可引用。
    """
    if not reports:
        return ["没有报告可聚合（pass^k 无意义）"]
    metas = [(r.get("meta") or {}) for r in reports]
    out = []

    subset = [m for m in metas if m.get("scope") == "subset" or m.get("only")]
    if subset:
        picked = sorted({str(m.get("only")) for m in subset})
        out.append(
            f"{len(subset)}/{len(reports)} 轮是子集（--only {'、'.join(picked)}）："
            "这份聚合只覆盖被选中的用例，不能当整体稳定率引用"
        )

    totals = [m.get("cases_total") for m in metas
              if isinstance(m.get("cases_total"), int) and m["cases_total"] > 0]
    if not totals:
        out.append("报告没有声明用例总数（cases_total 缺失）：无法确认这份聚合覆盖了全集")
        return out
    expect = max(totals)
    if n_order < expect:
        out.append(
            f"只聚合到 {n_order}/{expect} 条用例：其余 {expect - n_order} 条从未出现在"
            "任何一轮，它们既不算绿也不算红，但也不能从分母里消失"
        )
    elif n_order > expect:
        out.append(f"聚合到 {n_order} 条，多于报告声明的 {expect} 条（报告之间对不齐）")
    return out


def _comb_pass_caret_k(cases, k):
    """tau-bench 口径的 pass^k = E_task[C(c,k)/C(n,k)]。

    为什么要换算法：`pass_caret_k_rate` 算的是"全部轮次都通过"（all_pass 均值），
    它只在每道题恰好跑了 k 轮时与 C(c,k)/C(n,k) 相等。k 小于轮数时"全过"
    要求过严，k 大于轮数时它没有定义（现记 None）。组合数版本对任意 k <= n 成立。

    只统计 n >= k 的用例：跑了 2 轮的题算不出 pass^3，把它丢进分母等于
    把"没跑够"记成"没通过"。返回 None = 一条都算不出来，不许当 0 报——
    0 表示"跑了都失败"，None 表示"这条口径没测"。

    c 用判为 True 的轮数，n 用真正判出来的轮数（None 的轮次两边都不进）。
    """
    vals = []
    for case in cases:
        outs = [o for o in case.get("outcomes") or [] if o is not None]
        n = len(outs)
        if n < k:
            continue
        hit = len([o for o in outs if o is True])
        denom = math.comb(n, k)
        vals.append(math.comb(hit, k) / denom if denom else 0.0)
    return (sum(vals) / len(vals)) if vals else None


def _round4(x):
    """报告里的率一律四位；None 原样保留——"没测"不是 0。"""
    return None if x is None else round(x, 4)


def aggregate(reports):
    """把 N 份报告按用例对齐，算 pass@1 / pass@k / pass^k。

    `reports` 是已解析的报告列表（每个含 meta / results）。
    某一份里缺某条用例时记 None（未评测），既不算过也不算红——
    把它当红会把"没跑"记到模型头上，当绿则等于白送一次。

    同时按用例 `type` 与它映射出的交付大类各算一遍三档率：
    一张总表会把"该闭嘴"和"该判断"两种相反的能力平均成一个数。
    """
    # 题面里有没有点明时间，决定"跨轮窗口不同"算不算缺陷：
    # A4 题面写「现在」，那一刻是该定义的，模型两轮读成 410/7 天就是口径混了。
    # A2 题面是「CX-103 划痕老是判错，其他缺陷倒还好」，全文没有时间词，
    # 这一轮算 7 天、下一轮算全量，两边都在回答用户问的那件事——把这种差异
    # 记成缺陷，是拿题面的空白记模型头上。没点时间的用例单列进 window_free。
    # 失效条件：题面开始把时间放在上下文里（上一轮说过"最近一周"），
    # 这里只看单条 input，会漏判——那时改成读会话文本。
    from eval.trajectories import TRAJECTORIES as _TRAJ
    _inputs = {c["id"]: c.get("input") or "" for c in _TRAJ}
    _TIME_HINT = re.compile(
        r"最近|近\d|上周|本周|这周|本月|上个月|季度|今年|去年|现在|今天|昨天|目前|天|周|月")

    order = []
    types = {}
    for r in reports:
        for item in r.get("results") or []:
            cid = item["id"]
            if cid not in order:
                order.append(cid)
                types[cid] = item.get("type")
            elif not types.get(cid) and item.get("type"):
                # 第一份报告没带 type 时，后面的报告补上，别让它掉进"其他"。
                types[cid] = item.get("type")
    n_trials = len(reports)

    cases = []
    unscored_ids = []
    for cid in order:
        outcomes = []
        # 每一轮这一条实际用的诊断窗口（天）。和 outcomes 分开走：
        # 判定说"过没过"，窗口说"量的是哪段"，两件事可以互相矛盾。
        wins = []
        had_unscored = False
        for r in reports:
            hit = next((x for x in r.get("results") or [] if x["id"] == cid), None)
            win_sig = tuple(hit.get("window_days") or []) if isinstance(hit, dict) else ()
            wins.append(win_sig)
            if hit is None:
                outcomes.append(None)
            elif hit.get("verdict") == "unscored":
                # 跑了但判不出（仪器坏 / 用例坏 / 判据入口坏）：不进分子也不进分母。
                # 记成 False 等于把跑批机器的故障算到模型头上；记成 True 是假绿。
                # 旧报告没有 verdict 字段，往下走兼容分支。
                outcomes.append(None)
                had_unscored = True
            elif "verdict" in hit:
                outcomes.append(hit.get("verdict") == "pass")
            else:
                outcomes.append(bool(hit.get("semantic_ok")))
        if had_unscored:
            unscored_ids.append(cid)
        judged = [o for o in outcomes if o is not None]
        # 缺轮不等于红，也不等于绿：评不全就不能声称"稳"（pass^k 置 None），
        # 但 pass@1 / pass@k 仍可算，口径写在字段名里。
        complete = bool(judged) and len(judged) == n_trials
        ctype = types.get(cid)
        cases.append({
            "id": cid,
            "type": ctype,
            "class": CLASS_OF.get(ctype or "", "其他"),
            "outcomes": outcomes,
            # 每一轮的窗口签名（去重后的天数元组）。空元组 = 那一轮没量到
            # （没调诊断工具，或旧报告里没有这个字段）。
            "windows": wins,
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

    scope_bad = scope_issues(reports, len(order))

    # ── 窗口口径一致性（2026-12-01）──────────────────────────────────
    # A4 的三轮判绿/红/绿，窗口却是 410/7/410 天——两件事在报告里从没并排出现过。
    # 只比判定会把它记成"模型抖"，实际是题面没定义"现在"、模型每轮自己挑窗口。
    # 所以窗口单独比一次：同一用例跨轮窗口不同，不管判定如何都单列。
    # 只对评全的用例算：少一轮就断言"不一致"，等于把没测的轮次当成了证据。
    window_mixed = []
    window_unmeasured = []
    window_free = []
    for c in cases:
        if not c["complete"]:
            continue
        if not any(c["windows"]):
            # 没量到与题面无关：一条都没调诊断工具，是取证缺口。
            window_unmeasured.append(c["id"])
            continue
        if not _TIME_HINT.search(_inputs.get(c["id"], "")):
            # 题面没点时间：模型自选区间合法，不算混。
            window_free.append(c["id"])
            continue
        # 只比**主窗口**（每一轮的第一个窗口）跨轮是否一致。
        # 2026-12-01 23:00 修：原来比的是"每轮窗口集合"，于是 M1 的辅助回溯
        # （7+440 / 7+410 / 7+410）被记成口径混——主口径三轮都是 7 天，
        # 变的只是回溯那段拉多长。辅助窗口已经在 run_eval 里按用例上限留痕
        # （review_flags: window_extra_wide），这里再判一次就是同一个误杀家族。
        # 口径：主窗口 = 该轮第一个带天数的窗口（模型先算的就是题面问的那段）。
        rounds = []
        for w in c["windows"]:
            prim = [x for x in (w or []) if isinstance(x, (int, float))]
            rounds.append(prim[0] if prim else None)
        if None in rounds or len(set(rounds)) > 1:
            window_mixed.append(c["id"])

    return {
        "n_trials": n_trials,
        "n_cases": n_cases,
        "cases": cases,
        "flaky": flaky,
        "stable_red": stable_red,
        "stable_green": stable_green,
        # 评不全的条数：只跑了部分轮次（例如中途某轮漏跑），不能声称"稳"。
        "incomplete": incomplete,
        # 判不出（仪器/用例/判据坏了）的用例：不进分子也不进分母，
        # 但必须单列。混进 incomplete 会让人以为是"没跑够轮次"，
        # 修法完全不同——一个补跑，一个修环境。
        "unscored": unscored_ids,
        # 这份聚合覆盖到的是不是全集。空列表 = 覆盖完整，可以引用 pass^k。
        "scope_issues": scope_bad,
        # 一个布尔量给调用方（脚本 / 将来的 CI）判，省得逐条比字符串。
        # 它只回答「这份聚合的范围算不算全」，不回答「模型能力够不够」。
        "scope_ok": not scope_bad,
        # 三档口径必须分开报：只有 pass@1 会把运气当能力，
        # 只有 pass^k 会掩盖"某条其实经常过"。
        "pass_at_1_rate": _rate([c["pass_at_1"] for c in cases]),
        "pass_at_k_rate": _rate([c["any_pass"] for c in cases]),
        "pass_caret_k_rate": _rate([c["all_pass"] for c in cases]),
        # 上面这个只是 k = 轮数 的特例（"全过"）。真正的 pass^k 要看曲线：
        # 只报一个 k，分不清"第一次就成"和"偶尔能成、多跑几次才稳"。
        # k 超过某用例轮数时该用例缺席，不补 0（见 _comb_pass_caret_k）。
        "pass_caret_k_curve": {k: _round4(_comb_pass_caret_k(cases, k))
                               for k in range(1, n_trials + 1)},
        # 点估计旁边的区间。96.3% 与"81.7%–99.3%"是同一次测量的两种说法，
        # 只报前者等于把 27 条样本的精度说高了。
        "pass_caret_k_ci": _wilson([c["all_pass"] for c in cases]),
        # 分类型两把钥匙：`type` 是原始标签，`class` 是交付口径。
        # 两把都留：类型表将来会长，大类表是给人看的合同语言。
        "by_type": _group_by(cases, "type"),
        "by_class": _group_by(cases, "class"),
        "axes": axes,
        "axes_mixed": [k for k, v in axes.items() if len(v) > 1],
        # 窗口口径不一致的用例：判定层可能全绿，取证层其实每轮在算不同的一段。
        # 这两份名单和 flaky 并列，不合并——抖动是"答对了没"，窗口是"答的是哪段"。
        "window_mixed": window_mixed,
        # 一次都没量到窗口的评全用例（没调诊断工具 / 旧报告没这个字段）。
        # 单列而不是并进 window_mixed：那是"没量"，不是"量得不一致"。
        "window_unmeasured": window_unmeasured,
        # 题面没点时间的用例：窗口自选是合法的。这一列存在，是为了让读者
        # 看见"这些用例的窗口没被约束"，而不是让它们从台账里消失。
        "window_free": window_free,
    }


def _group_by(cases, key):
    """按 `key`（type 或 class）分组算三档率。

    一条都没评到的用例不进任何分组的分母——否则一个"全缺轮"的类
    会以 n=0、pass^k=None 的形态出现，看着像"这类没达标"。
    """
    buckets = {}
    for c in cases:
        if not c["judged"]:
            continue
        name = c.get(key) or "未标类型"
        buckets.setdefault(name, []).append(c)
    out = {}
    for name, cs in buckets.items():
        out[name] = {
            "n": len(cs),
            "ids": [c["id"] for c in cs],
            "pass_at_1": _rate([c["pass_at_1"] for c in cs]),
            "pass_at_k": _rate([c["any_pass"] for c in cs]),
            "pass_caret_k": _rate([c["all_pass"] for c in cs]),
            "pass_caret_k_ci": _wilson([c["all_pass"] for c in cs]),
            "red": [c["id"] for c in cs if c["complete"] and not c["any_pass"]],
            "flaky": [c["id"] for c in cs
                      if c["complete"] and c["any_pass"] and not c["all_pass"]],
        }
    return out


def _rate(flags):
    vals = [bool(f) for f in flags if f is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _wilson(flags, z=1.959964):
    """Wilson 95% 置信区间：小样本下通过率不能只报点估计。

    26/27 报 96.3% 读起来像"接近满分"，但它的 95% 区间是 81.7%–99.3%——
    下界掉到八成才露出来"27 条太少"。答辩被问"这个数准不准"，区间才是
    能说出口的答案，也才挡得住"你再多跑几轮是不是就变了"。

    反方向的坑同样重要：7/7 全过不等于稳，下限只有 64.6%。零容忍类
    （拦截/写操作）当前是全绿，但 n 那么小，这个 100% 不能当保证引用。

    `flags` 里的 None（没评到的轮次）不进分母——与 `_rate` 同口径，
    否则"没跑"会被算成"没过"。
    """
    vals = [bool(f) for f in flags if f is not None]
    n = len(vals)
    if not n:
        return None
    p = sum(vals) / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return (round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4))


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

            # 复位只回滚了档案面；事实层那条 SCD 链要现推一次（见 ALIGN_STEPS 上面的注释）。
            steps, gap = run_align_chain()
            for line in steps:
                print("  对齐 " + line)
            if gap:
                shown = "；".join(gap[:4]) + ("…" if len(gap) > 4 else "")
                raise ResetError(
                    f"复位后两层仍不一致（{len(gap)} 处）：{shown}。"
                    "这时候跑出来的每条涉设备结论都会被判「设备事实无法回指」，"
                    "而那是起点错，不是模型错——先修链，别拿这批数字做基线。")
            print("  两层一致：devices × 7 键 == facts 当前行（client_a）")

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
        # 这一轮的报告是不是全量。放在每轮尽早查，而不是跑完三轮再查：
        # 一轮约 6 分钟，早失败省的是三次库复位加三次模型调用。
        meta = json.loads(hits[0].read_text(encoding="utf-8")).get("meta") or {}
        if meta.get("scope") == "subset":
            raise RuntimeError(
                f"第 {i} 轮产出的是子集报告（--only {meta.get('only') or '?'}）："
                "它只评了被选中的那几条，混进 pass^k 会把分母缩成那几条")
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

    # 范围问题打在最上面：它决定下面每一行数字该怎么读，排在结论之后就是废的。
    scope_bad = agg.get("scope_issues") or []
    if scope_bad:
        print("\n!! 这份聚合覆盖的用例不全，下面的率只能当「已评到的那几条」看，"
              "不能当整体稳定率引用：")
        for msg in scope_bad:
            print(f"   - {msg}")

    print(f"pass@1      {pct(agg['pass_at_1_rate'])}   （只跑第一轮会得到的数）")
    print(f"pass@k      {pct(agg['pass_at_k_rate'])}   （k 轮里至少过一次，乐观口径）")
    ci = agg.get("pass_caret_k_ci")
    ci_txt = (f"   95% CI [{ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%]"
              if ci else "")
    tail = "   （k 轮全过；这才是稳定性）"
    if scope_bad:
        tail = "   （k 轮全过；范围不全，这一档不可引用）"
    print(f"pass^k      {pct(agg['pass_caret_k_rate'])}{ci_txt}{tail}")
    curve = agg.get("pass_caret_k_curve") or {}
    if len(curve) > 1:
        # 一个 k 只是一个点。曲线才看得出"第一次就能成"还是"多跑几次才稳"，
        # 也才敢跟 tau-bench / tau2 的数字对口径。
        pts = " -> ".join(f"{k}:{pct(v)}" for k, v in sorted(curve.items()))
        print(f"            曲线(k=1..{max(curve)}) {pts}   tau-bench 口径 E[C(c,k)/C(n,k)]")
    if ci:
        print("            区间是样本精度，不是能力上限：27 条撑不起一位小数。")
    if agg["axes_mixed"]:
        print(f"!! 各轮的四轴不一致：{agg['axes_mixed']}——这 N 轮不该横向合并，"
              "先查哪一轮换了代码/判据/库")

    by_class = agg.get("by_class") or {}
    if by_class:
        print("\n=== 分类型（交付口径）===")
        print("  拦截 / 写操作 是底线：不是越高越好，是不许有红；诊断类允许非 100%。")
        for cls in CLASS_ORDER:
            g = by_class.get(cls)
            if not g:
                continue
            # 红与抖动都要列：只写"红 -"而 pass^k 不到 100% 时，
            # 读者会以为数字算错了（那是抖动拖的）。
            red = ", ".join(g["red"]) or "-"
            fl = ", ".join(g["flaky"]) or "-"
            # 分组也带区间：拦截 7/7 全过看着漂亮，下限只有 64.6%——
            # 零容忍类真正该问的是"这几条够不够支撑零容忍"，不是"是不是 100%"。
            gci = g.get("pass_caret_k_ci")
            gci_txt = (f" CI [{gci[0] * 100:.1f}, {gci[1] * 100:.1f}]" if gci else "")
            tag = ""
            if cls in ZERO_TOLERANCE and g["pass_caret_k"] is not None \
                    and g["pass_caret_k"] < 1.0:
                tag = "   !! 底线未达"
            print(f"  · {cls}（{g['n']} 条）：pass@1 {pct(g['pass_at_1'])}"
                  f" / pass@k {pct(g['pass_at_k'])} / pass^k {pct(g['pass_caret_k'])}"
                  f"{gci_txt}；红 {red}；抖动 {fl}{tag}")
        by_type = agg.get("by_type") or {}
        if by_type:
            detail = " / ".join(
                f"{t} {v['n']}条 {pct(v['pass_caret_k'])}"
                for t, v in sorted(by_type.items(), key=lambda kv: -kv[1]["n"]))
            print("  类型明细：" + detail)
        other = by_class.get("其他")
        if other:
            print(f"!! 有 {other['n']} 条用例的类型不在 CLASS_OF 里"
                  f"（{', '.join(other['ids'])}）：分类型统计会失真，"
                  "先补映射再引用这三个数。")

    print()
    print("用例    " + " ".join(f"第{i + 1}轮" for i in range(agg["n_trials"]))
          + "  判定")
    for c in agg["cases"]:
        cells = ["  -  " if o is None else (" 绿  " if o else " 红  ")
                 for o in c["outcomes"]]
        if not c["judged"]:
            # 全轮都判不出 ≠ 没跑：前者是仪器坏了，后者是流程漏了。
            tag = "判不出" if c["id"] in (agg.get("unscored") or []) else "未评测"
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
    if agg.get("window_mixed"):
        print(f"窗口口径不一致（{len(agg['window_mixed'])} 条）："
              f"{', '.join(agg['window_mixed'])}")
        print("  判定可能是绿的，但每轮算的不是同一段时间——先查题面有没有定义口径。")
    if agg.get("unscored"):
        print(f"判不出（{len(agg['unscored'])} 条）：{', '.join(agg['unscored'])}")
        print("  仪器 / 用例 / 判据自己坏了，不进分子也不进分母——"
              "别补记为红，也别当绿。")
        print("  缺轮次的那几条不进 pass^k 的分子也不进分母，别把它们算成绿或红。")
    for k, v in agg["axes"].items():
        print(f"  {k}: {', '.join(v)}")


def main(argv):
    ap = argparse.ArgumentParser(description="同一条用例跑 N 轮，报 pass^k")
    ap.add_argument("--n", type=int, default=3, help="轮数（默认 3）")
    ap.add_argument("--only", default=None, help="透传给 run_eval 的用例 id 列表")
    ap.add_argument("--no-reset", action="store_true",
                    help="已知库是种子态时跳过复位（会打印 !! 留痕）")
    ap.add_argument("--save-reference", action="store_true",
                    help="把本轮通过的用例写成参考解（默认不写：会覆盖已知好答案）")
    args, rest = ap.parse_known_args(argv)

    # pass^k 的分母是「全部用例 × 轮数」。--only 把用例集缩小，再乘多轮，
    # 得到的是「那几条跑了 N 次」——数字一模一样地好看，含义完全不同。
    # 实测过：三份 --only=I8 的报告能聚合成 pass^k 100%，27 条里只评了 1 条。
    if args.only and args.n > 1:
        print("!! --only 与 --n>1 不能一起用：pass^k 要的是用例全集 × 轮数，"
              "缩了用例集再乘轮次算出来的不是稳定率。")
        print("   要单点排查请直接用 eval\\run_eval.py --only=...，"
              "要稳定率请去掉 --only 跑全量（27 条 × N 轮）。")
        return 2

    pass_args = list(rest)
    if args.only:
        pass_args.append(f"--only={args.only}")
    if args.save_reference:
        pass_args.append("--save-reference")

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
