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
- 每道跑完与自己的 `budget_s` 比一比，超了记黄——预算不是看门狗，是事后的账；
- 每道跑完比一次源码快照（`app/` `eval/` `scripts/` `tests/` 下 `.py` 的 mtime 与大小）：
  **跑出一道新改动过的源码就判红**。变异类闸（`criteria_mutants` / `prove_gates`）的办法是
  「改源码→跑→改回」，中途被杀就把变异体留在盘上，2026-12-13 连踩两次（`cite_rule.py`、
  `trials.py`）。用快照不用 `git status`：后者在 Windows 上 0.5 s/次，比闸本身还贵。

退出码：0 全过 / 1 有红 / 2 有「未观测」（例如没库时认领闸退 2——它不是绿）。
黄不改退出码，但一定打出来。

它**不**替代单测：单测两千多条要几十秒，这道只跑静态闸。
"""

from __future__ import annotations

import argparse
import json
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


def known_reds(red: list[str] | None = None) -> str:
    """把本轮的红按登记表分成「登记过的」与「新信号」，**只解释、不判定**。

    为什么只解释：红的归属只能有一处判（`DOC-184`：到期日不是判据）。runner 若拿五态去
    改退出码，同一个红就被判了两次；两次判据一旦漂移，「这个红算不算数」就没人说得清。
    S2 的「R2 只在未登记红时非零」正是这条禁止的写法，所以只收 API、不动退码。

    分组本身交给 `gate_states.split_reds`（登记资格：状态合法 + 有 why + fixable 没过期），
    这里不重写一遍——否则「什么样的登记算数」又会有第二个实现。

    读不到表就不解释（返回空串）：这是一句注释，不该有把跑闸带崩的能力。
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from app.ds import gate_states
        registry = gate_states.load()
    except Exception:                    # noqa: BLE001 - 文件没了 / JSON 坏了 / 导入失败
        return ""
    if not (registry.get("states") or {}):
        return ""
    if not red:
        groups: dict[str, list[str]] = {}
        for name, item in registry["states"].items():
            groups.setdefault(item.get("state", "?"), []).append(name)
        parts = [f"{st} {len(names)} 道：{'、'.join(names)}" for st, names in sorted(groups.items())]
        return ("登记过的已知红（data/mapping/gate_states.json，"
                "只解释、不改退出码）：" + "；".join(parts) + "。不在这份名单上的红才是新信号。")
    known, new = gate_states.split_reds(list(red), registry)
    if not known and not new:
        return ""
    line = f"本轮 {len(red)} 道红里：登记过 {len(known)} 道"
    if known:
        line += f"（{'、'.join(known)}）"
    line += f"；新信号 {len(new)} 道"
    if new:
        line += f"（{'、'.join(new)}）——这些才要当场修"
    return line + "。登记过的不改退出码，口径见 DOC-184。"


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


def _py_state() -> dict[str, tuple[int, int]] | None:
    """源码快照：`相对路径 → (mtime_ns, 字节数)`。拿不到就返回 None（不装作核对过）。

    为什么只盯源码（`app/` `eval/` 下的 `.py`），不看别的：
    - 变异类闸（`criteria_mutants`、`prove_gates`）的办法是「改一行源码 → 跑测试 → 改回来」，
      中途被杀就把变异体留在盘上。2026-12-13 连踩两次：`app/graph/cite_rule.py` 少了一行
      `+ _FLOAT_EPS`、`eval/trials.py` 的 `scope_bad` 被换成 `[]`——两次都不是人写的代码，
      两次都先让单测/闸报红，人再去查自己根本没改过的文件。
    - 有些闸**按设计**会改非 `.py` 产物（`eval/facts_ledger.json` 每次追加一行、
      `eval/data_health.json` 刷新时间戳）。把它们算残留，这道核对就成了狼来了。
    - 为什么不用 `git status`：那要扫全工作区，Windows 上实测 0.4–0.5 s/次；这份快照
      337 个文件要 0.15 s，所以更不能每道闸比两次——只在 `mutates` 闸前后各比一次，
      另外用**整批首尾**各一次兜底（成本约 0.3 s/批）。
      代价写在局限里：只看 mtime 与大小，改了内容又把 mtime 改回去的看不见（变异不会这么干）；
      `scripts/` 与 `tests/` 不在快照范围里（变异判据的对象是 `app/` 与 `eval/`）。

    依据：TAP 资格里「测试不得留下副作用」与 Google SWE ch.14 对 hermetic 的要求——
    跑完的仓库必须还是跑之前那个仓库。
    """
    dirs = ("app", "eval")
    state: dict[str, tuple[int, int]] = {}
    try:
        for top in dirs:
            base = ROOT / top
            if not base.is_dir():
                continue
            for root, subdirs, files in os.walk(base):
                subdirs[:] = [d for d in subdirs if d != "__pycache__"]
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = Path(root) / name
                    try:
                        st = path.stat()
                    except OSError:  # 跑到一半被删/改名，不算快照失败
                        continue
                    state[path.relative_to(ROOT).as_posix()] = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    return state


