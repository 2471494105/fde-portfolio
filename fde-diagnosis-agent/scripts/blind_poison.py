#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""盲投：随机埋 N 处改动，埋的时候不告诉你埋了什么。

为什么这么做
------------
库里的故障注入（mock-mes/scripts/inject_faults.py）全部是「先想好毒，再写解法」：
f1/f2/f3 的 docstring 直接写着该由哪条判据接住。那测的是「已知异常能不能被处理」。
这里测另一件事：**一次改动落进库里，判据面能不能自己发现它**。

盲的实现
--------
池子 12 条，随机抽 3 条，`--plant` 时只打印承诺 hash，不打印明细。
答案写在 .blind/answer.json（先落盘、再改库，崩在半路也能 revert）。
跑完判据再 `--reveal`，才看得到这次抽到了哪三条。
「埋的人也不知道这次抽到哪三条」——随机种子不复现，这是这段脚本唯一的纪律。

池子两类（reval 时标出来）
--------------------------
should_catch：改完就破坏了某条明确规则（值域/时间/符号/阈值），判据应当抓到。
legal_change：改完仍然合法，只是语义可疑（型号换了、寿命改了、正文与参数不符）。
              判据**不该**抓——抓了就是误报。所以这一半测的是噪声，不是覆盖。

每条 apply 之后立刻回读断言「值确实变了」：埋了没生效会被误读成「判据没抓到」，
那是这个实验最容易得出的假结论。

用法：
    python -X utf8 scripts/blind_poison.py --plant 3
    python -X utf8 scripts/check_schema.py          # 前后各跑一次，对比
    python -X utf8 scripts/blind_poison.py --reveal
    python -X utf8 scripts/blind_poison.py --revert
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = Path(os.environ.get("BLIND_DIR", str(ROOT / ".blind")))
STATE = STATE_DIR / "answer.json"
DSN = os.environ.get(
    "FDE_RAG_DSN", admin(db="fde_rag")
)

# 池子。pk_val 是固定对象，不随机——随机的是「这次抽哪几条」。
POOL = [
    dict(id="P01", kind="should_catch", table="devices", pk_col="device_id",
         pk_val="CX-101", col="station", new="1-1号工位",
         why="设备档案工位区间收窄，日志里的 2/3 号工位落到区间外"),
    dict(id="P02", kind="legal_change", table="devices", pk_col="device_id",
         pk_val="CX-103", col="maintenance_cycle_days", new=0,
         why="保养周期改成 0 天：类型合法，业务上不可能"),
    dict(id="P03", kind="should_catch", table="defect_logs", pk_col="id",
         pk_val=1, col="ts", new="2027-06-01 08:00:00",
         why="日志时间推到未来一年半"),
    dict(id="P04", kind="should_catch", table="calibrations", pk_col="id",
         pk_val=1, col="drift_px", new=-0.679,
         why="像素漂移取反：与毫米漂移不再同号"),
    dict(id="P05", kind="should_catch", table="light_usage", pk_col="device_id",
         pk_val="CX-101", col="cumulative_hours", new=86200,
         why="累计时长 ×10，超过标称寿命 3 倍"),
    dict(id="P06", kind="should_catch", table="defect_logs", pk_col="id",
         pk_val=2, col="batch", new="A",
         why="批次号只剩 1 个字符"),
    dict(id="P07", kind="should_catch", table="defect_logs", pk_col="id",
         pk_val=3, col="confidence", new=1.5,
         why="置信度 1.5，超出 [0,1]"),
    dict(id="P08", kind="should_catch", table="defect_logs", pk_col="id",
         pk_val=4, col="verdict", new="PASS",
         why="verdict 写成 PASS：库里 CHECK 只认 OK/NG，看 DB 拦不拦"),
    dict(id="P09", kind="legal_change", table="devices", pk_col="device_id",
         pk_val="CX-105", col="camera_model", new="In-Sight 2801",
         why="相机型号换成库里另一个真实存在的型号：合法，但与说明书对不上"),
    dict(id="P10", kind="legal_change", table="light_usage", pk_col="device_id",
         pk_val="CX-105", col="rated_life_hours", new=6000,
         why="标称寿命 8000→6000：合法，累计 3960 仍在 3 倍内"),
    dict(id="P11", kind="legal_change", table="defect_logs", pk_col="id",
         pk_val=4, col="defect_type", new="尺寸超差",
         why="缺陷类型换成另一个合法类别：与原记录的置信度/工位不一定自洽"),
    dict(id="P12", kind="legal_change", table="device_manual_chunks", pk_col="chunk_uid",
         pk_val="dm-000", col="content", old_sub="设定为 80", new_sub="设定为 120",
         why="正文写 120、params 仍是 80：两份事实在同一段里打架"),
]


def connect():
    return psycopg.connect(DSN, row_factory=dict_row)


