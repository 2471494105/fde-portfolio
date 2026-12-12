#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 gov.field_registry 导出成与 client_a_devices.json 同构的 JSON。

为什么要同构：判据（source_schema.load / diff / breaking）只认那一种形状。
登记册的存法是我们的自由，交付给判据的形状不是。

为什么加了 `--check`（2026-12-12，F-66 同批）：这个脚本默认会改写
`fde-diagnosis-agent/data/mapping/source_schema/*.json`——也就是判据读的那一份。
改结构前后连着跑，它悄悄把「我们改了、判据没改」变成「两边一起改」，现象就看不出来了。
`--check` 只回结论（有差异退 1），让「会改成什么」先被人看见；默认仍然写，因为
`inject_faults.py` / `verify_change_flow.py` 都靠它重建快照，改默认会让它们安静地拿到旧快照。

依据：Terraform `apply` 文档——不带保存的 plan 时会先 plan 再要审批；
`-input=false` 拿不到审批时按「不想 apply」处理并失败（fail closed）。
这里取两条：变更前先可读；非交互（`--check`）只回结论不落盘。
失效条件：`--check` 比的是「当前 out/ 里那份」，不是「判据刚才读的那份」；
两边目录被手工改过时它会报差异，那是事实不是 bug。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date
from pathlib import Path

AGENT_REGISTRY = Path(__file__).resolve().parents[2] / "fde-diagnosis-agent" / "data" / "mapping" / "source_schema"

import psycopg
from psycopg.rows import dict_row

CLIENT = "client_mes"
LABELS = {
    "md_device": "设备台账",
    "biz_defect_record": "缺陷记录",
    "biz_work_order": "维修工单",
}
# 口令不在代码里（B-4 后续）：见 mock-mes/dsn.py
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dsn as _dsn  # noqa: E402
DEFAULT_DSN = _dsn.dsn("qms")

SQL = """
select column_name, ordinal, data_type, is_nullable, is_key,
       unit, domain_kind, domain_spec, note
from gov.field_registry
where client = %s and table_name = %s and is_active
order by ordinal
"""


def domain_of(kind: str, spec: dict, unit: str | None, note: str | None) -> dict:
    d: dict = {}
    if kind == "range":
        d["range"] = [spec.get("min"), spec.get("max")]
    elif kind == "format":
        if spec.get("format") is not None:
            d["format"] = spec["format"]
        if spec.get("regex") is not None:
            d["regex"] = spec["regex"]
    elif kind == "enum":
        d["enum"] = spec.get("values")
    else:
        d[kind] = True
    if spec.get("severity"):
        d["severity"] = spec["severity"]
    if unit:
        d["unit"] = unit
    if note:
        d["note"] = note
    return d


def build(rows: list[dict], table: str) -> dict:
    keys = [r["column_name"] for r in rows if r["is_key"]]
    domains: dict[str, dict] = {}
    for r in rows:
        if not r["domain_kind"]:
            continue
        domains[r["column_name"]] = domain_of(
            r["domain_kind"], dict(r["domain_spec"] or {}), r["unit"], r["note"]
        )
    return {
        "client": CLIENT,
        "table": table,
        "label": LABELS.get(table, table),
        "observed_via": "db_metadata",
        "observed_at": date.today().isoformat(),
        "source_path": "postgresql://localhost:5432/fde_client (public.%s)" % table,
        "key_columns": keys,
        "renames": {},
        # 登记要给判据的不只是列名：类型和必填是 information_schema 本来就给得出的，
        # 只写名字等于把这两维主动退化成"未观测"——S1 会一直报"类型未观测 8 列"，
        # 而真正改成 text->integer 的那一天，它也只会继续报"未观测"。
        "columns": [
            {"name": r["column_name"],
             "type": r["data_type"],
             "required": (not bool(r["is_nullable"])) if r["is_nullable"] is not None else None}
            for r in rows
        ],
        "limits": (
            "库元数据给出类型与必填（is_nullable），列集合可信、空列也可见；"
            "值域取 gov.field_registry 的 domain 声明，未声明的不参与判定。"
        ),
        "domains": domains,
    }


def _col_delta(old_text: str, columns: list[dict]) -> str:
    """相对现有快照的列差；没有旧文件就写「首份」。

    为什么要报这个：`build()` 现在给 type/required，列集合的增减是最该被看见的一件事。
    只打印「N 列」看不出加了哪一列——那正是 `DOC-53` 里 S1 恒报「未观测」的原因。
    """
    if not old_text.strip():
        return "首份"
    try:
        old = json.loads(old_text)
    except ValueError:
        return "旧文件读不成 JSON"
    before = [c.get("name") for c in old.get("columns") or []]
    after = [c["name"] for c in columns]
    added = [c for c in after if c not in before]
    removed = [c for c in before if c not in after]
    if not added and not removed and before == after:
        return "列集合未变"
    bits = []
    if added:
        bits.append("+" + ",".join(added))
    if removed:
        bits.append("-" + ",".join(removed))
    return " ".join(bits) or "顺序变了"