def residue(before: dict | None, after: dict | None) -> list[str]:
    """跑一道闸前后比一比，返回**新出现或被改动**的源码。任一侧拿不到就返回空表（不判）。"""
    if before is None or after is None:
        return []
    return sorted(p for p, sig in after.items() if before.get(p) != sig)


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
    # 整批首尾各一张源码快照（0.15 s/张）：兜住「声明了也还原失败」和「没声明就改了源码」。
    # 每道闸前后都拍一遍会多花十几秒——比闸本身还贵，所以只在 `mutates` 闸前后各拍一次。
    batch_src = _py_state()
    if batch_src is None:
        print("  [黄] 这次没核对工作区（源码快照拿不到）——"
              "「跑完没残留」这句话今天不成立，别把它当成核对过")
    residue_seen: set[str] = set()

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
        # 会改源码的闸（门籍 `mutates: true`）前后各拍一张；其它闸靠整批首尾兜底。
        gate_src = _py_state() if g.get("mutates") else None
        code, tail = run_one(script)
        spent = time.monotonic() - start
        left = residue(gate_src, _py_state() if gate_src is not None else None)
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

        # 残留压过退出码：0 也可能是「绿了，但仓库被改了」。这一条比红更该拦人——
        # 红了只是判据不同意，残留是判据把仓库改坏了。
        if left:
            residue_seen.update(left)
            outcome, tag, bucket = "fail", "红(残留)", red
            tail = (f"跑完留下改动（闸没还原）：{'、'.join(left[:4])}"
                    + (f" 等 {len(left)} 个文件" if len(left) > 4 else ""))

        print(f"  {tag} [{label}] {cost}  {tail[:110]}")
        # 一道闸只进一个桶：残留会把原本记在黄桶里的闸改判红桶，标签不能两份都留。
        if bucket is not None:
            for b in (red, yellow, unobserved):
                if label in b and b is not bucket:
                    b.remove(label)
            bucket.append(label)
        if args.ledger:
            records.append(ledger_row(g, outcome, int(spent * 1000), tail))

    total = time.monotonic() - batch_start
    # 整批兜底：哪道闸改了源码却没有声明 `mutates`，或者一遍跑闸被 Ctrl-C 打断，
    # 都在这里露头。已经算在某道闸头上（`residue_seen`）的不重复报。
    batch_left = [p for p in residue(batch_src, _py_state()) if p not in residue_seen]
    batch_red = bool(batch_left)
    if batch_left:
        print(f"  [红] 这批跑完源码被改动：{'、'.join(batch_left[:4])}"
              + (f" 等 {len(batch_left)} 个文件" if len(batch_left) > 4 else "")
              + "——是某道闸改了源码却没标 `mutates`，还是中途被打断了？"
                "先 `git status` 看一眼，别把变异体当自己的改动提交。")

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

    if red or batch_red:
        if red:
            print(f"有红 {len(red)} 道：{'、'.join(red)}——修完再提交。")
            note = known_reds(red)
            if note:
                print(f"  {note}")
        if batch_red:
            print("另有整批口径的源码改动（见上）——同样不许提交。")
        return EXIT_RED
    if unobserved:
        print(f"有未观测 {len(unobserved)} 道：{'、'.join(unobserved)}——不算绿，见 DOC-185。")
        return EXIT_UNOBSERVED
    print("全过。")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
