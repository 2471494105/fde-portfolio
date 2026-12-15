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

黄名单**必须带理由**，理由登记在 `NOT_APPLICABLE`。早先这里只说一句
「表级判据或还没迁移」，把六种不同理由压成一种，会让下一个读的人照着
「没迁移」去补 `locate`——而那五条补了就是造假。理由码只用于分组打印，
逐条解释在登记表里；没登记的名字打 `[?]` 组，仍算黄（不判红），
免得把「闸还没给理由」伪装成「判据违约」。

语料身份（K-13，2026-12-12 加）
------------------------------
同一个 `check_id` 只许挂一份 `dataset`。判据身份是**两列**：`check_id`（判什么）
与 `dataset`（判的是哪份语料）。读侧（`app/ds/alerts.py`、`app/ds/issues.py`）
只按 `check_id` 取最近一行，于是「两份语料共用一个 id」的真实后果是：
页面上的红数在两次运行之间交替，而两边说的都不是「现在」。

一手对照：OpenLineage《Naming Conventions》——dataset 身份 = `namespace` + `name`，
Job 的 `name` 只在自己 namespace 内唯一。把两种语料挂在同一个名字下，等于把两个
对象合成一个身份。

这条**不解决**「客户库到底有没有越界值」（那是判据要不要跑第二条语料的事，
2026-12-12 决定暂不接，理由见 `docs/20261212_162`）。它只保证：真要接的那天，
读侧必须先改成 `(check_id, dataset)`，否则这道闸先红。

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

# 不进 MUST_HAVE 的判据：名字 → (理由码, 逐条理由)。
#
# 为什么要这张表，不继续用一句「表级判据或还没迁移」
# ----------------------------------------------------
# 那句话把六种**完全不同**的理由压成一种。下一个读的人看到「还没迁移」，
# 会以为工作只是没排期，于是去补 `locate`——而这里每一条补了都是造假主键：
# `source_schema` 漂的是列、`freshness` 判的是表级阈值、`status_policy` 判的是
# 配置里的字面量、`alert_sweep` 判的是事件流自身。**闸说的理由不对，
# 比闸不说话更坏**：它会给一个错误的行动方向。
#
# 理由码只用来分组打印，真正的解释在每条的第二元组里——分类是给人扫的，
# 逐条理由才是给人判的。
NOT_APPLICABLE = {
    "source_schema": ("column_level", "ids 是 `{判据}#{client}/{table}`，漂的是列不是行"),
    "source_values": ("column_level", "判的是列的值域（量纲 / 枚举 / 日期格式），一列没有单行身份"),
    "freshness": ("table_level", "判的是表级新鲜度阈值，红的时候整张表都不新鲜"),
    "status_policy": ("config_literal", "判的是配置里的状态词字面量，配置没有行"),
    "alert_sweep": ("self_audit", "判的是事件流自身（推送 / 去重），不是业务行"),
    "autodiag": ("self_audit", "判的是诊断这件事自身，没有可指的业务行"),
    "autodiag_patrol": ("self_audit", "判的是定期回归自身，没有可指的业务行"),
    "data_contract": ("sample_path", "ids 是 `assert:` / `quarantine:`；后者走隔离行样本，前者结构上不可能行级"),
}

# 理由码 → 打印用的一行说明。改理由码必须同时改这里，单测钉着。
REASON_LABEL = {
    "column_level": "列级判据（判的是一列，不是一行）",
    "table_level": "表级判据（判的是整张表）",
    "config_literal": "配置字面量（没有行）",
    "self_audit": "判事件流 / 自检自身（不是业务行）",
    "sample_path": "另走隔离行样本定位（assert 侧结构上不可能行级）",
}


