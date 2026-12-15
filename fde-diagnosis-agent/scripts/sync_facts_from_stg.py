"""把中间层 `stg.devices` 的当前值同步进事实层 `client_a` 租户。

为什么来源是中间层而不是消费面
------------------------------
事实层是 SCD Type 2：记录「某台设备的某个属性从什么时候起是什么」。
它的上游必须是**源端口径的当前值**（`stg.devices`），不是消费面（`devices`）。
两层的区别不是审美：消费面已经套过一次口径投影（`产线A` → `A线`），
拿它当事实的上游，等于把「我们怎么称呼」这件事写进历史——
将来称呼变了，历史里就会多出一次不存在的产线变更。

第一版读的是 `devices`（2026-12-04 上一轮），链路是
`md_device →（手抄）→ devices → facts`，中间层完全没参与。
现在的链路是 `md_device → stg.devices →（投影）→ facts`，
`devices` 只是同一份投影的另一个出口，不再是事实的来源。

同步产生的是版本链（关旧值 + 开新值），不是覆盖。历史留痕，可回溯。

两条回读断言
------------
1. `facts` 的当前值必须与「中间层投影后」逐键逐值相等；
2. `devices`（消费面）也必须与「中间层投影后」逐键逐值相等。

第 2 条是这条链路的意义所在：如果 `devices` 是手抄的，它迟早会跟中间层漂移，
而漂移不会报错——只会让 Agent 读到一个事实层不承认的值。这条断言把
「消费面必须由中间层派生」变成一次可执行的检查。

用法
----
    python -X utf8 scripts/sync_facts_from_stg.py            # 只打印 plan
    python -X utf8 scripts/sync_facts_from_stg.py --apply    # 写库
"""

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg
from psycopg.rows import dict_row

from app.ds.display import DisplayProjection, DisplayProjectionError
from app.ds.facts import plan_facts, plan_issues, rows_to_facts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DSN = os.environ.get(
    "FDE_RAG_DSN", admin(db="fde_rag")
)
TENANT = os.environ.get("FDE_FACT_TENANT", "client_a")
SRC_TAG = "md_device"
SOURCE = "stg:md_device"

COLUMNS = (
    "device_id, line, station, camera_model, lens_model, light_model, "
    "install_date, maintenance_cycle_days"
)


def load_projection():
    return DisplayProjection.from_file(
        os.path.join(ROOT, "data", "mapping", "device_display.json")
    )


def read_current(cur):
    """只读本租户。跨租户读会把两家客户的同 ID 设备挤进同一个槽。"""
    cur.execute(
        "select id, entity_id, fact_key, value_hash from facts.device_fact_current "
        "where tenant = %s",
        (TENANT,),
    )
    return {
        (r["entity_id"], r["fact_key"]): {"id": r["id"], "value_hash": r["value_hash"]}
        for r in cur.fetchall()
    }


def read_managed(cur):
    """消费面在管的设备集合。**用哪几台是业务选择，属于下游**，所以在这里筛，
    不在 staging 里筛——staging 只负责如实落源端。"""
    cur.execute("select device_id from devices")
    return {r["device_id"] for r in cur.fetchall()}


def read_stg(cur, managed):
    cur.execute(f"select {COLUMNS} from stg.devices where _src = %s", (SRC_TAG,))
    return [r for r in cur.fetchall() if r["device_id"] in managed]


def diff_rows(got, want, label):
    fails = []
    if len(got) != len(want):
        fails.append(f"{label}: 行数不符 {len(got)} vs {len(want)}")
    for i, (g, w) in enumerate(zip(got, want), start=1):
        for col in COLUMNS.split(", "):
            if g.get(col) != w.get(col):
                fails.append(
                    f"{label} 第{i}行 {w.get('device_id')}.{col}: "
                    f"实际={g.get(col)!r} 应为={w.get(col)!r}"
                )
    return fails


