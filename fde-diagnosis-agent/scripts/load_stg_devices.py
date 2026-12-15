"""把客户 MES 的设备台账装进中间层 `fde_rag.stg.devices`。

为什么要有这一层
----------------
数据层的设计是三层：**源库（客户管）→ 中间层（我们落）→ 消费面**。
`fde_client.public.md_device` 是第一层的源，`fde_rag.devices` 是第三层的消费面，
中间那一层（`stg`）一直是空的——所以此前「换源」只做在判据侧，取数侧从源到
消费面只有一条手抄的路（`INSERT INTO devices` 只出现在造靶脚本里）。

补上这一层之后，链路才是：`md_device` → `stg.devices` → `devices`，
每一跳都有脚本、都可重跑、都可回读断言。

职责边界（照 dbt 对 staging 的定义）
-----------------------------------
只做三件事：改列名、转类型、原样落地。**不 join、不聚合、不改值、不筛业务行**。
源端给 48 台就落 48 台，哪怕消费面只用其中 5 台——「用哪几台」是业务选择，
属于下游，不属于 staging。在 staging 里筛掉，等于让「源端有几台」这件事
在下游彻底看不见。

刻意不加任何约束（与 `data/sandbox/staging.sql` 同口径）：客户那边没有 PK/FK/CHECK，
在这里加了约束，脏数据会在装载时被库挡掉，判据就永远看不到它们。

`lens_spec → lens_model`：`client_mes.json` 2026-12-04 把这一列从 `ignored` 移进
`fields`。原理由（选型归工艺）与事实不成立——`FACT_KEYS` 有 `lens_model`、
`devices` 一直在记、事实层一直在版本化它。声明与实现必须落到同一边。

用法
----
    python -X utf8 scripts/load_stg_devices.py            # 只打印将要装载的行
    python -X utf8 scripts/load_stg_devices.py --apply    # 写真库
"""

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg
from psycopg.rows import dict_row

from app.ds.mapping import Mapping

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET_DSN = os.environ.get(
    "FDE_RAG_DSN", admin(db="fde_rag")
)
SOURCE_DSN = os.environ.get(
    "FDE_CLIENT_DSN", admin(db="fde_client")
)

TABLE = "md_device"
SRC_TAG = "md_device"

COLUMNS = (
    "device_id, line, station, camera_model, lens_model, light_model, "
    "install_date, maintenance_cycle_days"
)

DDL = [
    "create schema if not exists stg",
    f"""create table if not exists stg.devices (
        device_id              text,
        line                   text,
        station                text,
        camera_model           text,
        lens_model             text,
        light_model            text,
        install_date           date,
        maintenance_cycle_days int,
        _src                   text not null,
        _loaded_at             timestamptz not null default now()
    )""",
]


def load_mapping():
    return Mapping.from_file(os.path.join(ROOT, "data", "mapping", "client_mes.json"))


def read_source():
    """源端全量。不在这里筛「在管设备」——那是下游的事。"""
    with psycopg.connect(SOURCE_DSN, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(f"select * from public.{TABLE} order by equip_no")
            return cur.fetchall()


def verify(cur, expected):
    """回读断言：中间层与源端逐行逐列相等。"""
    cur.execute(
        f"select {COLUMNS} from stg.devices where _src = %s order by device_id",
        (SRC_TAG,),
    )
    got = cur.fetchall()
    fails = []
    if len(got) != len(expected):
        fails.append(f"行数不符：中间层 {len(got)} 行，源端 {len(expected)} 行")
    for i, (g, w) in enumerate(zip(got, expected), start=1):
        for col in COLUMNS.split(", "):
            if g.get(col) != w.get(col):
                fails.append(f"第{i}行 {w.get('device_id')}.{col}: 中间层={g.get(col)!r} 源端={w.get(col)!r}")
    return fails, len(got)


def main():
    ap = argparse.ArgumentParser(description="fde_client.md_device → fde_rag.stg.devices")
    ap.add_argument("--apply", action="store_true", help="真正写库；缺省只打印")
    args = ap.parse_args()

    mapping = load_mapping()
    raw = read_source()
    rows = mapping.apply(TABLE, raw)
    print(f"源端 {TABLE}：{len(raw)} 行 → 映射后 {len(rows)} 行 × {len(COLUMNS.split(', '))} 列")
    for r in rows[:3]:
        print("  ", {k: r.get(k) for k in COLUMNS.split(", ")})
    if len(rows) > 3:
        print(f"   ……（共 {len(rows)} 行）")

    if not args.apply:
        print("\n[dry-run] 未写库。确认后加 --apply")
        return 0

    with psycopg.connect(TARGET_DSN, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            for stmt in DDL:
                cur.execute(stmt)
            cur.execute("delete from stg.devices where _src = %s", (SRC_TAG,))
            removed = cur.rowcount
            cur.executemany(
                f"insert into stg.devices ({COLUMNS}, _src) values "
                "(%(device_id)s, %(line)s, %(station)s, %(camera_model)s, %(lens_model)s, "
                "%(light_model)s, %(install_date)s, %(maintenance_cycle_days)s, %(src)s)",
                [{**{k: r.get(k) for k in COLUMNS.split(", ")}, "src": SRC_TAG} for r in rows],
            )
            conn.commit()
            print(f"\n装载完成：删旧 {removed} 行，插入 {len(rows)} 行（_src={SRC_TAG}）")

            fails, n = verify(cur, rows)
            if fails:
                print(f"\n[FAIL] 回读断言 {len(fails)} 条未过：")
                for f in fails[:20]:
                    print("  -", f)
                return 1
            print(f"[ok] 回读断言：{n} 行 × {len(COLUMNS.split(', '))} 列，与源端逐值相等")
            return 0


if __name__ == "__main__":
    sys.exit(main())
