# -*- coding: utf-8 -*-
"""拿真库对账判据里的字面量：种子对得上，库里是不是也对得上。

与 tests/test_criterion_bindings.py 的分工：

- 单测对账的是**种子源**（`data/seed_generate.py`），CI 没有数据库也能跑；
- 这个脚本对账的是**库里实际的行**。两者不一致只有一种可能：有人手改了库
  而没重放种子——这正好是"种子里有、库里没有"的那类假绿，单测看不见。

退出码（关键：连不上库不算通过）

    0  全部对得上
    2  有对不上的（判据字面量已失效）
    3  连不上库/查不出表——**未看守**，不等于通过

用法
    python -X utf8 scripts/check_criterion_bindings.py
    python -X utf8 scripts/check_criterion_bindings.py --json
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.seed_generate import BAD_BATCH, CX104_CALIBRATIONS, STATIONS  # noqa: E402
from eval.trajectories import CRITERION_LITERALS  # noqa: E402


def _fmt(v):
    return ("%g" % float(v)) if isinstance(v, float) else str(v)


def compare(seed_cal, db_map, has_batch, db_stations, registry):
    """纯比较：种子的标定历史 vs 库里的，外加登记册逐项对账。

    抽出来是为了能测——一个只会说"全部一致"的对账脚本，和没有是一样的。
    """
    problems = []

    # 1) CX-104 的标定历史：时点数、每个时点的漂移量
    if set(seed_cal) != set(db_map):
        problems.append(f"标定时点不一致：种子里 {sorted(seed_cal)}，库里 {sorted(db_map)}")
    for at, drift in seed_cal.items():
        if at in db_map and abs(float(db_map[at]) - float(drift)) > 1e-9:
            problems.append(f"{at} 漂移量：种子 {_fmt(drift)}，库里 {_fmt(db_map[at])}")

    # 2) 登记册里每个字面量，都要在库里找得到
    db_drifts = {_fmt(v) for v in db_map.values()}
    for value, spec in registry.items():
        where = spec.get("where") or ""
        if where.endswith("CX104_CALIBRATIONS"):
            ok = value in db_drifts
        elif where.endswith("BAD_BATCH"):
            ok = has_batch
        elif where.endswith("STATIONS"):
            ok = value in db_stations
        else:
            problems.append(f"登记 {value!r} 的来源 {where!r} 无从对账")
            continue
        if not ok:
            problems.append(
                f"登记 {value!r}（{where}）在库里不存在——"
                f"判据字面量已失效，或库没按种子重放")
    return problems


def main(argv):
    as_json = "--json" in argv
    try:
        from app.tools.db import connect
        with connect() as conn, conn.cursor() as cur:
            cur.execute("select ts, drift_mm from calibrations "
                        "where device_id = %s order by ts", ("CX-104",))
            rows = cur.fetchall()
            cur.execute("select distinct batch from defect_logs where batch = %s",
                        (BAD_BATCH,))
            has_batch = cur.fetchone() is not None
            cur.execute("select distinct station from defect_logs")
            db_stations = {r["station"] for r in cur.fetchall()}
    except Exception as e:  # 连不上就是未看守，不能报成功
        msg = f"未看守：连不上库（{type(e).__name__}: {e}）——这不等于通过"
        if as_json:
            print(json.dumps({"status": "unguarded", "detail": msg},
                             ensure_ascii=False, indent=2))
        else:
            print(f"!! {msg}")
        return 3

    seed_map = {ts.strftime("%Y-%m-%d %H:%M"): drift for ts, drift in CX104_CALIBRATIONS}
    db_map = {r["ts"].strftime("%Y-%m-%d %H:%M"): r["drift_mm"] for r in rows}
    problems = compare(seed_map, db_map, has_batch, db_stations, CRITERION_LITERALS)
    checked = 1 + len(CRITERION_LITERALS)

    status = "ok" if not problems else "fail"
    if as_json:
        print(json.dumps({"status": status, "checked": checked,
                          "problems": problems}, ensure_ascii=False, indent=2))
    else:
        print(f"对账 {checked} 项：{'全部一致' if not problems else f'{len(problems)} 项对不上'}")
        for p in problems:
            print(f"  !! {p}")
        if problems:
            print("\n判据字面量已与库脱节：改判据、或重放种子，二者必居其一。")
    return 0 if not problems else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
