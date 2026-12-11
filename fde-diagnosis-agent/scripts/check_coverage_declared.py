# -*- coding: utf-8 -*-
"""闸：每条判据都得有班次归属，且「无班次」必须写清理由。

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

四条判据
--------
1. 三集合两两不交——一个 id 同时出现在两个清单里，`_mode_of` 的先后顺序就成了
   唯一的真相，而那个顺序谁都没写下来。
2. `UNMANNED_CHECK_IDS == set(UNMANNED_REASONS)`——多出来的 id 没有理由，
   就等于「我不告诉你为什么它不用跑」。
3. 每条理由去掉空白后 ≥ `MIN_REASON_CHARS` 个字。空理由等于没理由：
   「进这张表等于关掉一条监测」，关之前得说清是为什么。
4. 台账里出现过的每个 check_id 都要归到三集合之一（默认连库时查）。
   这一条是给「新加了一条判据、忘了登记」准备的：那种漏登记在运行期会变成
   `coverage:unregistered` 事件，但事件只在下一轮扫描时才出，这里当场红。

退出码
------
0 绿 / 1 红 / 3 跑不了（库不可达）。跑不了**不装绿**：静态三条过了也只是
「能静态查的都过了」，第 4 条没查就是没查。

    python scripts/check_coverage_declared.py            # 连库，四条全查
    python scripts/check_coverage_declared.py --no-db    # 只查静态三条（CI 用）
    python scripts/check_coverage_declared.py --fixture f.json  # 从文件读 check_id
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds.coverage import (  # noqa: E402
    ON_DEMAND_CHECK_IDS,
    SCHEDULED_CHECK_IDS,
    UNMANNED_CHECK_IDS,
    UNMANNED_REASONS,
)

DEFAULT_DSN = "postgresql://ro_reader:roreader2026pw@localhost:5432/fde_client"

# 理由的字符下限。20 是「一句话说清为什么」的下限：低于这个数的理由通常
# 只是把 id 换个说法（「不排班」「暂不接」），等于没写。
# 失效条件：如果将来理由改成结构化字段（`{"why": ..., "owner": ..., "due": ...}`），
# 这条长度检查就该退役，换成「三个键都不能空」。
MIN_REASON_CHARS = 20


def _norm(s: str) -> str:
    return "".join(str(s or "").split())


def static_errors(
    sched=SCHEDULED_CHECK_IDS,
    demand=ON_DEMAND_CHECK_IDS,
    unman=UNMANNED_CHECK_IDS,
    reasons=UNMANNED_REASONS,
) -> list[str]:
    """不连库就能查的三条。参数是为了让单测能喂坏数据。"""
    errs: list[str] = []
    pairs = [
        ("SCHEDULED", set(sched), "ON_DEMAND", set(demand)),
        ("SCHEDULED", set(sched), "UNMANNED", set(unman)),
        ("ON_DEMAND", set(demand), "UNMANNED", set(unman)),
    ]
    for an, a, bn, b in pairs:
        both = sorted(a & b)
        if both:
            errs.append(f"{an} 与 {bn} 都登记了：{', '.join(both)}"
                        f"——`_mode_of` 的先后顺序会变成唯一的真相")

    missing = sorted(set(unman) - set(reasons))
    if missing:
        errs.append(f"UNMANNED 里有 id 没有理由：{', '.join(missing)}")
    extra = sorted(set(reasons) - set(unman))
    if extra:
        errs.append(f"UNMANNED_REASONS 里有 id 不在 UNMANNED 里：{', '.join(extra)}")

    for cid, why in sorted(reasons.items()):
        n = len(_norm(why))
        if n < MIN_REASON_CHARS:
            errs.append(f"{cid} 的理由只有 {n} 字（下限 {MIN_REASON_CHARS}）："
                        f"进这张表等于关掉一条监测，得说清为什么")
    return errs


def coverage_errors(seen: set[str], sched=SCHEDULED_CHECK_IDS,
                    demand=ON_DEMAND_CHECK_IDS, unman=UNMANNED_CHECK_IDS) -> list[str]:
    """台账里出现过的 id 必须都能归到三集合之一。"""
    known = set(sched) | set(demand) | set(unman)
    orphan = sorted(set(seen) - known)
    if not orphan:
        return []
    return [f"台账里有 {len(orphan)} 个 check_id 谁都没登记：{', '.join(orphan)}"
            f"——补进 app/ds/coverage.py 的 SCHEDULED / ON_DEMAND / UNMANNED 之一"]


def load_check_ids(dsn: str) -> list[str]:
    import psycopg

    # 5 秒是「库挂了也当场退 3」的上限。不定它的话连一个黑洞地址会挂到 TCP 超时
    # （本机实测 127.0.0.1:1 会一直等），闸就变成「跑不完」而不是「跑不了」。
    # 失效条件：库不在本机、跨机房 RTT 变大时这个数要跟着放宽，否则会把「慢」判成「坏」。
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT check_id FROM gov_check_run ORDER BY check_id")
        return [r[0] for r in cur.fetchall()]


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
    if args.fixture:
        raw = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        seen = {(r["check_id"] if isinstance(r, dict) else str(r)) for r in raw}
    elif not args.no_db:
        try:
            seen = set(load_check_ids(args.dsn))
        except Exception as exc:  # noqa: BLE001  连不上要显式报告，不能静默跳过第 4 条
            print(f"[skip] 第 4 条没查：连不上库（{type(exc).__name__}: {exc}）")
            return 1 if errs else 3

    if seen is not None:
        db_errs = coverage_errors(seen)
        for e in db_errs:
            print(f"[red] {e}")
        errs.extend(db_errs)
        print(f"[ok] 台账 {len(seen)} 个 check_id 全部有归属"
              if not db_errs else "")
    elif args.no_db:
        print(f"[skip] 第 4 条没查（--no-db）：静态三条"
              f"{'有问题' if errs else '通过'}")

    if errs:
        print(f"[FAIL] {len(errs)} 条不合规")
        return 1
    print("[PASS] 班次归属齐全、无班次的都写了理由")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
