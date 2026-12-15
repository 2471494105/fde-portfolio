"""给 `facts.device_fact` 的存量行补 `change_kind`（只动 client_a）。

为什么只敢动两种
----------------
`initial` 和 `correction` 是有证据的：

- **首现**（`supersedes IS NULL`）：这一行是某个键第一次被记录。它记的值对不对
  另说，但"这是第一次"是可以从链上直接读出来的事实。
- **前身是夹具/首导**（`prev.source IN ('fixture_seed', 'initial_load')`）：
  这 32 行的前身全是 `check_schema.py --seed-prod` 拿夹具 `BASE` 灌进去的值，
  和新值不是同一台设备（旧值 `In-Sight 2801`，新值 `Basler acA2440-75um`）。
  旧值从来没有在真实世界里成立过，所以这是**纠正**，不是"世界变了"。

其余一律不动，报出来让人看：`real` 与 `correction` 的区别是「旧值当时对不对」，
这件事脚本推不出来——推出来的就是编。宁可留空（判据会说它没表态），
也不给它一个看起来像成因的值。

用法
----
    python -X utf8 scripts/backfill_change_kind.py            # 只看会改什么
    python -X utf8 scripts/backfill_change_kind.py --apply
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

DSN = os.environ.get(
    "FDE_RAG_DSN", admin(db="fde_rag")
)
TENANT = os.environ.get("FDE_FACT_TENANT", "client_a")

# 这两种 source 的行是"从来没有对过"的：夹具造的、首导时的占位。
# 加新来源前先想清楚它当时的值是否为真——不是真的才放进来。
CORRECTION_PREV_SOURCES = ("fixture_seed", "initial_load")

SQL = """
SELECT f.id, f.entity_id, f.fact_key, f.supersedes,
       p.source AS prev_source, p.value AS prev_value, f.value
  FROM facts.device_fact f
  LEFT JOIN facts.device_fact p ON p.id = f.supersedes
 WHERE f.tenant = %s AND f.change_kind IS NULL
 ORDER BY f.entity_id, f.fact_key
"""


def classify(rows):
    initial, correction, review = [], [], []
    for r in rows:
        if r["supersedes"] is None:
            initial.append(r)
        elif r["prev_source"] in CORRECTION_PREV_SOURCES:
            correction.append(r)
        else:
            review.append(r)
    return initial, correction, review


def main():
    ap = argparse.ArgumentParser(description="存量 change_kind 回填（client_a）")
    ap.add_argument("--apply", action="store_true", help="真正写库；缺省只分类")
    args = ap.parse_args()

    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            rows = cur.execute(SQL, (TENANT,)).fetchall()
            initial, correction, review = classify(rows)

            print(f"租户 {TENANT} 待回填 {len(rows)} 行")
            print(f"  initial    : {len(initial)} 行（首现）")
            print(f"  correction : {len(correction)} 行（前身来自夹具/首导）")
            print(f"  待人工判断 : {len(review)} 行")
            for r in review[:20]:
                print(f"    ? {r['entity_id']}.{r['fact_key']} "
                      f"前身 source={r['prev_source']} 旧={r['prev_value']} 新={r['value']}")

            if review and args.apply:
                # 有说不清的就不写：写一半会留下「有的行有标签、有的没有」，
                # 那种状态下判据报红，但没人能说清红的是哪一半。
                print("\n[FAIL] 还有说不清的行，一行都不写。先把上面几行的成因查清。")
                return 1

            if not args.apply:
                print("\n[dry-run] 未写库。确认后加 --apply")
                return 0

            with conn.transaction():
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                    (f"facts:{TENANT}:change_kind",),
                )
                for r in initial:
                    cur.execute(
                        "UPDATE facts.device_fact SET change_kind = 'initial' "
                        "WHERE id = %s AND change_kind IS NULL", (r["id"],))
                for r in correction:
                    cur.execute(
                        "UPDATE facts.device_fact SET change_kind = 'correction' "
                        "WHERE id = %s AND change_kind IS NULL", (r["id"],))

            left = cur.execute(
                "SELECT count(*) AS n FROM facts.device_fact_current "
                "WHERE tenant = %s AND change_kind IS NULL", (TENANT,)).fetchone()["n"]
            total = cur.execute(
                "SELECT change_kind, count(*) AS n FROM facts.device_fact "
                "WHERE tenant = %s GROUP BY 1 ORDER BY 1", (TENANT,)).fetchall()
            print("\n[ok] 回填完成")
            print(f"  当前行仍无 change_kind：{left} 行")
            for r in total:
                print(f"  {r['change_kind'] or '(空)'}: {r['n']} 行")
            return 0 if left == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
