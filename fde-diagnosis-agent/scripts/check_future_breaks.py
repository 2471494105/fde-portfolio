"""未来兼容提醒：今天写下的四条假设，哪一条已经不成立了。

为什么需要（2026-12-13，`DOC-186`）
-----------------------------------
`DOC-185` 那道闸解决的是「现在库里有没有人认领」。它成立依赖四条**当时为真、
以后不一定为真**的假设：

A1 只有一个真客户（`client_mes`）。登记前缀、`--client=`、聚合里的
   `main_source_schema(client=...)` 都只认一个名字。第二家客户进来时，那家的表
   **不会红，是根本不会被查**——这是本仓库反复踩过的「静默漏判」，不是「漏配」。
A2 `review_by` 会有人读。`external` 两节与 5 条豁免都挂 2027-03-31；到期没人重新
   签字，豁免就变成永久豁免。
A3 CI 里的客户库能代表真库。实际上 CI 只建 4 张表（`data/ci/*.sql`），而登记有
   11 张——CI 绿只证明那 4 张被登记了。
A4 契约「有列就算有契约」。`domains` 留空仍然合规，于是那几列永远不会被值域判据碰。

一手依据
--------
- dbt《freshness》「To exclude a source from freshness calculations, explicitly set
  `freshness: null`.」→ 豁免可以是显式的，但显式不等于永久：显式只是把「没判」写
  进配置里，让它可以被复核。
- AWS Well-Architected `OPS06-BP01`「Every alert maps to a documented and ideally
  automated response, with a clear owner and escalation path.」→ 提醒要有落点（谁在
  什么时候做什么），否则是噪声。
- 同仓库 `DOC-184` 的定论：「到期日证明的是时间过去了，不是事情变坏了」。所以本脚本
  **不**把到期判红——它把到期变成一张要人签字的单子。

四条判据与颜色
--------------
F1 出现第二个 `db_metadata` 客户 → **红**。这一条不需要人判断：代码只查一个前缀，
   另一个前缀下的表永远不会被任何闸看见，而眼前的结论仍然显示为绿。
F2 `gate_states.json` 里 `state=external` 的 `review_by`、`unregistered_tables.json`
   顶层与各条 `review_by`：已过期或 30 天内到期 → **黄**（要求重签或转真信号）。
   过期仍不红，依据同上：时间过去不等于事实变坏；红了会重演 12-10 那次「连红三天
   没人看」。
F3 CI 建库的表集不是「登记表集」的超集 → **黄**，并打印「观测 N / 登记 M / 未观测 K」。
   不红：CI 本来只用小子集跑快，真库一致性由 `check_client_registry.py` 在本机保证。
F4 登记里 `domains` 为空的列 → **黄**，打印列数与前几张表名。不红：留空是当下刻意的
   取舍（没有观测过全量取值，写错的范围比不写更贵），但要让这个数字每次跑都露头。

退出码
------
0 无红（可能带黄）/ 1 有红（只有 F1 会红）

阈值与常量
----------
- `REVIEW_SOON_DAYS = 30`：取一个自然月，目的是在到期前留出一次月度迭代的窗口重签。
  **无外部依据，属人为约定**；失效条件：迭代节奏改成季度时此值偏短，到期当天才发现。
- `CLIENT_VIA = "db_metadata"`：只把真库观测到的登记算作「客户」。CSV 夹具
  （`client_a`，`observed_via=csv_header`）不算客户，否则 F1 今天就会误红——这两个
  文件是测试夹具，不是第二个客户。

失效条件
--------
- 只读文件，不连库：它判的是「登记/配置里的假设」，不是「库里的事实」。库里的事实由
  `check_client_registry.py`（真库）负责。两者不互替。
- F1 依赖 `observed_via` 字段的写法。将来若有人给 CSV 夹具也标 `db_metadata`，F1 会误红。
- F3 用 `CREATE TABLE` 的正则数表名，建表语句换了写法（视图、`SELECT INTO`）就数不到。
- 本脚本不进 `prove_gates.py`：它没有「应当红」的变异体——提醒闸的正确性在于「条件
  成立时说话」，用单测四条正反例守，比造一个假库便宜。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_DIR = ROOT / "data" / "mapping" / "source_schema"
EXEMPT = ROOT / "data" / "mapping" / "unregistered_tables.json"
GATE_STATES = ROOT / "data" / "mapping" / "gate_states.json"
CI_DIR = ROOT / "data" / "ci"

# 只把真库观测到的登记算作「客户」；CSV 夹具不是第二个客户。
CLIENT_VIA = "db_metadata"

# 到期前多少天开始提醒。取 30 = 一个自然月，留出一次月度迭代重签的窗口；无外部依据。
REVIEW_SOON_DAYS = 30

CREATE_TABLE = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?(?:public\.)?([a-z_][a-z0-9_]*)", re.I)

EXIT_OK, EXIT_RED = 0, 1


def _registrations(registry_dir: Path) -> list[dict]:
    out = []
    for p in sorted(registry_dir.glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue  # 坏了由 check_client_registry / check_schema 报，这里不当第二个裁判
    return out


def _client_of(reg: dict) -> str:
    """登记里的 `client` 字段就是前缀（`client_mes`）。缺字段时按文件名兜底会切坏表名，
    所以缺了就跳过——缺字段本身是另一道闸的事。"""
    return str(reg.get("client") or "")


def check_clients(registry_dir: Path = REGISTRY_DIR) -> list[tuple[str, str, str]]:
    """F1：真客户不止一个 → 红。第二个客户下的表不会被任何闸看见。"""
    regs = [r for r in _registrations(registry_dir) if r.get("observed_via") == CLIENT_VIA]
    clients = sorted({c for c in (_client_of(r) for r in regs) if c})
    if len(clients) <= 1:
        return []
    per = {c: sum(1 for r in regs if _client_of(r) == c) for c in clients}
    detail = "、".join(f"{c}({per[c]} 张)" for c in clients)
    return [(
        "红",
        "F1",
        f"出现了第二个真客户：{detail}。`check_client_registry.py` 的 CLIENT、"
        f"`check_schema.py` 的 --client、聚合里的 main_source_schema 都只认一个名字，"
        f"其余客户下的表不会被任何闸看见（静默），而报告仍然显示为绿。改法见 DOC-186。",
    )]


def _days_left(review_by: str, today: dt.date) -> int | None:
    try:
        return (dt.date.fromisoformat(str(review_by)) - today).days
    except (TypeError, ValueError):
        return None


def check_reviews(
    gate_states: Path = GATE_STATES,
    exempt: Path = EXEMPT,
    today: dt.date | None = None,
) -> list[tuple[str, str, str]]:
    """F2：external 与豁免的 review_by 到期 / 临近 → 黄（要人重新签字，不自动红）。"""
    today = today or dt.date.today()
    findings: list[tuple[str, str, str]] = []

    def _judge(label: str, owner: str, review_by: object) -> None:
        left = _days_left(review_by, today)
        if left is None:
            findings.append(("黄", "F2", f"{label}：review_by 缺失或不是 YYYY-MM-DD（现在是 {review_by!r}），"
                                        f"没有到期日的豁免等于永久豁免（owner={owner or '未写'}）"))
        elif left < 0:
            findings.append(("黄", "F2", f"{label}：review_by {review_by} 已过期 {-left} 天，"
                                        f"要么重新签（把新日期与理由写进去），要么转真信号（owner={owner or '未写'}）"))
        elif left <= REVIEW_SOON_DAYS:
            findings.append(("黄", "F2", f"{label}：review_by {review_by} 还有 {left} 天到期，该安排复核了"
                                        f"（owner={owner or '未写'}）"))

    if gate_states.exists():
        states = json.loads(gate_states.read_text(encoding="utf-8")).get("states", {})
        for name, st in states.items():
            if st.get("state") == "external":
                _judge(f"红账 external 节 `{name}`", st.get("owner", ""), st.get("review_by"))

    if exempt.exists():
        data = json.loads(exempt.read_text(encoding="utf-8"))
        for table, ent in sorted(data.get("entries", {}).items()):
            _judge(f"豁免表 `{table}`", ent.get("owner") or data.get("owner", ""), ent.get("review_by"))
    return findings


def check_ci_coverage(ci_dir: Path = CI_DIR, registry_dir: Path = REGISTRY_DIR) -> list[tuple[str, str, str]]:
    """F3：CI 建库的表集不是登记表的超集 → 黄，并把「观测 N / 登记 M / 未观测 K」说全。"""
    built: set[str] = set()
    for p in sorted(ci_dir.glob("*.sql")):
        built |= {m.group(1).lower() for m in CREATE_TABLE.finditer(p.read_text(encoding="utf-8"))}
    registered = {
        str(r.get("table"))
        for r in _registrations(registry_dir)
        if r.get("table") and r.get("observed_via") == CLIENT_VIA
    }
    if not registered:
        return []
    unobserved = sorted(registered - built)
    if not unobserved:
        return []
    return [(
        "黄",
        "F3",
        f"CI 只观测 {len(built & registered)} 张、登记 {len(registered)} 张、未观测 {len(unobserved)} 张"
        f"（{'、'.join(unobserved)}）。CI 里的绿只覆盖这几张，不要读成「客户库都验过了」。",
    )]


def check_domains(registry_dir: Path = REGISTRY_DIR) -> list[tuple[str, str, str]]:
    """F4：domains 留空的列数 → 黄。留空是刻意取舍，但要让这个数字每次露头。"""
    empty = 0
    total = 0
    by_table: dict[str, int] = {}
    for reg in _registrations(registry_dir):
        if reg.get("observed_via") != CLIENT_VIA:  # 与 F1/F3 同一个「客户」定义，夹具不混进分母
            continue
        domains = reg.get("domains") or {}
        cols = [c for c in reg.get("columns", []) if c.get("name")]
        total += len(cols)
        for c in cols:
            if not domains.get(c["name"]):
                empty += 1
                by_table[str(reg.get("table"))] = by_table.get(str(reg.get("table")), 0) + 1
    if not empty:
        return []
    top = sorted(by_table.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    head = "、".join(f"{t}({n})" for t, n in top)
    return [(
        "黄",
        "F4",
        f"{empty}/{total} 列没有声明值域（domains 空），这些列不会被值域判据碰；"
        f"前几处：{head}。这是当下刻意的取舍（没观测过全量取值，写错范围比不写更贵），不是「已覆盖」。",
    )]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="未来兼容提醒：四条假设哪条已经不成立")
    ap.add_argument("--today", help="按哪天算到期（YYYY-MM-DD），默认今天")
    ap.add_argument("--registry-dir", help="登记目录，默认 data/mapping/source_schema")
    ap.add_argument("--ci-dir", help="CI 建库脚本目录，默认 data/ci")
    args = ap.parse_args(argv)

    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    reg_dir = Path(args.registry_dir) if args.registry_dir else REGISTRY_DIR
    ci_dir = Path(args.ci_dir) if args.ci_dir else CI_DIR

    findings = (
        check_clients(reg_dir)
        + check_reviews(today=today)
        + check_ci_coverage(ci_dir, reg_dir)
        + check_domains(reg_dir)
    )

    print("未来兼容提醒（DOC-186）：今天写下的四条假设还成不成立")
    if not findings:
        print("[OK] 四条假设都还成立。")
        return EXIT_OK

    for level, code, msg in findings:
        print(f"[{level}] {code} {msg}")

    red = sum(1 for f in findings if f[0] == "红")
    yellow = len(findings) - red
    print(f"—— 红 {red} 条（旧假设已失效，需要改代码）/ 黄 {yellow} 条（需要签字或记账）")
    return EXIT_RED if red else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 0.2 s，
# 留约 300 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "未来兼容提醒",
    "judges": "assumption:future_break",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "data/mapping/gate_states.json",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_future_breaks.ClientsTest.test_second_db_client_is_red",
}
