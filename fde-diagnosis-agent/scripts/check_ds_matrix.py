"""跨源测试：四种进入形态 → 同一块 staging → 同一套断言。

测的不是「源能不能连」，是「换源之后契约还在不在」。

四种形态：
  pg     直连真表（带 PK / FK / CHECK），装不进去的脏行会被数据库拒绝
  csv    文件导出导入（无任何约束），脏行照单全收
  http   分页接口（无约束 + 限流），脏行照单全收
  client 客户的列名 / 斜杠日期 / 百分制：把**同一份数据** unapply 成客户格式，再经映射读回

第四种形态有一条前提，早期版本漏了：它必须是**同一份数据**穿客户格式。旧实现读
data/sandbox/from_client/ 那份独立样本（里面刻意造了空设备号、大小写重复、超范围
置信度、未来时间、空批次），装的根本不是另外三种形态那批值——比出来的「B 类不一致」
是判据把两份数据当成一份，不是搬运丢了信息。那份样本现在单独跑，见 probe_client_dirty()。

刻意在源数据里塞一条 device_id=CX-999 的日志：
  - pg 形态走真表，FK 会拒绝，只落地 8 条；
  - csv / http / client 形态走无约束的落地表，9 条全部落地。
所以 B 类（业务规则）应当在四种形态上完全一致，而 A 类（结构约束）只在换源后红。
这正是「DB 是 pg 形态的额外保护，换源就没有了」的实测。

用法：python scripts/check_ds_matrix.py
"""

import csv
import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
import check_data_contract as cdc  # noqa: E402
from app.ds.mapping import Mapping  # noqa: E402

DSN = "postgresql://postgres:postgres@localhost:5432/fde_sandbox"
OUT_DIR = ROOT / "data" / "sandbox" / "from_csv"
CLIENT_DIR = ROOT / "data" / "sandbox" / "from_client"
MAPPING_PATH = ROOT / "data" / "mapping" / "client_a.json"

SPECS = {
    "devices": [
        "device_id", "line", "station", "camera_model",
        "lens_model", "light_model", "install_date", "maintenance_cycle_days",
    ],
    "defect_logs": [
        "id", "ts", "device_id", "station", "defect_type",
        "confidence", "batch", "verdict", "is_actually_ok",
    ],
}

STG_TABLES = {"devices": "stg_devices", "defect_logs": "stg_defect_logs"}
STG_NONEMPTY = ["stg_devices", "stg_defect_logs"]


def read_source(conn) -> dict:
    out = {}
    with conn.cursor() as cur:
        for table, cols in SPECS.items():
            cur.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY 1")
            out[table] = [dict(r) for r in cur.fetchall()]
    return out


