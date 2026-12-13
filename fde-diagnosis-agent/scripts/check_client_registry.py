"""客户库的表，必须有人认领：库里有、既没登记也没豁免 → 红。

为什么需要（2026-12-13）
------------------------
`source_schema` 节只回答一个方向：**登记 → 真库**（登记的列还在不在、新加的列
要不要收）。反方向没人问：**真库 → 登记**，库里有、登记没有的表算谁的。

实测（2026-12-13）：`fde_client` 16 张表，`client_mes_*.json` 登记 7 张。剩下的
9 张不是「没有判据」，是**连契约都没有**：没有列级 `domains`（`range` / `enum` /
`temporal_role`），于是量纲判据与停更判据在它们身上**永远绿**——不是「判过了没
问题」，是「没人问过」。其中 6 张在判据代码里被读（`gov_check_run` 10 处、
`md_station` 7 处、`biz_alarm` 6 处、`gov_alert` 4 处、`gov_issue_catalog` 4 处、
`biz_repair_order` 2 处），也就是说：**判据在读没有契约的列**。

一手依据（原句 → 落点）
------------------------
- dbt《Model contracts》「When the `contract` configuration is enforced, dbt will
  ensure that your model's returned dataset exactly matches the attributes you have
  defined in YAML」→ 声明只有被验证时才是契约；只写文件不验证 = 文档。
- dbt《freshness》「To exclude a source from freshness calculations, explicitly set
  `freshness: null`.」→ 豁免要**显式写出来**，不能靠「没配就没判」。
- AWS Well-Architected `OPS06-BP01`「Every alert maps to a documented and ideally
  automated response, with a clear owner and escalation path.」→ 未被认领的表就是
  「没有 owner 的告警」，而它连告警都发不出来。

五条判据
--------
R1 库里有、既没登记也不在豁免表 → 红（这张表从此无人认领）
R2 库里既登记又豁免 → 红（两处声明，冲突不许沉默）
R3 登记了、库里没这张表 → 红（登记过期，不是「跳过」）
R4 登记与真库列集合/类型/必填不一致 → 红（复用 `app.ds.source_schema.diff`，
   不另写一把尺子）
R5 豁免条目的 `why` / `owner` / `review_by` 缺失 → 红；`review_by` 过期 → 只提醒
   （到期日证明的是时间过去了，不证明事实变坏了，同 `DOC-184`）

退出码
------
0 全过 / 1 有红 / 2 拿不到库元数据（**不能算绿**：没观测到 ≠ 没问题）

失效条件
--------
- 本闸只判「有没有契约、契约与真库是否一致」，不判「契约写得对不对」：`domains`
  留空仍然合规，只是那条列不会被值域判据碰。留空的代价写在各自登记的 `limits` 里。
- 豁免表在 `data/mapping/`（不在 `source_schema/`）：那个目录的每个 `*.json` 都是一份
  登记，塞一个不是登记的文件进去会把「glob 该目录 = 全部登记」这条隐含前提弄坏。
- 豁免表是白名单，必须人手维护；`review_by` 过期只打印，没人读提醒它就等于永久豁免。
- 表名取自 `information_schema.tables` 的 `public` schema：换 schema、加 view、
  加分区表都不在本闸视野内。
- CI 的 `fde_client` 只建 4 张表（`data/ci/*.sql`），所以这道闸在 CI 里只能证明
  「这 4 张都被登记了」，证明不了本机那 16 张。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import source_schema as ss  # noqa: E402

REGISTRY_DIR = ss.REGISTRY_DIR
EXEMPT = ROOT / "data" / "mapping" / "unregistered_tables.json"

# 客户面登记的前缀。改成别的名字时要连带改 `check_schema.py` 的 `--client=` 用法与
# `verify_switch.py`，那里也硬编码了 `client_mes`（既有现状，本闸不改它们）。
CLIENT = "client_mes"

# 拿不到库元数据时退 2。理由：0 会被读成「查过了，没问题」，而这里什么都没查到。
EXIT_UNOBSERVED = 2


def load_registry(client: str = CLIENT, root: Path | str | None = None) -> dict:
    """读全部已登记的表：{table: 登记内容}。键取文件里的 `table`，不取文件名——
    文件名前缀里有下划线（`client_mes_`），按 `_` 切会把表名切坏。"""
    base = Path(root) if root else REGISTRY_DIR
    out = {}
    for p in sorted(base.glob(f"{client}_*.json")):
        reg = json.loads(p.read_text(encoding="utf-8"))
        out[reg["table"]] = reg
    return out


def load_exempt(path: Path | str | None = None) -> dict:
    """读豁免表。文件可以不存在（等于没有豁免），但存在就必须能解析。"""
    p = Path(path) if path else EXEMPT
    if not p.exists():
        return {"entries": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def _exempt_entry_problems(table: str, ent: dict) -> list[str]:
    out = []
    if not str(ent.get("why") or "").strip():
        out.append(f"{table}: 豁免缺 why —— 没有理由的豁免按未登记处理")
    if not str(ent.get("owner") or "").strip():
        out.append(f"{table}: 豁免缺 owner —— 没人接的豁免只是把红藏起来")
    if not str(ent.get("review_by") or "").strip():
        out.append(f"{table}: 豁免缺 review_by —— 没有复查日的豁免会一直躺着")
    return out


def coverage_problems(tables, registry: dict, exempt: dict, today: dt.date) -> tuple[list[str], list[str]]:
    """R1 / R2 / R5。返回 (红, 提醒)。`tables` 是库里实际存在的表名。"""
    red, notes = [], []
    ents = (exempt or {}).get("entries") or {}
    seen = set(tables)

    for t in sorted(seen):
        has_reg = t in registry
        has_ex = t in ents
        if has_reg and has_ex:
            red.append(f"{t}: 两边都声明了（登记 + 豁免）—— 冲突不许沉默，删一个再跑")
        elif has_ex:
            red.extend(_exempt_entry_problems(t, ents[t] or {}))
        elif not has_reg:
            red.append(
                f"{t}: 库里有、既没登记也没豁免 —— 没有列级契约，量纲与停更判据在它身上永远绿")

    for t in sorted(ents):
        rb = str((ents[t] or {}).get("review_by") or "")
        if t not in seen:
            notes.append(f"{t}: 豁免了，但库里已没有这张表 —— 豁免可以删了")
            continue
        try:
            due = dt.date.fromisoformat(rb)
        except ValueError:
            red.append(f"{t}: review_by 不是日期（{rb!r}）—— 复查日读不懂就等于没有")
            continue
        if due < today:
            notes.append(f"{t}: 复查日已过（{rb}）—— 到期只说明时间过去了，请重新判一次")
    return red, notes


def drift_problems(registry: dict, observed: dict) -> list[str]:
    """R3 / R4：登记的每张表都要在真库里，且列集合/类型/必填对得上。"""
    red = []
    for t in sorted(registry):
        if t not in observed:
            red.append(f"{t}: 登记了，但库里没有这张表 —— 登记过期，不是「跳过」")
            continue
        d = ss.diff(registry[t], observed[t])
        breaks = ss.breaking({**d, "observed": observed[t]}, registry[t])
        bits = []
        if d["added"]:
            bits.append(f"新增列 {d['added']}")
        if d["removed"]:
            bits.append(f"消失列 {d['removed']}")
        if d["type_changed"]:
            bits.append("改类型 " + ", ".join(f"{c['column']}:{c['was']}→{c['now']}" for c in d["type_changed"]))
        if d["required_changed"]:
            bits.append("改必填 " + ", ".join(f"{c['column']}:{c['was']}→{c['now']}" for c in d["required_changed"]))
        if d["rename_suspect"]:
            bits.append(f"疑似改名 {d['rename_suspect']}")
        if bits or breaks:
            red.append(f"{t}: " + "；".join(bits + breaks))
    return red


def observe_tables(dsn: str | None = None) -> tuple[list[str], dict]:
    """问真库：public 下有哪些表、每张表的列。返回 (表名列表, {表: 列})。

    DSN 取法照 `align_client_mes.py`：先 `FDE_CLIENT_DSN`，再 `pgdsn.admin(db="fde_client")`。
    不直接用 `admin(db=...)` 的原因（2026-12-13 踩到）：`admin()` 只要 `FDE_PG_SUPER_DSN`
    在就会**忽略库名**返回那一串，CI 里它指向别的库，这道闸就会去问一个没有客户表的库，
    然后「每张表都有人认领」——绿得毫无意义。
    """
    import os

    import psycopg
    from pgdsn import admin

    conn_str = dsn or os.environ.get("FDE_CLIENT_DSN") or admin(db="fde_client")
    with psycopg.connect(conn_str) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1")
        tables = [r[0] for r in cur.fetchall()]
        observed = {}
        for t in tables:
            cur.execute(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
                (t,))
            observed[t] = ss.parse_information_schema(cur.fetchall())
    return tables, observed


def load_observed_json(path: str) -> tuple[list[str], dict]:
    """从夹具读列（CI 无库或想固定输入时用）。格式：{"tables": {"t": [{name,type,required}...]}}。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    tables = sorted(payload.get("tables") or {})
    observed = {t: {c["name"]: c for c in cols} for t, cols in (payload.get("tables") or {}).items()}
    return tables, observed