def read_val(cur, it):
    cur.execute(
        f'SELECT {it["col"]} AS v FROM {it["table"]} WHERE {it["pk_col"]} = %s',
        (it["pk_val"],),
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(
            f'{it["id"]}: 找不到 {it["table"]}.{it["pk_col"]}={it["pk_val"]}'
        )
    return row["v"]


def target_value(it, old):
    if "new" in it:
        return it["new"]
    before, after = it["old_sub"], it["new_sub"]
    if before not in old:
        raise RuntimeError(f'{it["id"]}: 正文里找不到要替换的片段 {before!r}')
    return old.replace(before, after)


def apply_item(conn, it):
    """返回 (old, new, status)。DB 约束拦住时 status=db_rejected。"""
    with conn.cursor() as cur:
        old = read_val(cur, it)
        new = target_value(it, old)
        if new == old:
            raise RuntimeError(f'{it["id"]}: 目标值与旧值相同，改了等于没改')
        try:
            cur.execute(
                f'UPDATE {it["table"]} SET {it["col"]} = %s WHERE {it["pk_col"]} = %s',
                (new, it["pk_val"]),
            )
        except psycopg.errors.CheckViolation:
            conn.rollback()
            return old, new, "db_rejected"
        conn.commit()
    with conn.cursor() as cur:
        now = read_val(cur, it)
    if str(now) != str(new):
        raise RuntimeError(f'{it["id"]}: 改完回读是 {now!r}，不是 {new!r}')
    return old, new, "applied"


def revert_item(conn, it):
    with conn.cursor() as cur:
        cur.execute(
            f'UPDATE {it["table"]} SET {it["col"]} = %s WHERE {it["pk_col"]} = %s',
            (it["old"], it["pk_val"]),
        )
        conn.commit()
    with conn.cursor() as cur:
        now = read_val(cur, it)
    if str(now) != str(it["old"]):
        raise RuntimeError(f'{it["id"]}: 还原失败，库里是 {now!r}，应为 {it["old"]!r}')


def cmd_plant(n: int) -> int:
    if STATE.exists():
        data = json.loads(STATE.read_text(encoding="utf-8"))
        if not data.get("reverted"):
            print(f"已有未还原的盲投：{STATE}。先 --revert 再埋新的。")
            return 2

    picks = secrets.SystemRandom().sample(POOL, n)
    nonce = secrets.token_hex(8)
    payload = {"nonce": nonce, "items": [], "reverted": False}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # 先落盘骨架，再动库：崩在半路也知道本来要改哪几条
    STATE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    with connect() as conn:
        for it in picks:
            old, new, status = apply_item(conn, it)
            payload["items"].append(
                dict(id=it["id"], kind=it["kind"], table=it["table"],
                     pk_col=it["pk_col"], pk_val=it["pk_val"], col=it["col"],
                     old=str(old), new=str(new), status=status, why=it["why"])
            )
            STATE.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    body = json.dumps(payload["items"], ensure_ascii=False, sort_keys=True)
    commit = hashlib.sha256((nonce + body).encode("utf-8")).hexdigest()[:12]
    applied = sum(1 for x in payload["items"] if x["status"] == "applied")
    rejected = len(payload["items"]) - applied
    print(f"已埋 {len(payload['items'])} 处（生效 {applied}，被 DB 拦住 {rejected}）")
    print(f"commit = {commit}")
    print(f"明细在 {STATE} —— 现在去跑判据，跑完再 --reveal。")


def cmd_reveal() -> int:
    if not STATE.exists():
        print("没有待揭晓的盲投。")
        return 2
    data = json.loads(STATE.read_text(encoding="utf-8"))
    print(f"nonce = {data['nonce']}")
    for it in data["items"]:
        mark = "【应抓】" if it["kind"] == "should_catch" else "【合法·不该抓】"
        print(f"\n{it['id']} {mark} {it['status']}")
        print(f"  {it['table']}.{it['col']} @ {it['pk_col']}={it['pk_val']}")
        print(f"  {it['old']!r} → {it['new']!r}")
        print(f"  为什么可疑：{it['why']}")


def cmd_revert() -> int:
    if not STATE.exists():
        print("没有需要还原的盲投。")
        return 2
    data = json.loads(STATE.read_text(encoding="utf-8"))
    if data.get("reverted"):
        print("已经还原过了，不再重复写。")
        return 0
    with connect() as conn:
        for it in data["items"]:
            if it["status"] != "applied":
                continue
            revert_item(conn, it)
    data["reverted"] = True
    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已还原 {sum(1 for x in data['items'] if x['status'] == 'applied')} 处。")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plant", type=int, metavar="N", help="随机埋 N 处并落盘答案")
    ap.add_argument("--reveal", action="store_true", help="揭晓这次埋了什么")
    ap.add_argument("--revert", action="store_true", help="按答案还原")
    args = ap.parse_args()
    if args.plant:
        return cmd_plant(args.plant)
    if args.reveal:
        return cmd_reveal()
    if args.revert:
        return cmd_revert()
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
