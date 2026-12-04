"""把 devices 的当前值同步进事实层 client_a 租户 —— 台账重对齐的收尾一步。

为什么需要单独一步
------------------
事实层 `facts.device_fact` 是**历史层**：记录「某台设备的某个属性从什么时候
起是什么」，而不是业务表的一份实时副本。因此 `devices` 改了，事实层不会自动
跟——这是设计，不是漏。但正因为不自动跟，改完业务表就必须显式同步一次，
否则 L1 说「CX-101 在 3号线」、L2 说「CX-101 在 A线」，两处自己打架。

同步产生的是版本链（关旧值 + 开新值），不是覆盖。历史留痕，可回溯。

来源标记
--------
`source='align_client_mes'`：这批事实来自 2026-12-04 按 MES 台账的重对齐，
不是日常巡检同步。事后查「这个值为什么变了」时，靠它区分。

用法
----
    python -X utf8 scripts/sync_facts_from_devices.py            # 只打印 plan
    python -X utf8 scripts/sync_facts_from_devices.py --apply    # 写库
"""

import argparse
import json
import os
import sys

# 脚本按绝对路径调用时，sys.path[0] 是 scripts/ 而不是项目根，
# `import app` 会失败。先把自己上一级塞进去，再导入项目模块。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg
from psycopg.rows import dict_row

from app.ds.facts import plan_facts, plan_issues, rows_to_facts

DSN = os.environ.get(
    "FDE_RAG_DSN", "postgresql://postgres:postgres@localhost:5432/fde_rag"
)
TENANT = os.environ.get("FDE_FACT_TENANT", "client_a")
SOURCE = "align_client_mes"

COLUMNS = (
    "device_id, line, station, camera_model, lens_model, light_model, "
    "install_date, maintenance_cycle_days"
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


def verify(cur, rows):
    """回读断言：35 个键必须与 devices 逐值相等，且没有多余键。"""
    cur.execute(
        "select entity_id, fact_key, value from facts.device_fact_current where tenant = %s",
        (TENANT,),
    )
    got = {(r["entity_id"], r["fact_key"]): r["value"] for r in cur.fetchall()}
    want = rows_to_facts(rows)
    fails = []
    for (eid, key), val in sorted(want.items()):
        if got.get((eid, key)) != val:
            fails.append(f"{eid}.{key}: 事实={got.get((eid, key))!r} 应为 {val!r}")
    extra = set(got) - set(want)
    for eid, key in sorted(extra):
        fails.append(f"{eid}.{key}: 事实层多出这个键（{got[(eid, key)]!r}）")
    return fails, len(want)


def main():
    ap = argparse.ArgumentParser(description="devices → facts 同步（client_a 租户）")
    ap.add_argument("--apply", action="store_true", help="真正写库；缺省只打印 plan")
    args = ap.parse_args()

    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(f"select {COLUMNS} from devices order by device_id")
            rows = cur.fetchall()
            incoming = rows_to_facts(rows)
            current = read_current(cur)
            plan = plan_facts(current, incoming, tenant=TENANT, source=SOURCE)

            bad = plan_issues(plan)
            if bad:
                print("plan 自检未过，一行都不写：")
                for b in bad:
                    print("  -", b)
                return 1

            print(f"设备 {len(rows)} 台 / 事实键 {len(incoming)} 个 / 租户 {TENANT}")
            print(
                f"plan：关 {len(plan['closes'])} 开 {len(plan['opens'])} "
                f"退役 {len(plan['retire'])}"
            )
            for o in plan["opens"]:
                print(f"  + {o['entity_id']}.{o['fact_key']:<22} = {o['value']}")

            if not args.apply:
                print("\n[dry-run] 未写库。确认后加 --apply")
                return 0

            conn.commit()  # 结束读取事务，写入另起一个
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
                for f in fails:
                    print("  -", f)
                return 1
            print(f"\n[ok] 回读断言：{n} 个事实键与 devices 逐值相等，无多余键。")
            return 0


if __name__ == "__main__":
    sys.exit(main())