def truncate_stg(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("TRUNCATE stg_devices, stg_defect_logs")


def insert_rows(conn, table, rows, src) -> None:
    cols = SPECS[table]
    ph = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO stg_{table} ({', '.join(cols)}, _src) VALUES ({ph}, %s)"
    with conn.cursor() as cur:
        for rec in rows:
            cur.execute(sql, [rec.get(c) for c in cols] + [src])


# ---------------------------------------------------------------- pg
def load_pg(conn) -> None:
    """走真表：约束在这儿生效，装不进去的就是装不进去。"""
    with conn.cursor() as cur:
        for table, cols in SPECS.items():
            cols_s = ", ".join(cols)
            cur.execute(
                f"INSERT INTO stg_{table} ({cols_s}, _src) "
                f"SELECT {cols_s}, 'pg' FROM {table}"
            )


# ---------------------------------------------------------------- csv
def load_csv(conn, data) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for table, cols in SPECS.items():
        path = OUT_DIR / f"{table}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=cols)
            writer.writeheader()
            for rec in data[table]:
                writer.writerow({k: ("" if v is None else v) for k, v in rec.items()})
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        insert_rows(conn, table, rows, "csv")


# ---------------------------------------------------------------- http
def _jsonable(rows):
    out = []
    for rec in rows:
        item = {}
        for k, v in rec.items():
            if isinstance(v, bool):
                item[k] = "t" if v else "f"
            elif v is None:
                item[k] = None
            else:
                item[k] = str(v)
        out.append(item)
    return out


def build_client(data):
    """假接口：分页 + 第二页第一次请求 429，用来测重试是否真的存在。"""
    seen_429 = set()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        table = "devices" if path.endswith("/devices") else "defect_logs"
        page = int(request.url.params.get("page", "1"))
        size = int(request.url.params.get("size", "3"))
        key = (table, page)
        if table == "devices" and page == 2 and key not in seen_429:
            seen_429.add(key)
            return httpx.Response(429, json={"error": "rate limited"})
        rows = data[table]
        start = (page - 1) * size
        chunk = rows[start:start + size]
        payload = {"items": _jsonable(chunk), "total": len(rows), "page": page}
        return httpx.Response(
            200,
            content=json.dumps(payload, ensure_ascii=False),
            headers={"content-type": "application/json"},
        )

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://qms.local")


def fetch_page(client, table, page, size, retries=4):
    for attempt in range(retries):
        resp = client.get(f"/api/{table}", params={"page": page, "size": size})
        if resp.status_code == 429:
            time.sleep(0.05 * (2 ** attempt))
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError(f"{table} 第 {page} 页重试 {retries} 次仍被限流")


def load_http(conn, data) -> None:
    size = 3
    with build_client(data) as client:
        for table, cols in SPECS.items():
            page = 1
            while True:
                payload = fetch_page(client, table, page, size)
                items = payload["items"]
                if not items:
                    break
                insert_rows(conn, table, items, "http")
                if page * size >= payload["total"]:
                    break
                page += 1


# ---------------------------------------------------------------- client
def pass_through_client(data, mapping) -> dict:
    """同一份数据穿一趟客户格式：内部行 → unapply 成客户 CSV → apply 读回。

    这条路子回答的是「客户把列名、日期格式、单位全换掉之后，数据能不能原样搬进来」。
    只看 apply 不报错回答不了：不报错只说明「认得」，不代表「没丢」。
    """
    back = {}
    with TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for table in SPECS:
            raw = mapping.unapply(table, data[table])
            path = tmp / mapping.source_name(table)
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(raw[0]) if raw else [])
                writer.writeheader()
                writer.writerows(raw)
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                back[table] = mapping.apply(table, list(csv.DictReader(fh)))
    return back


def load_client(back):
    """把往返结果灌进 staging。闭包形式，避免同一份数据生成两遍。"""

    def _load(conn, _data=None):
        for table in SPECS:
            insert_rows(conn, table, back[table], "client")

    return _load


def compare_roundtrip(data, back, mapping) -> dict:
    """往返后哪些字段的值真的变了。

    B 类一致只说明「契约结论没变」，不等于「值没丢」。丢秒、百分制取整这类差异
    客户现场一定会问，所以要单独数出来，而不是被「B 类全绿」盖过去。

    按字段类型分开比：`real` 用容差。0.91 / 0.01 再 * 0.01 得到 0.9100000000000001，
    这是浮点表示，用 `!=` 会把它当成「变了」。这类噪声只占很小一部分（实测 21/1000），
    大头是真正的截断——整数百分比吃掉第三位小数、分钟精度吃掉秒，两者必须分开，
    否则会把「客户格式装不下的精度」和「浮点表示」混成一句含糊的「字段变了」。
    """
    out = {}
    for table, cols in SPECS.items():
        spec = (mapping.tables.get(table) or {}).get("fields") or {}
        cells, fields = 0, set()
        for a, b in zip(data[table], back[table]):
            for c in cols:
                va, vb = a.get(c), b.get(c)
                if (spec.get(c) or {}).get("type") == "real" \
                        and va is not None and vb is not None \
                        and math.isclose(float(va), float(vb), rel_tol=1e-9, abs_tol=1e-12):
                    continue
                if va != vb:
                    cells += 1
                    fields.add(c)
        out[table] = {
            "rows": len(data[table]),
            "cells_diff": cells,
            "fields": sorted(fields),
        }
    return out


