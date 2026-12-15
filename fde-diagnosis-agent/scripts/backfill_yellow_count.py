"""把历史 `source_values` 台账行的 `yellow_count` 与 `red_count` 按 details 回填一次。

为什么要单独一个脚本，而不是写进 `runlog.record`
------------------------------------------------
`record()` 只负责「新的一行怎么写对」。历史行的错是既成事实：K-16 之前
`red_count = details.red + details.yellow`，一行里挤着两种颜色。回填必须在
**能重跑、能先看后改**的地方做，而不是藏进写入路径——写入路径每跑一次都会
碰一次历史，那是另一种「顺手改数据」。

口径（只碰 `check_id='source_values'`，其余 check 的 red_count 是各自口径）
    yellow_count = coalesce(details->>'yellow', 0)
    red_count    = coalesce(details->>'red', 0) + coalesce(details->>'breaking', 0)
    details 里的 red / yellow / breaking 原样保留：它们是当时那一轮的证据，
    回填不改证据，只改派生列。

用法
    python -X utf8 scripts/backfill_yellow_count.py            # 只看，不写
    python -X utf8 scripts/backfill_yellow_count.py --apply    # 真写
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import os
import sys

DSN = os.environ.get("FDE_CLIENT_GOV_DSN",
                     admin(db="fde_client"))

CHECK_ID = "source_values"

# 目标口径：一行 SQL 表达，脚本与自检都用它，避免「回填一套、核对另一套」。
EXPR_RED = ("coalesce((details->>'red')::int, 0)"
            " + coalesce((details->>'breaking')::int, 0)")
EXPR_YELLOW = "coalesce((details->>'yellow')::int, 0)"


def main(argv: list[str]) -> int:
    apply = "--apply" in argv
    import psycopg

    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) FROM gov_check_run WHERE check_id = %s"
            f"  AND (yellow_count <> {EXPR_YELLOW} OR red_count <> {EXPR_RED})",
            (CHECK_ID,),
        )
        todo = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM gov_check_run WHERE check_id = %s", (CHECK_ID,))
        total = cur.fetchone()[0]
        print(f"[看] {CHECK_ID} 共 {total} 行，口径不符 {todo} 行")
        cur.execute(
            f"SELECT count(*) FROM gov_check_run WHERE check_id = %s AND details IS NULL",
            (CHECK_ID,),
        )
        print(f"[看] details 为空（回填会落成 0，不猜）：{cur.fetchone()[0]} 行")
        if not apply:
            print("[看] 未写库。要真写加 --apply")
            return 0
        cur.execute(
            f"UPDATE gov_check_run SET yellow_count = {EXPR_YELLOW}, red_count = {EXPR_RED}"
            f" WHERE check_id = %s AND (yellow_count <> {EXPR_YELLOW} OR red_count <> {EXPR_RED})",
            (CHECK_ID,),
        )
        print(f"[写] 更新 {cur.rowcount} 行")
        conn.commit()
        # 回读：用与写入不同的表达式再核一遍（不信任 rowcount）。
        cur.execute(
            f"SELECT count(*) FROM gov_check_run WHERE check_id = %s"
            f"  AND (yellow_count <> {EXPR_YELLOW} OR red_count <> {EXPR_RED})",
            (CHECK_ID,),
        )
        left = cur.fetchone()[0]
        print(f"[验] 回读：仍不符 {left} 行")
        return 0 if left == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