def _merge_keep(new, old, path: str = "") -> list[str]:
    """深度保留「`build()` 不产出、但文件里已有」的段，返回保留下来的路径清单。

    为什么要这一步（2026-12-12 实测，不是推理）：`missing_encoding`（S5 那批手写的
    「缺失 / 不可算」字节形态）和 `domains.<列>.temporal_role`（时间锚都靠它）都只活在
    **判据读的那份** `fde-diagnosis-agent/data/mapping/source_schema/*.json` 里，
    `build()` 一个都不产。以前这个脚本一跑：先重写 `out/registry`，再把那份 `copy2`
    盖到 `source_schema` —— **手写段整段消失，而终端只印「8 列」，列数没变**。
    库连得上反而把登记擦干净，这是「能跑」和「兼容」之间最典型的一条缝。

    为什么不是白名单：白名单要人维护，漏一个又是一次静默丢失；这里按「旧有新无」兜底，
    删键必须有人显式动手。
    失效条件：旧文件里出现「该删的键」时，它会一直留着重写不掉——先手工删，再跑。
    """
    kept = []
    if isinstance(new, dict) and isinstance(old, dict):
        for k, v in old.items():
            if k == "observed_at":
                continue
            if k not in new:
                new[k] = v
                kept.append(path + k)
            else:
                kept += _merge_keep(new[k], v, f"{path}{k}.")
    elif isinstance(new, list) and isinstance(old, list):
        by_name = {i.get("name"): i for i in old if isinstance(i, dict) and "name" in i}
        for item in new:
            if isinstance(item, dict) and item.get("name") in by_name:
                kept += _merge_keep(item, by_name[item["name"]], f"{path}{item['name']}.")
    return kept


def _reorder(new, old):
    """按旧文件的键序重排：合并只是「不缺东西」，顺序还得跟原稿一致。

    为什么较真：`missing_encoding` 追加到末尾，diff 会变成「整段搬走再搬回」，
    看的人以为字段没了——一条只会吓人、不会帮人的 diff 也是债。JSON 的键序虽无语义，
    但这份文件是给人读、给 diff 审的。
    """
    if isinstance(new, dict) and isinstance(old, dict):
        out = {}
        for k in old:
            if k in new:
                out[k] = _reorder(new[k], old[k])
        for k, v in new.items():
            if k not in out:
                out[k] = v
        return out
    if isinstance(new, list) and isinstance(old, list):
        by_name = {i.get("name"): i for i in old if isinstance(i, dict) and "name" in i}
        return [_reorder(i, by_name[i["name"]]) if isinstance(i, dict) and i.get("name") in by_name else i
                for i in new]
    return new


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    ap.add_argument("--tables", nargs="*", default=list(LABELS))
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "out" / "registry"))
    ap.add_argument("--sync-to", default=str(AGENT_REGISTRY),
                    help="顺手同步给判据读的那份副本；传空串则不复制")
    ap.add_argument("--check", action="store_true",
                    help="只比不写：打印会改成什么，有差异退 1，全一致退 0（给 CI / 动手前用）")
    args = ap.parse_args()

    # 为什么默认仍写：这个脚本的名字就是「导出」，两个调用方（inject_faults / verify_change_flow）
    # 都靠它重建快照——把默认改成不写，它们会安静地拿到旧快照，那才是更坏的一种绿。
    # 所以改的是「写之前看得见」和「可以只问不写」，不是改它的语义。
    out_dir = Path(args.out)
    if not args.check:
        out_dir.mkdir(parents=True, exist_ok=True)
    changed, same = [], []
    with psycopg.connect(args.dsn, row_factory=dict_row) as conn:
        for table in args.tables:
            rows = conn.execute(SQL, (CLIENT, table)).fetchall()
            if not rows:
                print(f"[skip] {CLIENT}.{table} 登记册里没有行", file=sys.stderr)
                continue
            payload = build(rows, table)
            path = out_dir / f"{CLIENT}_{table}.json"
            # 基准取「判据读的那份」优先：手写段（missing_encoding / temporal_role）只在
            # source_schema 里，拿 out/registry 当基准等于拿一份已被擦过的稿子做对照。
            dest_path = Path(args.sync_to) / path.name if args.sync_to else None
            ref = dest_path if (dest_path and dest_path.is_file()) else path
            old = ref.read_text(encoding="utf-8") if ref.is_file() else ""
            kept = []
            if old.strip():
                try:
                    old_doc = json.loads(old)
                    kept = _merge_keep(payload, old_doc)
                    payload = _reorder(payload, old_doc)
                except ValueError:
                    print(f"[warn] {table}: {ref.name} 读不成 JSON，按新文件写（手写段会丢）", file=sys.stderr)
            text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            if kept:
                print(f"[keep] {table}: 保留手写段 {len(kept)} 处（{', '.join(kept[:4])}{' …' if len(kept) > 4 else ''}）")
            delta = _col_delta(old, payload["columns"])
            if old == text:
                same.append((table, len(payload["columns"]), path))
                print(f"[same] {table}: {len(payload['columns'])} 列 · 内容未变 -> {path}")
                continue
            print(f"[plan] {table}: {len(payload['columns'])} 列 · 列差 {delta} -> {path}")
            changed.append((table, len(payload["columns"]), path))
            if not args.check:
                path.write_text(text, encoding="utf-8")

    for table, ncol, path in changed:
        print(f"[{'would-write' if args.check else 'ok'}] {table}: {ncol} 列 -> {path}")
    if args.check:
        print(f"[check] 待写 {len(changed)} 份 · 未变 {len(same)} 份"
              + ("（有差异：换数据形态前先看清这几列）" if changed else "（与库一致）"))
        return 1 if changed else (0 if same else 2)

    # 判据读的是 agent 目录下那份副本。只写自己目录、不同步，副本就会一直停在旧版本，
    # 于是"登记册改了、判据还红"—— 这种不一致不是判据的错，是导出这一步漏了。
    if args.sync_to:
        dest = Path(args.sync_to)
        if dest.exists():
            for _, _, path in changed:
                shutil.copy2(path, dest / path.name)
            print(f"[sync] {len(changed)} 份 -> {dest}" + ("" if changed else "（没有要同步的）"))
        else:
            print(f"[warn] 目标目录不存在，跳过同步：{dest}", file=sys.stderr)
    return 0 if (changed or same) else 2

if __name__ == "__main__":
    import sys

    raise SystemExit(main())