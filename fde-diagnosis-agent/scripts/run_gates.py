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

# 默认跑 R0/R1/R2：R3 要整批种子或全量 eval，不放进随手一条命令。
DEFAULT_RINGS = "0,1,2"


def _last_line(text: str) -> str:
    for line in reversed([ln.strip() for ln in text.splitlines()]):
        if line:
            return line
    return "(没有输出)"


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
            continue

        start = time.monotonic()
        code, tail = run_one(script)
        spent = time.monotonic() - start
        cost = f"{spent:.1f}s/{budget}s" + (" 超预算" if spent > budget else "")

        if code == 2:
            tag, bucket = "未观测", unobserved
        elif code != 0 and g["severity"] == "warn":
            tag, bucket = "黄(本闸标 warn)", yellow
        elif code != 0:
            tag, bucket = "红  ", red
        else:
            tag, bucket = "OK  ", None
        if spent > budget:
            tag = ("黄 " if bucket is None else tag)
            if bucket is None:
                bucket = yellow

        print(f"  {tag} [{label}] {cost}  {tail[:110]}")
        if bucket is not None:
            bucket.append(label)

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