def group_yellow(names: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """把黄名单按理由码分组，返回 (分组, 未登记)。

    未登记的名字**仍算黄、不判红**——判红会把「闸还没给理由」这件事
    伪装成「判据违约」，而这两件事的处置完全不同（一个改文档、一个改判据）。
    它单独打一组 `[?]`，让缺口自己露出来，而不是拿一句旧话盖住。
    """
    groups: dict[str, list[str]] = {}
    unknown: list[str] = []
    for name in names:
        hit = NOT_APPLICABLE.get(name)
        if hit is None:
            unknown.append(name)
            continue
        groups.setdefault(hit[0], []).append(name)
    return groups, unknown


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


# 「现在还在写」的窗口（语料身份那一条）。依据与本闸的行级定位同一条原则：
# 契约管的是**现在还在写的东西**，不是历史。巡检一轮 30 分钟，24 小时 ≈ 48 轮，
# 足够覆盖任何真实调度；窗口内出现第二种语料 = 它正在被交替写入，页面会来回跳。
# 失效条件：判据改成按天粒度跑（`EXTERNAL_SCHEDULED` 那一类）时，窗口要跟着放大，
# 否则一条日跑的判据换了语料要等一天才报——那时该改的是这个常量，不是删这条判据。
CORPUS_WINDOW_HOURS = 24


def corpus_conflicts(rows: list[dict], *, now=None,
                     window_hours: int = CORPUS_WINDOW_HOURS) -> tuple[list[str], list[str]]:
    """同一个 `check_id` 挂了两份 `dataset`：窗口内 → 红；仅历史 → 黄（K-13）。

    为什么分两档：红是「读侧现在就会被覆盖」（`alerts`/`issues` 只按 `check_id`
    取最近一行），黄是「历史上被别的语料写过一笔」——后者多半是一次探针/演示跑
    写进了正式台账（2026-12-03 那行 `client_probe` 就是这么来的），要人看一眼，
    但眼下的判据结论没被换掉。

    只看非空 `dataset`：`alert_sweep` / `autodiag` 这类自审判据本来不写语料，
    空值不是「第二份语料」。
    """
    from datetime import datetime, timedelta, timezone

    now = now or datetime.now(timezone.utc)
    cut = now - timedelta(hours=window_hours)
    per: dict[str, dict[str, list]] = {}
    for r in rows:
        cid = str(r.get("check_id") or "")
        ds = str(r.get("dataset") or "").strip()
        if not cid or not ds:
            continue
        per.setdefault(cid, {}).setdefault(ds, []).append(r.get("ran_at"))

    red: list[str] = []
    yellow: list[str] = []
    for cid, by_ds in sorted(per.items()):
        if len(by_ds) < 2:
            continue
        recent = []
        for ds, stamps in by_ds.items():
            fresh = [t for t in stamps if _recent(t, cut, now)]
            if fresh:
                recent.append(ds)
        msg = (f"{cid} 挂了 {len(by_ds)} 份语料：{sorted(by_ds)}"
               f"——读侧只按 check_id 取最近一行，两份会互相覆盖；"
               f"要么统一 dataset，要么先把读侧改成 (check_id, dataset)")
        if len(recent) > 1:
            red.append(f"[{window_hours}h 内] {msg}")
        else:
            yellow.append(f"{cid}（历史：{sorted(set(by_ds) - set(recent)) or '无'}"
                          f"，现在：{recent[0] if recent else '都没在跑'}）")
    return red, yellow


def _recent(stamp, cut, now) -> bool:
    """`ran_at` 可能是 datetime、ISO 串或 None。判不出来就按「不新鲜」处理：
    宁可把「说不清」当成历史（黄），也不许把没有时间的行当成「正在写」（红）。"""
    from datetime import datetime, timezone

    if stamp is None:
        return False
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(stamp, datetime):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return cut <= stamp <= now + (now - cut)


def fetch_corpora(dsn: str) -> list[dict]:
    """全表取 (check_id, dataset, ran_at)。

    为什么不复用 `fetch(limit=50)`：那张只看最近 50 条，**历史语料正好看不见**——
    这条判据要回答的两个问题（「现在是不是两路在写」「历史上有没有被别的语料
    写过一笔」）都需要全表。
    """
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT check_id, dataset, ran_at FROM gov_check_run"
            " WHERE dataset IS NOT NULL AND dataset <> ''"
        )
        return [dict(r) for r in cur.fetchall()]


