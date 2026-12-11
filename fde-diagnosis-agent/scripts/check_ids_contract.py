"""契约闸：`gov_check_run.details` 里必须能定位到「哪一行」（K-9）。

为什么要这道闸
-------------
`no_device` 曾经是个黑盒：判据红了、台账也落了，但 join 不回设备，日志只写
「没有能 join 出设备号的样本」。查下去发现八条判据各写各的 `ids` 形状——
裸主键（`4`）、表名冒号（`alarm:3`）、标识井号（`defect_equip#9001`）、
压根不给 `table`——而读侧只认「两段式表名 + 裸主键」。**取不到与本来没有
长得一模一样**，于是缺陷被当成了能力边界。

契约（只写在这一个地方，读写两侧都引它）
------------------------------------
    details.locate = [{"table": "public.<表>", "pk": "<该表主键的裸文本>"}, ...]

- `table` 必须两段式（库里业务表都在 `public` 下，见 `sample._TABLE_RE` 的注释）；
- `pk` 不许带判据前缀——前缀是 `details.ids` 的事，它管「跨运行比集合」。
  一个键两种语义，就是这个缺陷的来源。

为什么不一刀切要求全部判据
------------------------
表级判据（`source_schema` / `data_contract` / `source_values` …）本来就不针对
单行，硬给 `locate` 只会造出一批假主键。所以用 `MUST_HAVE` 白名单**逐批迁移**：
进了名单就必须一直合规（红），没进名单的打印成黄（不阻断）。

退出码：0 绿（或只有黄）/ 1 红。

两条取数路径
------------
默认连库（`--dsn`，读真台账）。另有一条 `--fixture`：从 JSON 读同样形状的行，
不连库。加它不是因为库不好用，是因为 **CI 机器的 `fde_client` 里没有
`gov_check_run`**（那张表只在本地建过），变异表在 CI 上跑只能红成「控制组
就红了」——那不是闸坏，是副本没有这个前提。走 fixture 之后，变异表证明的是
「闸看见不合契约的行会红」，与它有没有库无关。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.autodiag import sample  # noqa: E402
from app.ds import runlog  # noqa: E402

# 已经声明了行级定位、并且据此真的落到了设备的两条（2026-12-11 实测：
# defect_fields → CX-103、alarm_ack → CX-106）；
# 2026-12-11 第二批加了 ref_integrity 与 station_contract——它们的 `ids` 形如
# `defect_equip#9001`、`wo_station_identity#WO-2026-0002`，前缀是判据/契约名而不是
# 表名，读侧剥前缀就是在猜表，所以必须由写侧给出 `locate`。
# 往这个名单里加判据 = 承认「它必须能落到行」，加之前先确认它能给出裸主键
# （已用 information_schema 核过 rec_id / ro_no / wo_no 都是 PK），否则闸会立刻红。
MUST_HAVE = ("defect_fields", "alarm_ack", "ref_integrity", "station_contract")

# 每次只看最近 50 条：契约要管的是「现在还在写的东西」。依据是巡检一轮 8 道
# 判据 + 扫描 1 条，50 条约等于最近五六轮，足以覆盖全部在跑的 check_id。
# 失效条件：判据数量增长到 50 条以上时，要改成「每个 check_id 各取最近 1 条」。
DEFAULT_LIMIT = 50


def audit(rows: list[dict], must_have: tuple[str, ...] = MUST_HAVE,
          strict: bool = False) -> tuple[list[str], list[str]]:
    """纯函数：只吃台账行，不连库。返回 (红, 黄)。

    **每道判据只看最近一条**。契约管的是「现在还在写的东西」——历史台账写在
    契约之前（比如 `alarm_ack` 4817 那次，`table` 还是 `biz_alarm`），拿它判红
    等于要求回填 4700 多行，而回填本身会改写历史。所以窗口只决定「能覆盖到多少
    道判据」，不决定「判哪几条」。
    """
    red: list[str] = []
    yellow: list[str] = []
    seen: set[str] = set()
    for r in rows:
        cid = str(r.get("check_id") or "")
        if cid in seen:  # rows 按 run_id 倒序进来，第一次见到就是最新一条
            continue
        seen.add(cid)
        details = r.get("details") or {}
        cands, undeclared, broken = sample.locate_candidates(details)
        if broken:
            red.append(f"{cid}(run {r.get('run_id')}): {broken}")
            continue
        if cands:
            continue
        if strict or cid in must_have:
            red.append(f"{cid}(run {r.get('run_id')}): 该有 locate 却没有（{undeclared or '无定位信息'}）")
        else:
            yellow.append(cid)
    return red, sorted(yellow)


def fetch(dsn: str, limit: int) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, check_id, details FROM gov_check_run ORDER BY run_id DESC LIMIT %s",
            (int(limit),),
        )
        return [dict(r) for r in cur.fetchall()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="台账 details 的行级定位契约（K-9）")
    ap.add_argument("--dsn", default=runlog.CLIENT_DSN, help="读哪份台账（默认 fde_client）")
    ap.add_argument("--fixture", default="",
                    help="从 JSON 读台账行，不连库（变异表与 CI 走这条路径）")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"看最近几条（默认 {DEFAULT_LIMIT}）")
    ap.add_argument("--strict", action="store_true",
                    help="未声明也判红——等全部判据迁完之后再开，现在开会一直红")
    args = ap.parse_args(argv)

    if args.fixture:
        try:
            rows = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        except Exception as exc:  # fixture 坏了也是没测成，不是绿
            print(f"[!] 读不到 fixture {args.fixture}：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
    else:
        try:
            rows = fetch(args.dsn, args.limit)
        except Exception as exc:  # 连不上就是没测成，不是绿
            print(f"[!] 读不到台账：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 2

    red, yellow = audit(rows, strict=args.strict)
    head = f"fixture {args.fixture}（{len(rows)} 行）" if args.fixture else f"台账最近 {len(rows)} 条"
    print(f"{head}，必须声明 locate 的：{', '.join(MUST_HAVE)}")
    if yellow:
        print(f"[黄] 未声明 locate（表级判据或还没迁移）：{', '.join(yellow)}")
    # 第三类：不靠 `locate` 但**已经能落到设备**的。`data_contract` 的 `ids` 是
    # `assert:X` / `quarantine:Y`（断言名与原因名，一个原因可能 N 行），永远给不出
    # 单行主键；它走 `details.quarantine_samples`——由写侧 `check_schema --json`
    # 把隔离行搬过来（隔离区在另一个库、主键还是复合的，读侧回查不通）。
    # 所以它留在黄名单里是对的（确实没有 locate），但**不是欠账**，别去"修"它。
    by_sample = sorted({str(r.get("check_id") or "") for r in rows
                        if (r.get("details") or {}).get("quarantine_samples")})
    if by_sample:
        print(f"[i] 另走隔离行样本定位（不期待 locate，不算欠账）：{', '.join(by_sample)}")
    for msg in red:
        print(f"[fail] {msg}")
    if red:
        print(f"\n红 {len(red)} 条：行级定位不合契约。读写两侧都按这一条来，"
              f"写侧见 `docs/20261204_26_缺陷盘点` 第九节。")
        return 1
    print("一致。进了名单的判据都声明了合规的 locate。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