def probe_client_dirty(conn) -> dict:
    """客户真实样本（from_client/）：刻意脏，只问「断言层接不接得住」。

    它不进 B 类一致性比较——那份样本装的是另一批值，不是这份数据的客户格式版本。
    预期命中 B1（第 1 行空设备号）/ B2（cx-101 与 CX-101 大小写重复）/ B3（置信度
    150、-10）/ B4（2027 年）/ B5（第 7 行工位写成「4号线」，不是「N号工位」）/
    B6（空批次、`A`）。命中数与预期对不上，说明映射或断言有一边变了。
    """
    mapping = Mapping.from_file(MAPPING_PATH)
    truncate_stg(conn)
    conn.commit()
    for table in SPECS:
        path = CLIENT_DIR / mapping.source_name(table)
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            raw = list(csv.DictReader(fh))
        insert_rows(conn, table, mapping.apply(table, raw), "client")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM stg_devices")
        n_dev = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM stg_defect_logs")
        n_logs = cur.fetchone()["n"]
    fails, a_fails, _ = cdc.run(DSN, STG_TABLES, STG_NONEMPTY, verbose=False,
                                allow_missing=("*",))
    truncate_stg(conn)
    conn.commit()
    return {
        "devices": n_dev,
        "logs": n_logs,
        "b_hit": sorted(set(fails) - set(a_fails)),
        "a_hit": sorted(set(a_fails)),
    }


