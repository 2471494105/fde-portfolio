"""按 MES 台账对齐 fde_rag.devices —— 让"一个客户、两处数据"在数据层成立。

背景
----
`fde_client.md_device`（MES 台账）与 `fde_rag.devices`（QMS 侧）本该描述同一批
设备，实际两者的 CX-101..105 型号、安装日期、保养周期全不同——"同一台设备"
这个前提在数据层从未成立。脚本把 fde_rag 的 5 台按 MES 台账重写，使同一性
成立，同时刻意保留两处命名口径差异，让"跨系统叫法不同"成为可检测的冲突。

同一性以 MES 为准
----------------
设备台账的权威源在 MES（QMS 只记检测结果），所以 camera / lens / light /
install_date / cycle 五列一律取 MES 值。这五列同时充当"同一性锚点"：
型号 + 安装日期 + 保养周期三者同时相同，不可能是巧合。

刻意保留的冲突
--------------
line 与 station 不取 MES 值，改写成 QMS 口语写法：

    MES  `station_no`  = 产线A-01      （编码）
    字典 `station_name`= 产线A第1工位   （正式名）
    QMS  业务表写法    = 2号工位        （口语，见 client_mes.json 的 ignored 注释）

同一物理位置，三套叫法。这是"数据分散在多个系统"最典型的症状，保留它，
判据才有东西可查。

三个不动，各有理由
------------------
1. `light_usage.light_model` 不动：它存型号（CA-DC21E），而 `devices.light_model`
   存类型（环形白）。同名列不同义，强行统一会丢掉型号信息。
2. `defect_logs.station` 不动：每台设备的缺陷记录跨 2~3 个工位，与台账单一
   工位矛盾——这正是本次要保留的跨源冲突素材。
3. `device_manual_chunks` 不动：33 块手册里零型号名（已验：In-Sight / Cognex /
   Basler / Hikvision / Dalsa / CV-X 全部 0 命中），对齐型号不影响知识库。

用法
----
    python -X utf8 scripts/align_client_mes.py            # 只打印 diff（默认）
    python -X utf8 scripts/align_client_mes.py --apply    # 执行更新

回滚
----
    drop database fde_rag;
    create database fde_rag template fde_rag_bak_20261204;
备份库建于 2026-12-04，5 台设备 / 1000 条日志已逐表对账。
"""

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import os
import sys

import psycopg
from psycopg.rows import dict_row

TARGET_DSN = os.environ.get(
    "FDE_RAG_DSN", admin(db="fde_rag")
)
SOURCE_DSN = os.environ.get(
    "FDE_CLIENT_DSN", admin(db="fde_client")
)

# QMS 侧口语写法。依据：MES 里 CX-101/102/103 挂 产线A-01，CX-104/105 挂 产线A-02。
# 一旦 MES 侧的工位归属变了，这张表要跟着改——写死是为了让差异可见，不是为了省事。
QMS_LINE = "A线"
QMS_STATION = {
    "CX-101": "1号工位",
    "CX-102": "1号工位",
    "CX-103": "1号工位",
    "CX-104": "2号工位",
    "CX-105": "2号工位",
}

# (目标列, MES 源列, 中文名)
ANCHOR_COLUMNS = [
    ("camera_model", "cam_model", "相机型号"),
    ("lens_model", "lens_spec", "镜头"),
    ("light_model", "lamp_type", "光源类型"),
    ("install_date", "install_dt", "安装日期"),
    ("maintenance_cycle_days", "maint_cycle", "保养周期"),
]

WANTED = sorted(QMS_STATION)


def load(dsn, sql, args):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return {r["device_id"]: dict(r) for r in cur.fetchall()}


def source_rows():
    cols = ", ".join(src for _, src, _ in ANCHOR_COLUMNS)
    sql = f'select equip_no as device_id, prod_line, work_station, {cols} from md_device where equip_no = any(%s)'
    return load(SOURCE_DSN, sql, (WANTED,))