def verify(cur, projected):
    """两条断言：事实层与消费面都必须等于「中间层投影后」。"""
    want = rows_to_facts(projected)
    cur.execute(
        "select entity_id, fact_key, value from facts.device_fact_current where tenant = %s",
        (TENANT,),
    )
    got = {(r["entity_id"], r["fact_key"]): r["value"] for r in cur.fetchall()}
    fails = []
    for (eid, key), val in sorted(want.items()):
        if got.get((eid, key)) != val:
            fails.append(f"facts {eid}.{key}: 实际={got.get((eid, key))!r} 应为 {val!r}")
    for eid, key in sorted(set(got) - set(want)):
        fails.append(f"facts {eid}.{key}: 事实层多出这个键（{got[(eid, key)]!r}）")

    cur.execute(f"select {COLUMNS} from devices order by device_id")
    fails += diff_rows(cur.fetchall(), sorted(projected, key=lambda r: r["device_id"]), "devices")
    return fails, len(want)


def main():
    ap = argparse.ArgumentParser(description="stg.devices → facts 同步（client_a 租户）")
    ap.add_argument("--apply", action="store_true", help="真正写库；缺省只打印 plan")
    args = ap.parse_args()

    proj = load_projection()
    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            managed = read_managed(cur)
            raw = read_stg(cur, managed)
            try:
                rows = proj.project(raw)
            except DisplayProjectionError as exc:
                print(f"[FAIL] 投影失败：{exc}")
                return 1

            incoming = rows_to_facts(rows)
            current = read_current(cur)
            plan = plan_facts(current, incoming, tenant=TENANT, source=SOURCE)

            bad = plan_issues(plan)
            if bad:
                print("plan 自检未过，一行都不写：")
                for b in bad:
                    print("  -", b)
                return 1

            print(f"中间层 {len(raw)} 台（在管） / 事实键 {len(incoming)} 个 / 租户 {TENANT}")
            print(
                f"plan：关 {len(plan['closes'])} 开 {len(plan['opens'])} "
                f"退役 {len(plan['retire'])} 覆盖缺口 {len(plan['uncovered'])}"
            )
            for o in plan["opens"]:
                print(f"  + {o['entity_id']}.{o['fact_key']:<22} = {o['value']}")

            if not args.apply:
                print("\n[dry-run] 未写库。确认后加 --apply")
                return 0

            conn.commit()
            with conn.transaction():
                cur.execute(
                    "select pg_advisory_xact_lock(hashtext(%s)::bigint)",
                    (f"facts:{TENANT}",),
                )
                for c in plan["closes"]:
                    cur.execute(
                        "update facts.device_fact set valid_to = now(), "
                        "close_reason = 'superseded' where id = %s and valid_to is null",
                        (c["id"],),
                    )
                for r in plan["retire"]:
                    cur.execute(
                        "update facts.device_fact set valid_to = "
                        "GREATEST(COALESCE(%s::timestamptz, now()), valid_from), "
                        "close_reason = %s where id = %s and valid_to is null",
                        (r["deleted_at"], f"deleted:{r['reason']}", r["id"]),
                    )
                for o in plan["opens"]:
                    cur.execute(
                        """insert into facts.device_fact
                           (tenant, entity_id, fact_key, value, value_hash, valid_from,
                            valid_from_basis, ingested_at, supersedes, source)
                           values (%s, %s, %s, %s::jsonb, %s, now(), %s, now(), %s, %s)""",
                        (
                            o["tenant"], o["entity_id"], o["fact_key"],
                            json.dumps(o["value"], ensure_ascii=False),
                            o["value_hash"], o["valid_from_basis"],
                            o["supersedes"], o["source"],
                        ),
                    )

            fails, n = verify(cur, rows)
            if fails:
                print(f"\n[FAIL] 回读断言 {len(fails)} 条未过：")
                for f in fails[:20]:
                    print("  -", f)
                return 1
            print(f"\n[ok] 回读断言：{n} 个事实键 = 中间层投影；消费面 devices 同值。")
            return 0


if __name__ == "__main__":
    sys.exit(main())
