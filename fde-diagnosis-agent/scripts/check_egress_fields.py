# -*- coding: utf-8 -*-
"""闸：对外产物里出现的字段，必须先在白名单登记过。

为什么要这道闸
-------------
F-16 原写的是「PII 没过闸」——判据栏挂的是 ML Test Score 的 D5（"模型输出不得含
敏感信息"）。复查时去测：客户库 40 张表里一张人员表都没有，`eval/` 下 339 份报告
里也没有一条真手机号、真邮箱、真身份证。也就是说这条"没发生"，不是"发生过"。

但它会怎么坏是清楚的：模型把工单备注里的联系电话复述进 `claims[].text`，或者某天
有人在 `meta` 里加一个 `operator_phone` 方便排查——两种都通过，因为**出口没有任何
结构约束**。报告的形态今天靠约定维持，不是靠代码。

所以闸不做"扫敏感词"（那条路先被自己的哈希挡死，见下），做"结构白名单"：
产物能长什么样，写在表里；长出表外的东西，当场红。

一手对照
--------
Prometheus / Alertmanager 对"告警必须可动作"的表述与 Google SRE Book ch.6 同源：
常驻噪音会让人学会忽略告警（`When pages occur too frequently, employees second-guess,
skim, or even ignore incoming alerts`）。出口闸同理——一条天天假红的闸会被关掉，
所以宁可只锁结构，也不做会大量假阳的全文敏感词扫描。
    https://sre.google/sre-book/monitoring-distributed-systems/

为什么不是"扫手机号"
--------------------
实测：`meta.code_hash` 有一份是 `15213764895e`，前 11 位 `15213764895` 正好是合法
手机号段。纯正则扫描第一版就假红三份报告。豁免只给两类——键名是已知哈希键，或者
值本身是 12/16/32/40/64 位纯十六进制。11 位纯数字**不豁免**：客户的手机号就是那个形状。

五条判据
--------
1. 报告顶层键 ⊆ `report_top`。多一个键说明有人往出口加了东西，没登记。
2. `meta` 下的键 ⊆ `report_meta`。meta 现在全是哈希与统计，任何 `*_phone`、
   `*_name`、`operator` 都会在这里被挡住。
3. 所有字符串值里不许出现手机号 / 身份证 / 邮箱形状（豁免见上）。
4. `--with-db`：`gov_alert.detail` 出现过的键 ⊆ `alert_detail`。这条要在本机跑，
   CI 无库。detail 是推给中控台的事件正文，等同出口。
5. `--strict-missing`：白名单里的键必须真的出现过。防"登记了但早就不用了"的死名单
   ——死名单会让 1、2 两条的判据形同虚设（新键照登记，老键没人清）。
   这条**不开**在 CI：CI 只有 8 份入库报告，覆盖不全所有 meta 键，开了必红。

退出码
------
0 绿 / 1 红 / 3 跑不了（白名单读不到或格式不对）。
跑不了不装绿——白名单坏了就说明这道闸此刻没有在保护任何东西。

    python scripts/check_egress_fields.py              # 判据 1-3（CI 用）
    python scripts/check_egress_fields.py --with-db    # 再加判据 4（本机）
    python scripts/check_egress_fields.py --strict-missing   # 再加判据 5（本机）

失效条件
--------
- 中文姓名、地址、自由文本里的病史，正则认不出来。这条闸管"结构 + 明显的证件号"，
  真正的脱敏必须在数据进库前做。表里 `_已知局限` 也写了这句。
- 客户库哪天真的加了人员表，`report_top` 这类结构锁仍然成立，但"值扫描"的必要性
  会从"补网"变成"主网"——那时要重估这套豁免是否还够。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import runlog  # noqa: E402
DEFAULT_ALLOW = ROOT / "egress_allowlist.json"
EVAL_DIR = ROOT / "eval"

# 手机号：中国大陆 11 位，前后不能紧邻数字。
# 不加前后界就会把 `15213764895e` 之外的 `M-13812345678-01` 切出半截来。
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 身份证：18 位，末位可为 X。
_IDCARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
# 邮箱：不用 RFC 全量语法，只用"看得像就行"。这个仓库的出口里出现邮箱本身就是异常，
# 宁可多报一次让人看，也不漏。
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# 常见哈希长度。值是这些长度且全是十六进制时，按哈希处理、不扫。
# 12 是被现实逼出来的（1512…e 那种 sha256 前 12 位）。
_HASH_LENS = (12, 16, 32, 40, 64)


def load_allowlist(path: Path) -> dict:
    """读白名单。`_` 开头的键是说明，不参与判据。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    allow = {k: v for k, v in raw.items() if not k.startswith("_")}
    for key in ("report_top", "report_meta", "alert_detail", "hash_keys"):
        if not isinstance(allow.get(key), list):
            raise ValueError(f"白名单缺 {key} 或不是列表：{path}")
        if len(set(allow[key])) != len(allow[key]):
            dup = [k for k in allow[key] if allow[key].count(k) > 1]
            raise ValueError(f"白名单 {key} 有重复项：{sorted(set(dup))}")
    return allow


def is_hash_shaped(value: str) -> bool:
    """值本身像哈希就跳过。纯数字 11 位**不算**——那是手机号。"""
    if len(value) not in _HASH_LENS:
        return False
    return all(c in "0123456789abcdefABCDEF" for c in value)


def pii_in(value: str) -> str:
    """返回命中的种类名，没命中返回空串。"""
    if is_hash_shaped(value):
        return ""
    if _PHONE.search(value):
        return "手机号"
    if _IDCARD.search(value):
        return "身份证"
    if _EMAIL.search(value):
        return "邮箱"
    return ""