def target_rows():
    cols = ", ".join(dst for dst, _, _ in ANCHOR_COLUMNS)
    sql = f'select device_id, line, station, {cols} from devices where device_id = any(%s)'
    return load(TARGET_DSN, sql, (WANTED,))


def build_diff():
    src = source_rows()
    dst = target_rows()

    missing = [d for d in WANTED if d not in src or d not in dst]
    if missing:
        raise SystemExit(f"两侧缺设备，拒绝继续：{missing}")

    plan = []
    for did in WANTED:
        s, d = src[did], dst[did]
        want = {"line": QMS_LINE, "station": QMS_STATION[did]}
        for dst_col, src_col, _ in ANCHOR_COLUMNS:
            want[dst_col] = s[src_col]
        changes = [(k, d.get(k), v) for k, v in want.items() if str(d.get(k)) != str(v)]
        plan.append({"device_id": did, "want": want, "old": d, "changes": changes})
    return plan, src


def print_plan(plan):
    total = 0
    for item in plan:
        did = item["device_id"]
        if not item["changes"]:
            print(f"  {did}  已是目标状态，无需改动")
            continue
        print(f"  {did}")
        for col, old, new in item["changes"]:
            total += 1
            print(f"      {col:<24} {str(old):<26} -> {new}")
    print(f"\n  合计待改单元格：{total}")


def apply_plan(plan):
    touched = 0
    with psycopg.connect(TARGET_DSN) as conn:
        with conn.cursor() as cur:
            for item in plan:
                if not item["changes"]:
                    continue
                w = item["want"]
                cur.execute(
                    """
                    update devices
                       set line = %(line)s,
                           station = %(station)s,
                           camera_model = %(camera_model)s,
                           lens_model = %(lens_model)s,
                           light_model = %(light_model)s,
                           install_date = %(install_date)s,
                           maintenance_cycle_days = %(maintenance_cycle_days)s
                     where device_id = %(device_id)s
                    """,
                    {**w, "device_id": item["device_id"]},
                )
                if cur.rowcount != 1:
                    raise SystemExit(f"{item['device_id']} 更新了 {cur.rowcount} 行，应为 1，已回滚")
                touched += 1
        conn.commit()
    return touched


def verify():
    """回读断言：五列必须与 MES 全等，命名两列必须与 MES 不等（冲突仍在）。"""
    src, dst = source_rows(), target_rows()
    fails = []
    for did in WANTED:
        s, d = src[did], dst[did]
        for dst_col, src_col, cn in ANCHOR_COLUMNS:
            if str(d[dst_col]) != str(s[src_col]):
                fails.append(f"{did}.{dst_col}({cn}) 回读 {d[dst_col]!r} != MES {s[src_col]!r}")
        if d["line"] == s["prod_line"]:
            fails.append(f"{did}.line 与 MES 同名 {d['line']!r}，冲突没造出来")
        if d["station"] == s["work_station"]:
            fails.append(f"{did}.station 与 MES 同名 {d['station']!r}，冲突没造出来")
    return fails


def main():
    ap = argparse.ArgumentParser(description="按 MES 台账对齐 fde_rag.devices")
    ap.add_argument("--apply", action="store_true", help="真正写入；缺省只打印 diff")
    args = ap.parse_args()

    print(f"目标库 {TARGET_DSN.rsplit('/', 1)[-1]}   台账源 {SOURCE_DSN.rsplit('/', 1)[-1]}")
    plan, _ = build_diff()
    print_plan(plan)

    if not args.apply:
        print("\n[dry-run] 未写入。确认后加 --apply")
        return 0

    n = apply_plan(plan)
    print(f"\n已更新 {n} 台设备。")

    fails = verify()
    if fails:
        print("\n[FAIL] 回读断言未过：")
        for f in fails:
            print(f"  - {f}")
        return 1
    print("[ok] 回读断言：5 台 × 5 列与 MES 全等；line/station 与 MES 不同名，冲突保留。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