def probe_nomap(conn) -> str:
    """反面：不配映射，直接把客户列名灌进去，看它撞在哪儿。"""
    with (CLIENT_DIR / "equipment.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        raw = list(csv.DictReader(fh))
    cols = list(raw[0])
    ph = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO stg_devices ({', '.join(cols)}) VALUES ({ph})"
    try:
        with conn.cursor() as cur:
            for rec in raw:
                cur.execute(sql, [rec.get(c) for c in cols])
        conn.commit()
        return "意外插进去了"
    except Exception as exc:
        conn.rollback()
        return f"{type(exc).__name__}: {str(exc).splitlines()[0]}"


# ---------------------------------------------------------------- main
def main(argv=None) -> int:
    json_out = ""
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        data = read_source(conn)
        # 注入一条「设备号写错」的日志：pg 真表装不进去，外部源装得进去。
        # ts 用 datetime 而不是字符串：四种形态比的必须是同一份数据，类型也对齐
        # （库里读出来就是 datetime，这里写字符串会让 csv 形态多一条隐式路径）。
        data["defect_logs"].append({
            "id": 9001, "ts": datetime(2026, 11, 4, 8, 0, 0), "device_id": "CX-999",
            "station": "2号工位", "defect_type": "划伤", "confidence": 0.88,
            "batch": "B20261104", "verdict": "NG", "is_actually_ok": False,
        })

        # 客户形态必须先算出往返结果：一致性比较要的是「同一份数据」，
        # 不是「一份长得像客户导出、装着另一批值的样本」。
        mapping = Mapping.from_file(MAPPING_PATH)
        back = pass_through_client(data, mapping)
        roundtrip = compare_roundtrip(data, back, mapping)

        summary = []
        loaders = (
            ("pg", None),
            ("csv", load_csv),
            ("http", load_http),
            ("client", load_client(back)),
        )
        for name, loader in loaders:
            truncate_stg(conn)
            conn.commit()
            if name == "pg":
                load_pg(conn)
            else:
                loader(conn, data)
            conn.commit()

            with conn.cursor() as cur:
                cur.execute("SELECT count(*) AS n FROM stg_defect_logs")
                n_logs = cur.fetchone()["n"]
                cur.execute("SELECT count(*) AS n FROM stg_devices")
                n_dev = cur.fetchone()["n"]

            fails, a_fails, _ = cdc.run(DSN, STG_TABLES, STG_NONEMPTY, verbose=False,
                                allow_missing=("*",))
            b_fails = sorted(set(fails) - set(a_fails))
            summary.append((name, n_dev, n_logs, b_fails, sorted(set(a_fails))))

        nomap_msg = probe_nomap(conn)
        dirty = probe_client_dirty(conn)
        truncate_stg(conn)
        conn.commit()

    print()
    print(f"{'形态':<6} {'设备':>4} {'日志':>4}  {'B 类红':<22} {'A 类红'}")
    print("-" * 72)
    for name, n_dev, n_logs, b_fails, a_fails in summary:
        print(f"{name:<6} {n_dev:>4} {n_logs:>4}  {','.join(b_fails) or '无':<22} {','.join(a_fails) or '无'}")

    b_sets = {tuple(item[3]) for item in summary}
    # 「一致」不等于「正确」（2026-12-01 补）。
    #
    # pg 形态读的是库里的真表，它是这条对比的基线：连基线都在红，说明数据本身不满足
    # 契约，四条路径「一致地红」只是共同继承了一个坏输入。原来只判 len(b_sets)==1，
    # 这种情况会打印「B 类在四种形态上一致：是」并 EXIT=0——读的人会把这句话理解成
    # 「四种形态都没问题」。data_health 那边有契约检查兜底，但单独跑这个脚本时没有，
    # 所以判据必须自带这一条。
    baseline = next((x for x in summary if x[0] == "pg"), None)
    baseline_b_fail = list(baseline[3]) if baseline else []
    print("-" * 72)
    print("注：pg 少 1 条日志，是 CX-999 那条被真表的外键挡在门外——它从未进入 stg，")
    print("    所以 A1 在 pg 形态无从报；csv / http / client 把它原样搬进来，A1 才红。")
    print(f"不配映射直接灌客户文件：{nomap_msg}")
    print(f"B 类在四种形态上一致：{'是' if len(b_sets) == 1 else '否'}")
    if baseline_b_fail:
        print(f"但基线（pg）自己有 {len(baseline_b_fail)} 条 B 类红：{','.join(baseline_b_fail)}")
        print("  「一致」只说明四条路径错得一样，不说明数据是对的——先修数据再看这一行。")
    print("A 类只在换源后红，说明 pg 的结构约束不是断言的替代品，是叠加在它上面的额外保护。")

    diff_cells = sum(v["cells_diff"] for v in roundtrip.values())
    touched = sorted({f for v in roundtrip.values() for f in v["fields"]})
    print(f"映射往返（内部→客户→映射读回）：{diff_cells} 格变化"
          + (f"，字段 {'/'.join(touched)}" if touched else "，逐值一致"))
    if touched:
        print("  客户 A 的导出里 conf_pct 是整数百分比、captured_at 只到分钟，这两列必然被截：")
        print("  实测 0.891 → 0.89（最多差 0.005）、00:49:07 → 00:49:00（最多差 59 秒），"
              "其余列逐值一致。")
        print("  这是客户格式的表达力上限，不是转换缺陷——接客户前要先问「置信度有没有小数位、"
              "时间要不要秒」。")
    print(f"客户脏样本（from_client/，不进一致性）：{dirty['devices']} 台 / {dirty['logs']} 条，"
          f"B 类命中 {','.join(dirty['b_hit']) or '无'}"
          f"（A 类 {','.join(dirty['a_hit']) or '无'}）")
    print("  那份样本装的是另一批值，只回答「断言接不接得住」，不参与上面的 B 类比较。")

    # 结构化落盘（G6）：四形态结果进报告 meta，别只活在终端输出里
    if json_out:
        payload = {
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "db": DSN.rsplit("/", 1)[-1],
            "forms": [
                {"name": n, "devices": nd, "logs": nl, "b_fail": b, "a_fail": a}
                for n, nd, nl, b, a in summary
            ],
            "b_consistent": len(b_sets) == 1,
            # 基线自己红在哪：报告里必须有这个数，否则「一致」两个字会被当成「通过」。
            "baseline_b_fail": baseline_b_fail,
            "roundtrip": roundtrip,
            "dirty_probe": dirty,
            "nomap": nomap_msg,
            "status": "ok" if (len(b_sets) == 1 and not baseline_b_fail) else "fail",
        }
        Path(json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"JSON 已写入 {json_out}")

    if len(b_sets) != 1:
        print("\n[FAIL] B 类结果不一致：某条形态在搬运过程中丢了信息")
        return 1
    if baseline_b_fail:
        print("\n[FAIL] 四种形态一致地红在：" + ",".join(baseline_b_fail))
        print("       基线（pg）读的就是库里的真表，它红说明数据不满足契约；")
        print("       四条路径一起红只是共同继承同一个坏输入，不能算通过。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