def _walk(node, path: str, key: str, allow: dict, out: list[str]) -> None:
    """深度优先，所有字符串值都过一遍 pii_in。"""
    if isinstance(node, dict):
        for k, v in node.items():
            _walk(v, f"{path}.{k}" if path else k, k, allow, out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk(v, f"{path}[{i}]", key, allow, out)
    elif isinstance(node, str):
        if key in allow["hash_keys"]:
            return
        kind = pii_in(node)
        if kind:
            out.append(f"{path} 里出现{kind}形状：{node[:40]!r}")


def scan_report(doc: object, allow: dict, where: str = "") -> list[str]:
    """一份报告的判据 1-3。纯函数，测试直接调。"""
    out: list[str] = []
    if not isinstance(doc, dict):
        return [f"{where} 顶层不是对象（{type(doc).__name__}）——报告格式变了"]

    top_ok = set(allow["report_top"])
    for k in doc:
        if k not in top_ok:
            out.append(
                f"{where} 顶层出现未登记键 {k!r}——"
                f"要让它出口就在 egress_allowlist.json 的 report_top 里登记"
            )
    for k in top_ok - set(doc):
        # 缺键不算错：历史报告不都有 seed_hash / scans。只在 --strict-missing 另查。
        pass

    meta = doc.get("meta")
    if isinstance(meta, dict):
        meta_ok = set(allow["report_meta"])
        for k in meta:
            if k not in meta_ok:
                out.append(
                    f"{where} meta 出现未登记键 {k!r}——"
                    f"meta 里有客户数据是最危险的一种，登记前先想清楚它会不会被看"
                )
    elif meta is not None:
        out.append(f"{where} meta 不是对象（{type(meta).__name__}）")

    _walk(doc, "", "", allow, out)
    return out


def report_files(root: Path) -> list[Path]:
    """eval/ 下（含子目录）的诊断报告 `report_2*_*.json`。

    不含 `report_round3.json` / `report_eval_*.json` 那批早期的聚合结果——它们的顶层
    是 list，不是这份闸管的那种"一份诊断一份报告"的形态。沿用仓库里既有的约定
    （`check_readme_numbers.py` 也只认 `report_2*.json`），别另造一套。
    CI 上只有入库的那 8 份。
    """
    if not root.is_dir():
        return []
    return sorted(root.rglob("report_2*_*.json"))


def missing_keys(docs: list[object], allow: dict) -> list[str]:
    """判据 5：白名单里有、但所有报告里都没出现的键。"""
    seen_top, seen_meta = set(), set()
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        seen_top |= set(doc)
        if isinstance(doc.get("meta"), dict):
            seen_meta |= set(doc["meta"])
    out = []
    out += [f"report_top 登记的 {k!r} 从未出现" for k in allow["report_top"] if k not in seen_top]
    out += [f"report_meta 登记的 {k!r} 从未出现" for k in allow["report_meta"] if k not in seen_meta]
    return out


def detail_keys(dsn: str) -> list[str]:
    """判据 4：库里的 detail 出现过哪些键。只在 --with-db 时调。"""
    import psycopg  # 局部 import：CI 的 gates job 不装依赖，判据 4 在 CI 上不跑

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select distinct k from gov_alert, lateral jsonb_object_keys(detail) k "
            "where detail is not null order by k"
        )
        return [r[0] for r in cur.fetchall()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="出口字段白名单闸")
    ap.add_argument("--allow", type=Path, default=DEFAULT_ALLOW)
    ap.add_argument("--eval-dir", type=Path, default=EVAL_DIR)
    ap.add_argument("--with-db", action="store_true", help="加判据 4（查 gov_alert.detail）")
    ap.add_argument("--strict-missing", action="store_true", help="加判据 5（防死名单）")
    ap.add_argument(
        "--dsn",
        default=runlog.RO_DSN,
    )
    args = ap.parse_args(argv)

    try:
        allow = load_allowlist(args.allow)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[跑不了] 白名单读不到或格式不对：{exc}")
        return 3

    files = report_files(args.eval_dir)
    if not files:
        print(f"[跑不了] {args.eval_dir} 下没有 report_*.json —— 没有样本就证明不了任何事")
        return 3

    docs, problems = [], []
    for fp in files:
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{fp.name} 读不了：{exc}")
            continue
        docs.append(doc)
        problems += scan_report(doc, allow, where=fp.name)

    if args.strict_missing:
        problems += missing_keys(docs, allow)

    if args.with_db:
        try:
            seen = detail_keys(args.dsn)
        except Exception as exc:  # noqa: BLE001 —— 库连不上就退 3，不当绿
            print(f"[跑不了] 判据 4 连不上库：{exc}")
            return 3
        ok = set(allow["alert_detail"])
        for k in seen:
            if k not in ok:
                problems.append(f"gov_alert.detail 出现未登记键 {k!r}")

    if problems:
        print(f"红：{len(problems)} 处（扫了 {len(files)} 份报告）")
        for p in problems[:40]:
            print("  " + p)
        if len(problems) > 40:
            print(f"  …另有 {len(problems) - 40} 处")
        return 1

    print(f"绿：{len(files)} 份报告、{len(docs)} 份解析成功，顶层/meta/值扫描全过")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 判据 1–3 只读 `eval/` 下的报告，判据 4 要客户库（CI 的 gates job 不装驱动，判据 4 跳过）。
# 所以 db-optional + R1：文件那三条在合并门就该拦人。本机实测 2.7 s。
GATE = {
    "label": "对外字段白名单",
    "judges": "report_field:whitelisted",
    "ring": 1,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_egress_fields.ScanReportTest.test_unregistered_top_key",
}