def fetch(dsn: str, limit: int) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, check_id, dataset, details FROM gov_check_run"
            " ORDER BY run_id DESC LIMIT %s",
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
    # 语料身份（K-13）：全表看，不看这 50 条——第二种语料往往躺在历史里。
    if args.fixture:
        corpus_rows = rows
    else:
        try:
            corpus_rows = fetch_corpora(args.dsn)
        except Exception as exc:  # 查不到就是没测成，不许静默当绿
            print(f"[!] 查不到语料身份：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
    corpus_red, corpus_yellow = corpus_conflicts(corpus_rows)
    red.extend(corpus_red)
    head = f"fixture {args.fixture}（{len(rows)} 行）" if args.fixture else f"台账最近 {len(rows)} 条"
    print(f"{head}，必须声明 locate 的：{', '.join(MUST_HAVE)}")
    if yellow:
        groups, unknown = group_yellow(yellow)
        # 按 REASON_LABEL 的顺序打，不按 dict 插入顺序——后者会随
        # NOT_APPLICABLE 的编辑顺序漂，两次运行的输出不可 diff。
        for code in REASON_LABEL:
            if code in groups:
                print(f"[黄·{code}] {REASON_LABEL[code]}：{', '.join(groups[code])}")
        if unknown:
            print(f"[?] 未登记理由（闸还不知道它为什么不该迁；这不是判据违约）："
                  f"{', '.join(unknown)}")
    # 第三类：不靠 `locate` 但**已经能落到设备**的。`data_contract` 的 `ids` 是
    # `assert:X` / `quarantine:Y`（断言名与原因名，一个原因可能 N 行），永远给不出
    # 单行主键；它走 `details.quarantine_samples`——由写侧 `check_schema --json`
    # 把隔离行搬过来（隔离区在另一个库、主键还是复合的，读侧回查不通）。
    # 所以它留在黄名单里是对的（确实没有 locate），但**不是欠账**，别去"修"它。
    by_sample = sorted({str(r.get("check_id") or "") for r in rows
                        if (r.get("details") or {}).get("quarantine_samples")} - set(NOT_APPLICABLE))
    if by_sample:
        # 已登记在 NOT_APPLICABLE 的不再重复说一遍——上面 `[黄·sample_path]`
        # 那行信息量更大（它还说清了 assert 侧为什么不可能行级）。
        # 这里只剩「闸看到它带了样本、但没人给它登记理由」的那种，是要补文档的信号。
        print(f"[i] 另走隔离行样本定位，但还没登记理由：{', '.join(by_sample)}")
    for msg in corpus_yellow:
        print(f"[黄·corpus] 同一判据有过第二份语料，眼下只有一路在写：{msg}")
    for msg in red:
        print(f"[fail] {msg}")
    if red:
        print(f"\n红 {len(red)} 条：身份不合契约（行级定位 / 语料身份）。"
              f"定位那半见 `docs/20261204_26_缺陷盘点` 第九节，"
              f"语料那半见 `docs/20261212_162`。")
        return 1
    tail = "一致。进了名单的判据都声明了合规的 locate。"
    if corpus_yellow:
        # 只有黄时不许说「语料也一致」——历史那一笔确实发生过，只是现在没在写。
        tail += "语料身份：眼下每个判据只有一路在写，历史见上面 [黄·corpus]。"
    else:
        tail += "语料身份：每个判据只有一份 dataset。"
    print(tail)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 判据要读 `gov_check_run.details` 才能看「能不能 join 回一行」，属真库契约；
# 连不上时退 2（未观测），不是绿。本机实测 1.4 s。
GATE = {
    "label": "台账能定位到行",
    "judges": "ledger_row:locatable",
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_ids_contract.AuditTest.test_must_have_without_locate_is_red",
}