def main(argv: list[str]) -> int:
    dsn, observed_json, registry_dir, exempt_path = None, "", "", ""
    today = dt.date.today()
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--observed-json="):
            observed_json = a.split("=", 1)[1]
        elif a.startswith("--registry-dir="):
            registry_dir = a.split("=", 1)[1]
        elif a.startswith("--exempt="):
            exempt_path = a.split("=", 1)[1]
        elif a.startswith("--today="):
            today = dt.date.fromisoformat(a.split("=", 1)[1])
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    registry = load_registry(root=registry_dir or REGISTRY_DIR)
    exempt = load_exempt(exempt_path or EXEMPT)

    try:
        if observed_json:
            tables, observed = load_observed_json(observed_json)
        else:
            tables, observed = observe_tables(dsn)
    except Exception as exc:  # 连不上 / 表读不到：没观测到 ≠ 没问题
        print(f"[unobserved] 拿不到客户库元数据：{exc}", file=sys.stderr)
        print("[unobserved] 这道闸在没有库的时候不能算绿，退 2", file=sys.stderr)
        return EXIT_UNOBSERVED

    red, notes = coverage_problems(tables, registry, exempt, today)
    red += drift_problems(registry, observed)

    excl = (exempt or {}).get("entries") or {}
    print(f"客户库 public 表 {len(tables)} 张 / 已登记 {len(registry)} 张 / 豁免 {len(excl)} 张")
    for t in sorted(set(tables) - set(registry) - set(excl)):
        print(f"  [未认领] {t}")
    for line in red:
        print(f"[red] {line}")
    for line in notes:
        print(f"[note] {line}")

    if red:
        print(f"\n有 {len(red)} 处红：库里有的表必须有人认领，登记必须与真库一致。")
        return 1
    print("\n每张表都有人认领，登记与真库一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# ring=2 且 deps=db：TAP 只收 hermetic 的进提交前，「要连库」的只能在真库环跑，
# 没库时退 2 = 未观测（不是绿）。budget_s=300 借 medium 档，实测 0.85 s，
# 余量留给远端库和慢盘。失效条件：库里十几万行以后单次扫描超 300 s，换 R3。
GATE = {
    "label": "客户库有没有人认领",
    "judges": "client_table:claimed",
    "ring": 2,
    "deps": "db",
    "severity": "block",
    "owner": "data/mapping/unregistered_tables.json",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_client_registry.Coverage.test_unclaimed_table_is_red",
}
