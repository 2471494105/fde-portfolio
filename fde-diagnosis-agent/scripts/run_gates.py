"""把静态闸按环跑完：改完代码跑这一条，就不会漏掉哪一道。

为什么需要（2026-12-13，`DOC-186`）
-----------------------------------
之前没有这条命令，闸是靠人记的：`AGENTS.md` §七「提交前」只列了单测 + 三四个脚本，
数据面三道（`check_client_registry` / `check_registry_consistency` /
`check_future_breaks`）**不在里面**。于是「提醒会在下次改代码时被发现」这句话，
成立的前提是「那个人正好跑了提醒那道」——这正是本仓库反复治的病：**靠记得，不靠机器**。

2026-12-13 晚（`DOC-187`）改掉了它的第一个弱点：清单原来写死在 `GATES` 里，
挡得住「脚本不存在」，挡不住「新闸忘了进表」。现在改为扫目录读**门籍**
（`scripts/gate_manifest.py`），闸自己声明跑在哪一环：

- R0 提交前（≤60 s/道，纯文件）→ R1 合并门（≤300 s/道）→ R2 真库契约（≤900 s/道）
  → R3 周期/发布（≤3600 s/道，默认不跑）；
- `deps="db"` 的闸结构上进不了 R0/R1（TAP 资格：hermetic 才进提交前）；
- `severity="warn"` 的闸红了只算黄，不拦人（dbt：warning 不是 error）；
- 每道跑完与自己的 `budget_s` 比一比，超了记黄——预算不是看门狗，是事后的账。

退出码：0 全过 / 1 有红 / 2 有「未观测」（例如没库时认领闸退 2——它不是绿）。
黄不改退出码，但一定打出来。

它**不**替代单测：单测两千多条要几十秒，这道只跑静态闸。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

try:  # 被 tests 以 `scripts.run_gates` 导入
    from scripts import gate_manifest as gm
except ImportError:  # 以脚本方式跑：sys.path 上是 scripts/ 自己
    import gate_manifest as gm  # type: ignore[no-redef]

EXIT_OK, EXIT_RED, EXIT_UNOBSERVED = 0, 1, 2
# 第四种退出码：**拒跑**（本节明确拒绝给结论，如「基准变了」「未登记」）。依据
# `scripts/check_schema.py` 头部那张表（0 全过 / 1 有红 / 2 没测成 / 3 有节拒跑）与
# `AGENTS.md` §「聚合仍会因 device_station 拒跑返回 3，无结论不等于通过」。
# 2026-12-13 分类批 1 才接上：此前 runner 把 3 当红，而它既不是红也不是红之外的小事——
# 它是「没下结论」，按 `DOC-185` 与退 2 同桶（未观测），但不许记绿。
EXIT_REFUSED = 3

# 默认跑 R0/R1/R2：R3 要整批种子或全量 eval，不放进随手一条命令。
DEFAULT_RINGS = "0,1,2"


def _last_line(text: str) -> str:
    for line in reversed([ln.strip() for ln in text.splitlines()]):
        if line:
            return line
    return "(没有输出)"


# 闸的结果 → `gov_check_run.status` 的五态。依据 `data/schema_gov_check_run.sql` 的口径：
# ok / warn / fail / error / skipped。`skipped` 是「跑了但一条结论都没下」——没库时的退 2
# 属于这一类，不能记成 ok（DataHub / Soda 都不把「没判」写成成功）。
_LEDGER_STATUS = {
    "ok": "ok",
    "over_budget": "warn",
    "warn": "warn",
    "fail": "fail",
    "unobserved": "skipped",
}


def ledger_row(gate: dict, outcome: str, elapsed_ms: int, tail: str) -> dict:
    """把一次闸的结果翻成 `gov_check_run` 的一行（P2，2026-12-13）。

    为什么不新开一张表、也不给 `gate_states.json` 加 `seen_ok`：这张台账**已经存在**，
    仓库里 18 个脚本在写它。再开一张，就是同一件事记两本账——那正是本仓库反复治的病
    （见 `check_registry_consistency.py`）。环与预算放进 `details`：DDL 的 `details` 是 JSONB，
    装得下，不必加列（加列要同时改 SQL、`runlog.STATUSES` 的对照测试与老行回填）。

    `check_id` 用 `gate_<脚本名>`：稳定、可 grep、不与已有的 `alert_sweep` / `data_health`
    这类业务判据撞名。改闸文件名 = 换一个新 id，历史断在这里——所以文件名不要随手改。
    """
    status = _LEDGER_STATUS[outcome]
    return {
        "check_id": f"gate_{Path(gate['path']).stem}",
        "status": status,
        "red_count": 1 if status == "fail" else 0,
        "yellow_count": 1 if status == "warn" else 0,
        "duration_ms": int(elapsed_ms),
        "dataset": f"gates/ring{gate['ring']}",
        "details": {
            "label": gate["label"],
            "ring": gate["ring"],
            "judges": gate.get("judges"),
            "budget_s": gate["budget_s"],
            "over_budget": outcome == "over_budget",
            "severity": gate["severity"],
            "promotion": gate["promotion"],
            "tail": tail[:300],
        },
    }


def write_ledger(records: list[dict], dsn: str | None = None) -> int:
    """逐行写台账，返回写成功行数。连不上库会抛——由调用方决定怎么露头。"""
    # 以脚本方式跑时 sys.path[0] 是 scripts/，`app` 包在仓库根，必须先补根——
    # 否则这条分支只在「被 import」时能用，亲手跑 `--ledger` 反而失败。
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.ds import runlog

    for r in records:
        runlog.record(**r, dsn=dsn or runlog.WRITE_DSN)
    return len(records)


def run_one(script: str, timeout: int = 3600) -> tuple[int, str]:
    p = subprocess.run(
        [PY, "-X", "utf8", str(ROOT / script)],
        cwd=str(ROOT),
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return p.returncode, _last_line(p.stdout + "\n" + p.stderr)


def _parse_rings(text: str) -> set[int]:
    rings: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise SystemExit(f"--ring 只收数字，收到 {part!r}")
        rings.add(int(part))
    if not rings:
        raise SystemExit("--ring 不能为空")
    return rings


def select(argv: list[str] | None = None) -> tuple[list[dict], dict]:
    ap = argparse.ArgumentParser(description="按环跑静态闸（门籍在每道闸自己的文件里）")
    ap.add_argument("--ring", default=DEFAULT_RINGS,
                    help=f"跑哪几环，逗号分隔（默认 {DEFAULT_RINGS}；R3 单独跑）")
    ap.add_argument("--skip-db", action="store_true",
                    help="跳过 deps=db 的闸（记未观测，不记绿）")
    ap.add_argument("--only", help="只跑标签里含这几个字的闸（子串匹配）")
    ap.add_argument("--ledger", action="store_true",
                    help="把每道闸的结果写进 gov_check_run（连不上库只报黄，不改退出码）")
    args = ap.parse_args(argv)
    rings = _parse_rings(args.ring)

    gates, unclassified = gm.load()
    picked = [g for g in gates
              if g["ring"] in rings and (not args.only or args.only in g["label"])]
    return picked, {"args": args, "unclassified": unclassified, "all_gates": gates}


def main(argv: list[str] | None = None) -> int:
    picked, ctx = select(argv)
    args = ctx["args"]

    print("静态闸（门籍在各闸文件里，runner 扫目录；见 DOC-187）")
    red: list[str] = []
    yellow: list[str] = []
    unobserved: list[str] = []
    records: list[dict] = []
    batch_start = time.monotonic()
    current_ring = None

    for g in picked:
        ring = g["ring"]
        if ring != current_ring:
            current_ring = ring
            info = gm.RINGS[ring]
            print(f"\nR{ring} {info['name']}（≤{info['budget_s']} s/道，依据：{info['basis']}）")

        label, script = g["label"], g["path"]
        budget = g["budget_s"]
        if args.skip_db and g["deps"] == "db":
            print(f"  跳   [{label}] {script}  --skip-db（未观测，不记绿）")
            unobserved.append(label)
            if args.ledger:
                records.append(ledger_row(g, "unobserved", 0, "--skip-db 跳过，没有跑"))
            continue

        start = time.monotonic()
        code, tail = run_one(script)
        spent = time.monotonic() - start
        over = spent > budget
        cost = f"{spent:.1f}s/{budget}s" + (" 超预算" if over else "")

        if code == EXIT_UNOBSERVED:
            outcome, tag, bucket = "unobserved", "未观测", unobserved
        elif code == EXIT_REFUSED:
            outcome, tag, bucket = "unobserved", "拒跑", unobserved
        elif code != 0 and g["severity"] == "warn":
            outcome, tag, bucket = "warn", "黄(本闸标 warn)", yellow
        elif code != 0:
            outcome, tag, bucket = "fail", "红  ", red
        else:
            outcome, tag, bucket = "ok", "OK  ", None
        if over and outcome == "ok":
            outcome, tag, bucket = "over_budget", "黄(超预算)", yellow

        print(f"  {tag} [{label}] {cost}  {tail[:110]}")
        if bucket is not None:
            bucket.append(label)
        if args.ledger:
            records.append(ledger_row(g, outcome, int(spent * 1000), tail))

    total = time.monotonic() - batch_start
    print()
    print(f"合计 {len(picked)} 道：红 {len(red)} / 黄 {len(yellow)} / 未观测 {len(unobserved)}，"
          f"用时 {total:.1f} s（整批上限 {gm.BATCH_BUDGET_S} s，AWS OPS05-BP02）")
    if total > gm.BATCH_BUDGET_S:
        print(f"  整批超预算 {total - gm.BATCH_BUDGET_S:.1f} s——该把慢闸往 R1/R2 挪，"
              "不是把上限调大。")

    unclassified = ctx["unclassified"]
    if unclassified:
        base = gm.baseline()
        print(f"未分类 {len(unclassified)} 道（基线 {len(base)}）——"
              f"见 {gm.BASELINE_PATH.relative_to(ROOT).as_posix()}，分类一批删一行。")

    if args.ledger:
        # 台账是附加证据，不是判据：写不进去不改退出码，但必须露头——否则「看着有账、
        # 其实一行没写」会让人以为某道闸 30 天没红过，而真相是这 30 天没记账。
        try:
            n = write_ledger(records)
            print(f"台账：往 gov_check_run 写了 {n} 行（环与预算在 details，没有加列）")
        except Exception as e:  # noqa: BLE001 - 连库失败原因很多，一律当黄报出来
            print(f"  [黄] 台账没写进去（{type(e).__name__}: {e}）——退出码不受影响，"
                  "但「哪道闸多久没红」这批是空的")

    if red:
        print(f"有红 {len(red)} 道：{'、'.join(red)}——修完再提交。")
        return EXIT_RED
    if unobserved:
        print(f"有未观测 {len(unobserved)} 道：{'、'.join(unobserved)}——不算绿，见 DOC-185。")
        return EXIT_UNOBSERVED
    print("全过。")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
