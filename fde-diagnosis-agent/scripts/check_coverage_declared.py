# -*- coding: utf-8 -*-
"""闸：每条判据都得有班次归属，「无班次」必须写清理由，且理由得是真的。

为什么要这道闸
-------------
`gov_check_run` 里每个 check_id 都来自一条判据，但「它该多久跑一次」这件事
以前没人登记。于是 `time_alignment` 这种「有判据、没有调度入口」的状态在系统里
是**隐形的**：静默检测拿不到参照，只能说一句「N 小时没复跑」——对一条永远不会
再跑的判据，这句话永远成立。`#15` 就这么挂了 171 小时，`seen_count` 每轮加一，
看起来像问题在恶化，其实是**这个问题本身不成立**。

一手对照：Prometheus 里「有规则但不属于任何 rule group」语法上不可表示——
`<rule>` 自己没有 interval 字段，只有 `<rule_group>` 有
（`default = global.evaluation_interval`），而「Rules within a group are run
sequentially at a regular interval」。
  https://prometheus.io/docs/prometheus/latest/configuration/recording_rules/
那个模型强迫你回答「它多久跑一次」。我这边允许不回答，就必须自己把这笔账记下来。

五条判据
--------
1. 四个集合两两不交——一个 id 同时出现在两个清单里，`_mode_of` 的先后顺序就成了
   唯一的真相，而那个顺序谁都没写下来。
2. 两张理由表各自与名单一一对应（`UNMANNED_CHECK_IDS == set(UNMANNED_REASONS)`，
   `EXTERNAL_SCHEDULED_CHECK_IDS == set(EXTERNAL_SCHEDULED_REASONS)`）——
   多出来的 id 没有理由，就等于「我不告诉你为什么」。
3. 每条理由去掉空白后 ≥ `MIN_REASON_CHARS` 个字。空理由等于没理由：
   「进这张表等于关掉一条监测」，关之前得说清是为什么。
4. 台账里出现过的每个 check_id 都要归到四个集合之一（默认连库时查）。
   这一条是给「新加了一条判据、忘了登记」准备的：那种漏登记在运行期会变成
   `coverage:unregistered` 事件，但事件只在下一轮扫描时才出，这里当场红。
5. **登记为「没有班次」的判据，台账里不许有能证明班次的历史**（默认连库时查）。
   理由的文字真假没法静态判，但「它没有任何调度入口」和「它连着几天按点跑过」
   不能同时成立。2026-12-11 逮到的那一处：`data_health` 的理由写「发布前的
   一次性检查……没有接进巡检」，而 Windows 计划任务 `fde_diagnosis_data_health`
   每天 11:12 在跑它（台账 22 行）。它其实有班次，只是班次不在本系统里——
   那是 `EXTERNAL_SCHEDULED` 该回答的问题，不是「没有班次」。归错档的代价是
   静默检测主动跳过它，**它停了没人知道**。

   **判「有班次」要的是历史，不是「最近一次」**（2026-12-12，D-88）。旧写法
   `max(ran_at)` 落在 48 小时内就红，于是**手工跑一次**和**真有班次**共用一个信号——
   这是「缺数据与好数据同值」的又一次复发：那一次 `time_alignment` 的手工跑
   （12-12 16:09，`status=fail`、507 红）就是被这么读成「有班次」的。
   现在：窗口内 ≥ `MIN_SCHEDULED_DAYS` 个不同日历日、日间隔稳、没有「一天连发」、
不同日历日落在同一时段，四条同时成立才算班次；缺一条就只算「跑过」；
   只跑过、没有班次迹象的，**不红，但必须逐条打 `[warn]` 出来**（含最近一次的
   status / 红黄），因为「闸绿了」不等于「那条红解决了」。

退出码
------
0 绿 / 1 红 / 3 跑不了（库不可达）。跑不了**不装绿**：静态三条过了也只是
「能静态查的都过了」，第 4、5 条没查就是没查。

    python scripts/check_coverage_declared.py            # 连库，五条全查
    python scripts/check_coverage_declared.py --no-db    # 只查静态三条（CI 用）
    python scripts/check_coverage_declared.py --fixture f.json  # 从文件读 check_id
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import runlog  # noqa: E402
from app.ds.coverage import (  # noqa: E402
    EXTERNAL_SCHEDULED_CHECK_IDS,
    EXTERNAL_SCHEDULED_REASONS,
    GATE_RUN_PREFIX,
    ON_DEMAND_CHECK_IDS,
    SCHEDULED_CHECK_IDS,
    UNMANNED_CHECK_IDS,
    UNMANNED_REASONS,
    is_gate_run,
)

DEFAULT_DSN = runlog.RO_DSN

# 理由的字符下限。20 是「一句话说清为什么」的下限：低于这个数的理由通常
# 只是把 id 换个说法（「不排班」「暂不接」），等于没写。
# 失效条件：如果将来理由改成结构化字段（`{"why": ..., "owner": ..., "due": ...}`），
# 这条长度检查就该退役，换成「三个键都不能空」。
MIN_REASON_CHARS = 20

# 「有班次」的证据门槛（第 5 条，2026-12-12 / D-88 改）。
#
# 依据：一条**调度**的定义不是「跑过」，而是「按时重复」。人工补跑与计划任务的
# 形状差别有三处，四条判据分别盯一处，全部成立才算班次：
#   ① 跨 ≥ MIN_SCHEDULED_DAYS 个日历日（< 3 天只是「跑过几次」）；
#   ② 日间隔稳（min ≥ 中位/2 且 max ≤ 中位 × GAP_TOLERANCE）；
#   ③ 没有「一天连发」的日子（每天次数 ≤ MAX_RUNS_PER_DAY）——人在调参时是一晚
#      几十次，计划任务一次班次一行；
#   ④ 每天跑在**同一时段**（时刻的圆标准差 ≤ HOUR_SD_MAX 小时）——cron / 计划任务
#      的特征就是「按点」，手工跑的时刻是散的。
# ④ 用圆统计而不是「小时差」是因为跨零点：20:00 与 00:30 实际只差 4.5 小时。
#
# 门槛来源与失效条件：
# - 3 天 = 「手工一次 + 手工再一次」的上限（两个手工点最多给出 2 个日历日）。
# - GAP_TOLERANCE = 2.0：2026-12-12 实测取 3.0 时，`time_alignment` 的
#   12-04（18 行）/ 12-05 / 12-12 三簇被判成「间隔中位 4 天且稳定」——7 天间隔
#   只有中位的 1.75 倍，3 倍放过了这种形状。2 倍仍然容得下「隔日班」与「周末跳一次」。
#   失效条件：真有一周跑一次的外部班次时 3 天门槛已经先挡住它（判成「跑过」，只 warn）。
# - MAX_RUNS_PER_DAY = 2：1 次班次 + 1 次补跑；3 行以上就是人工在连着调。
#   失效条件：真有「一天内多次」的班次（每 6 小时那种）会被判成「跑过」——
#   方向安全（不瞎认班次），且这类班次本来就该登记进 SCHEDULED 由巡检链记录。
# - HOUR_SD_MAX = 1.5 小时：同一台机器的计划任务抖动在分钟级；1.5 小时容得下
#   排队等待与缓慢启动。失效条件：若计划任务因负载漂移到 ±2 小时以上，
#   闸会退回「跑过」并打 warn——不红，但也不会再声称「有班次」。
MIN_SCHEDULED_DAYS = 3
SCHEDULE_LOOKBACK_DAYS = 14
SCHEDULE_GAP_TOLERANCE = 2.0
SCHEDULE_MAX_RUNS_PER_DAY = 2
SCHEDULE_HOUR_SD_MAX = 1.5


def _norm(s: str) -> str:
    return "".join(str(s or "").split())


def static_errors(
    sched=SCHEDULED_CHECK_IDS,
    demand=ON_DEMAND_CHECK_IDS,
    unman=UNMANNED_CHECK_IDS,
    reasons=UNMANNED_REASONS,
    ext=None,
    ext_reasons=None,
) -> list[str]:
    """不连库就能查的三条。参数是为了让单测能喂坏数据。"""
    ext = EXTERNAL_SCHEDULED_CHECK_IDS if ext is None else ext
    ext_reasons = EXTERNAL_SCHEDULED_REASONS if ext_reasons is None else ext_reasons
    errs: list[str] = []

    groups = [("SCHEDULED", set(sched)), ("EXTERNAL", set(ext)),
              ("ON_DEMAND", set(demand)), ("UNMANNED", set(unman))]
    for i in range(len(groups)):
        for j in range(i + 1, len(groups)):
            an, a = groups[i]
            bn, b = groups[j]
            both = sorted(a & b)
            if both:
                errs.append(f"{an} 与 {bn} 都登记了：{', '.join(both)}"
                            f"——`_mode_of` 的先后顺序会变成唯一的真相")

    for name, ids, rs in (("UNMANNED", set(unman), reasons),
                          ("EXTERNAL", set(ext), ext_reasons)):
        missing = sorted(ids - set(rs))
        if missing:
            errs.append(f"{name} 里有 id 没有理由：{', '.join(missing)}")
        extra = sorted(set(rs) - ids)
        if extra:
            errs.append(f"{name}_REASONS 里有 id 不在 {name} 里：{', '.join(extra)}")
        for cid, why in sorted(rs.items()):
            n = len(_norm(why))
            if n < MIN_REASON_CHARS:
                errs.append(f"{cid} 的理由只有 {n} 字（下限 {MIN_REASON_CHARS}）："
                            f"进这张表等于关掉一条监测，得说清为什么")
    return errs


def coverage_errors(seen: set[str], sched=SCHEDULED_CHECK_IDS,
                    demand=ON_DEMAND_CHECK_IDS, unman=UNMANNED_CHECK_IDS,
                    ext=None) -> list[str]:
    """台账里出现过的 id 必须都能归到四个集合之一（`gate_*` 按前缀认，见 coverage.py）。"""
    ext = EXTERNAL_SCHEDULED_CHECK_IDS if ext is None else ext
    known = set(sched) | set(demand) | set(unman) | set(ext)
    orphan = sorted(cid for cid in set(seen) - known if not is_gate_run(cid))
    if not orphan:
        return []
    return [f"台账里有 {len(orphan)} 个 check_id 谁都没登记：{', '.join(orphan)}"
            f"——补进 app/ds/coverage.py 的 SCHEDULED / EXTERNAL / ON_DEMAND / UNMANNED 之一"]


def _as_utc(dt: datetime) -> datetime:
    """库里是 timestamptz；naive 只可能来自夹具，按 UTC 读（与旧版同口径）。"""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _hour_sd(rows: list[tuple[datetime, str, int, int]]) -> float:
    """一天中时刻的**圆**标准差（小时）。跨零点不会算错，见常量的 ④。"""
    if not rows:
        return 0.0
    sx = sy = 0.0
    for r in rows:
        t = _as_utc(r[0])
        ang = 2.0 * math.pi * ((t.hour + t.minute / 60.0) / 24.0)
        sx += math.cos(ang)
        sy += math.sin(ang)
    # 全部落在同一时刻时 rbar 会因浮点误差略大于 1，log 变正、sqrt 报 domain error
    rbar = min(1.0, math.hypot(sx, sy) / len(rows))
    if rbar <= 1e-9:                     # 时刻均匀铺满 24 小时
        return 12.0
    return 24.0 / (2.0 * math.pi) * math.sqrt(-2.0 * math.log(rbar))


def schedule_seen(
    rows: list[tuple[datetime, str, int, int]],
    *,
    min_days: int = MIN_SCHEDULED_DAYS,
    tolerance: float = SCHEDULE_GAP_TOLERANCE,
    max_runs_per_day: int = SCHEDULE_MAX_RUNS_PER_DAY,
    hour_sd_max: float = SCHEDULE_HOUR_SD_MAX,
) -> tuple[bool, str]:
    """这组台账行能不能证明「有班次」。返回 (能不能, 一句话理由)。

    rows: [(ran_at, status, red_count, yellow_count)]，顺序不敏感。

    四条都是必要条件，缺一条就退回「跑过」（不红，进 warn）：
      ① 不同日历日 ≥ min_days；
      ② 日间隔稳（min ≥ 中位/2、max ≤ tolerance × 中位）；
      ③ 任何一天的次数 ≤ max_runs_per_day；
      ④ 时刻的圆标准差 ≤ hour_sd_max 小时。
    「跑过」与「有班次」的差别不在次数而在**形状**——后者必须能预测下一次。
    拿不准就返回 False：把手工跑误认成班次，等于替一条没人看的判据签字。
    """
    if not rows:
        return False, "台账里一次都没有"
    per_day: dict[date, int] = {}
    for r in rows:
        d = _as_utc(r[0]).date()
        per_day[d] = per_day.get(d, 0) + 1
    days = sorted(per_day)
    if len(days) < min_days:
        return False, f"只有 {len(days)} 个日历日（{min_days} 天起才算班次）"
    burst = max(per_day.values())
    if burst > max_runs_per_day:
        return False, (f"某一天跑了 {burst} 次（上限 {max_runs_per_day}）"
                       f"——那是人工连发，不是班次")
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    med = statistics.median(gaps)
    if med <= 0:                      # 同日多行在 days 去重后不会出现，兜底而已
        return False, "日历日去重后间隔为 0"
    if min(gaps) < med / 2 or max(gaps) > tolerance * med:
        return False, (f"间隔不稳：中位 {med:g} 天、最短 {min(gaps)} 天、"
                       f"最长 {max(gaps)} 天（允许 {med/2:g}–{tolerance*med:g} 天）")
    sd = _hour_sd(rows)
    if sd > hour_sd_max:
        return False, (f"每天跑的时刻不固定（圆标准差 {sd:.1f} 小时 > "
                       f"{hour_sd_max:g}）——按点跑才叫班次")
    return True, (f"{len(days)} 个日历日、间隔中位 {med:g} 天且稳定、"
                  f"每天集中在同一时段（圆标准差 {sd:.1f} 小时）")


def silent_claim_errors(
    history: dict[str, list[tuple[datetime, str, int, int]]],
    *,
    now: datetime | None = None,
    unman=UNMANNED_CHECK_IDS,
    lookback_days: int = SCHEDULE_LOOKBACK_DAYS,
) -> list[str]:
    """登记「没有班次」却**有班次证据**的判据（第 5 条的红）。

    这是「理由是不是真的」唯一可机器判的形式：理由的文字真假没法静态判，
    但「它没有任何调度入口」和「它连着几天按点跑过」不能同时成立。

    只有 `schedule_seen` 成立才红。跑过一两次（含手工调试、同日重跑）不红——
    那是 `silent_claim_notes` 的事：不判红，但必须看得见。
    """
    now = now or datetime.now(timezone.utc)
    errs: list[str] = []
    for cid in sorted(set(unman)):
        rows = _in_window(history.get(cid) or [], now, lookback_days)
        ok, why = schedule_seen(rows)
        if not ok:
            continue
        span = max(_as_utc(r[0]) for r in rows) - min(_as_utc(r[0]) for r in rows)
        errs.append(
            f"{cid} 登记为「没有班次」，但台账里有班次证据：{why}"
            f"（{len(rows)} 行，跨度 {span.days} 天）——它其实有调度，"
            f"只是不在本系统的巡检链里。登记成 EXTERNAL_SCHEDULED，"
            f"别留在 UNMANNED（留在那里等于关掉监测）")
    return errs


def silent_claim_notes(
    history: dict[str, list[tuple[datetime, str, int, int]]],
    *,
    now: datetime | None = None,
    unman=UNMANNED_CHECK_IDS,
    lookback_days: int = SCHEDULE_LOOKBACK_DAYS,
) -> list[str]:
    """「跑过、但没有班次迹象」的判据：不判红，逐条打出来。

    为什么要单列这一档：旧版把「最近跑过」直接当「有班次」，于是 D-88 那行
    `time_alignment`（手工跑、`status=fail`、507 红）把闸顶红的**同时**，
    真正的信号（一条判据红着、没人在看）被「你登记错了」这句话盖掉了。
    现在两边分开：班次归属照旧判红；跑过的痕迹照旧打出来，且带上最近一次的红黄数，
    因为**闸绿了不等于那条红解决了**。
    """
    now = now or datetime.now(timezone.utc)
    notes: list[str] = []
    for cid in sorted(set(unman)):
        rows = _in_window(history.get(cid) or [], now, lookback_days)
        if not rows:
            continue
        ok, why = schedule_seen(rows)
        if ok:
            continue                                   # 已在 silent_claim_errors 里红过
        ran_at, status, red, yellow = max(rows, key=lambda r: _as_utc(r[0]))
        hours = (now - _as_utc(ran_at)).total_seconds() / 3600.0
        tail = ""
        if status != "ok" or red or yellow:
            tail = (f"；最近一次是 {status}（红 {red} / 黄 {yellow}）——"
                    f"这条判据当前就是失败的，别把「闸绿」读成「它没事」")
        notes.append(
            f"{cid} 跑过 {len(rows)} 次，最近 {hours:.1f} 小时前，"
            f"但{why}——按「跑过」记，不按「有班次」记（闸不红）{tail}")
    return notes


def _in_window(rows, now: datetime, lookback_days: int):
    """只留窗口内的行。未来时间也留：那是时钟问题，静默检测有专门分支，这里不吞。"""
    lo = now - timedelta(days=lookback_days)
    return [r for r in rows if _as_utc(r[0]) >= lo]


def load_run_history(dsn: str, lookback_days: int = SCHEDULE_LOOKBACK_DAYS):
    """窗口内的台账行：{check_id: [(ran_at, status, red_count, yellow_count)]}。

    为什么不用 `max(ran_at)`：判「有没有班次」要的是**形状**（跨几天、间隔稳不稳），
    只留最后一行就把形状丢了——那是 D-88 的根因。
    """
    import psycopg

    lo = timedelta(days=lookback_days)
    out: dict[str, list[tuple[datetime, str, int, int]]] = {}
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("""SELECT check_id, ran_at, status, red_count, yellow_count
                         FROM gov_check_run
                        WHERE ran_at >= now() - %s
                        ORDER BY check_id, ran_at""", (lo,))
        for cid, ran_at, status, red, yellow in cur.fetchall():
            out.setdefault(cid, []).append((ran_at, status, int(red or 0), int(yellow or 0)))
    return out


def load_last_runs(dsn: str) -> dict[str, datetime]:
    import psycopg

    # 5 秒是「库挂了也当场退 3」的上限。不定它的话连一个黑洞地址会挂到 TCP 超时
    # （本机实测 127.0.0.1:1 会一直等），闸就变成「跑不完」而不是「跑不了」。
    # 失效条件：库不在本机、跨机房 RTT 变大时这个数要跟着放宽，否则会把「慢」判成「坏」。
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("""SELECT check_id, max(ran_at) FROM gov_check_run
                        GROUP BY check_id ORDER BY check_id""")
        return {r[0]: r[1] for r in cur.fetchall()}


def load_check_ids(dsn: str) -> list[str]:
    return sorted(load_last_runs(dsn))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    ap.add_argument("--no-db", action="store_true", help="只查静态三条")
    ap.add_argument("--fixture", default=None,
                    help="从 JSON 读 check_id（['a','b'] 或 [{'check_id': 'a'}]）")
    args = ap.parse_args(argv)

    errs = static_errors()
    for e in errs:
        print(f"[red] {e}")

    seen: set[str] | None = None
    last_runs: dict[str, datetime] | None = None
    history = None
    if args.fixture:
        raw = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        seen = {(r["check_id"] if isinstance(r, dict) else str(r)) for r in raw}
    elif not args.no_db:
        try:
            last_runs = load_last_runs(args.dsn)
            history = load_run_history(args.dsn)
            seen = set(last_runs)
        except Exception as exc:  # noqa: BLE001  连不上要显式报告，不能静默跳过第 4、5 条
            print(f"[skip] 第 4、5 条没查：连不上库（{type(exc).__name__}: {exc}）")
            return 1 if errs else 3

    if seen is not None:
        db_errs = coverage_errors(seen)
        for e in db_errs:
            print(f"[red] {e}")
        errs.extend(db_errs)
        gate_runs = sorted(cid for cid in seen if is_gate_run(cid))
        print(f"[ok] 台账 {len(seen)} 个 check_id 全部有归属"
              if not db_errs else "")
        if gate_runs:
            # 按前缀认的那一批要露一次头：认得多不等于认得对，但至少要让人看见
            # 「这些没逐条登记，是靠 gate_ 前缀进来的」。
            print(f"[ok] 其中 {len(gate_runs)} 个是跑闸台账（`{GATE_RUN_PREFIX}*`，按前缀认、"
                  f"归 ON_DEMAND）：{', '.join(gate_runs[:3])}{' …' if len(gate_runs) > 3 else ''}")
    elif args.no_db:
        print(f"[skip] 第 4、5 条没查（--no-db）：静态三条"
              f"{'有问题' if errs else '通过'}")

    if history is not None:
        claim_errs = silent_claim_errors(history)
        for e in claim_errs:
            print(f"[red] {e}")
        errs.extend(claim_errs)
        # 「跑过但没有班次」不判红，但必须看得见（D-88 的另一半）：
        # 那行 time_alignment 是 fail / 507 红，闸绿不能替它说话。
        claim_notes = silent_claim_notes(history)
        for n in claim_notes:
            print(f"[warn] {n}")
        if not claim_errs:
            print(f"[ok] 登记无班次的 {len(UNMANNED_CHECK_IDS)} 条都没有班次证据"
                  f"（跑过的 {len(claim_notes)} 条见上方 warn）")
    elif args.fixture:
        print("[skip] 第 5 条没查（--fixture 只有 id，没有运行时间）")

    if errs:
        print(f"[FAIL] {len(errs)} 条不合规")
        return 1
    print("[PASS] 班次归属齐全、无班次的都写了理由、且理由属实")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# 第 4 条（台账归属）要 gov_check_run，其余静态三条 --no-db 可跑（CI 就跑这个）。300 s 取 Bazel medium→moderate：它是 418 行的真闸，不是壳。
GATE = {
    "label": "判据班次归属",
    "judges": "criterion:shift_ownership",
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "data/mapping/",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_coverage_declared.Coverage.test_orphan_in_ledger_is_red",
}
