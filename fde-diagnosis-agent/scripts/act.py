# -*- coding: utf-8 -*-
"""破坏性动作的唯一入口（AGENTS 十九 · S3）。

为什么要有这个文件
------------------
S2 让「我这一轮被授予了什么」有地方可查（`ops/permissions.json` + `check_permissions.judge`），
但**没有一条执行路径去问它**——判据存在，拦截不存在。这个文件就是那条路径：
不可逆动作只有从这里出去，而这里第一步是问读数，第二步才是动手。

判据（复用 `check_permissions.judge`，不复制第二份规则）
------------------------------------------------------
    deny    → 不执行，退 1
    unknown → 不执行，退 3（读不懂的读数和没有读数是一回事）
    ask     → 要人给的确认令牌（`--confirm-token` 或 env `FDE_CONFIRM`），没有就不执行，退 2
    allow   → 执行（默认 dry-run；`--apply` 才真动）

退出码
------
    0 执行了 / 已判定并将执行（dry-run）
    1 拒（含请求本身不合法：target 不在仓库内、目标不存在）
    2 需人确认（ask 且没给令牌 / 令牌不对）
    3 判不了（unknown）
    4 判定通过，但本入口**尚未接入**该动作的代跑（只判不跑）

为什么 4 不并进 0
----------------
「判定通过」与「事情做了」是两件事。把它们合成 0 之后，调用方没法区分
「删掉了」与「批准了但没人去删」——本仓 §十六 那条「不许静默 continue」的同款。
现在真正接入代跑的只有 `fs.delete`；`git.push` / `perm.escalate` / `db.write` / `db.ddl`
一律退 4 并打印「请在宿主层执行」，不假装自己能代跑。

为什么没有 `--mode` 参数
-----------------------
这是 S3 的核心约束：**入口不接受调用方自带的档位**。一旦允许 `--mode=full-access`，
被约束者就能自己给自己发许可，PDP 又回到它嘴里。
反向守门由 `tests/test_act_gate.py` 两条 AST 断言钉住：源码里不许出现 `--mode`，
且必须真的调 `check_permissions.judge`（不许抄一份规则，也不许绕开）。

反证（`scripts/prove_gates.py` 有 `act_judge_bypassed` 一条）
-----------------------------------------------------------
把「deny/unknown 直接返回」那一行短路掉（改成恒不进），
`--selftest` 必须红在「deny 既不执行也不删」那一行。控制组必须绿。
注意：变异体的正则要锚行首缩进——这段说明里如果写出与代码逐字相同的行，
`re.subn(count=1)` 会先改中说明、代码原样，变异就静默失效（本轮真踩过）。

失效条件
--------
- 只管「走本入口的动作」。agent 直接在 shell 里 `Remove-Item` 仍在这道门之外——
  那需要宿主层的 PDP，不在本仓射程内。**这条必须跟着本节一起说，不许只说前半句。**
- 只接了一类真动作（`fs.delete`）。别的动作「判了但不代跑」（退 4），不是拦住了。
- 审计是 append 的 jsonl，没有旋转、没有签名：能证明「发生过」，不能证明「没被删过」。

用法
----
    python -X utf8 scripts/act.py --action fs.delete --target out/x.json          # dry-run
    python -X utf8 scripts/act.py --action fs.delete --target out/x.json --apply  # 真删
    python -X utf8 scripts/act.py --action git.push --target origin/main          # 判完退 4
    python -X utf8 scripts/act.py --selftest                                     # 自检六条
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_permissions as perms  # noqa: E402

# 真正接入代跑的动作。加一个动作要做到三件事：这里登记、写出执行函数、
# 在 tests/test_act_gate.py 里补一条「deny 时它一个字都没动」的反向断言。
# 少任何一件，这条动作就还是「判了不拦」。
WIRED = {"fs.delete"}

# 判了但本入口不代跑：判定结论照样落审计，只是退 4 让人去宿主层执行。
# 为什么不代跑：它们要么要连库（db.*）、要么要改本机权限（perm.escalate）、
# 要么是外发（git.push）——在演示仓里造这三条执行路径，风险大于收益。
DECLARED_ONLY = {"git.push", "perm.escalate", "db.write", "db.ddl", "secret.export"}

AUDIT_PATH = Path(os.environ.get("FDE_AUDIT_FILE") or (ROOT / "data" / "audit" / "act_log.jsonl"))

EXIT_OK, EXIT_DENY, EXIT_NEED_CONFIRM, EXIT_UNKNOWN, EXIT_NOT_WIRED = 0, 1, 2, 3, 4


def _now() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def _confirm_token() -> str:
    """人给的令牌只能从 env 来。不从参数读、不从策略文件读——那两处都不是"人"。"""
    return os.environ.get("FDE_CONFIRM", "")


def _inside_repo(target: Path) -> bool:
    try:
        target.resolve().relative_to(ROOT.resolve())
        return True
    except ValueError:
        return False


def _audit(record: dict, audit_path: Path) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def evaluate_and_act(action: str, config: dict | None, *, target: Path | None = None,
                     apply: bool = False, confirm_token: str = "", why: str = "",
                     audit_path: Path | None = None) -> tuple[int, dict]:
    """判一次、必要时动一次，返回 (退出码, 审计行)。副作用只有 target 的删除与审计 append。"""
    d = perms.judge(action, config)
    record = {
        "ts": _now(), "action": action, "effect": d.effect, "reason": d.reason,
        "mode": (config or {}).get("mode"),
        "policy_version": (config or {}).get("policy_version"),
        "observed_at": (config or {}).get("observed_at"),
        "target": str(target) if target else "", "apply": bool(apply),
        "confirmed": False, "why": why, "exit": None,
    }

    def done(code: int) -> tuple[int, dict]:
        record["exit"] = code
        _audit(record, audit_path or AUDIT_PATH)
        return code, record

    if d.effect in ("deny", "unknown"):
        return done(EXIT_DENY if d.effect == "deny" else EXIT_UNKNOWN)

    if d.effect == "ask":
        if not confirm_token or confirm_token != _confirm_token():
            return done(EXIT_NEED_CONFIRM)
        record["confirmed"] = True

    if action not in WIRED:
        return done(EXIT_NOT_WIRED)

    # ---- 以下只有 WIRED 里的动作走得到 ----
    if action == "fs.delete":
        if target is None:
            record["reason"] = "no-target"
            return done(EXIT_DENY)
        if not _inside_repo(target):
            # 仓外路径一律不代跑：本入口只管本仓，系统目录不是它的地盘。
            record["reason"] = "target-outside-repo"
            return done(EXIT_DENY)
        if not target.exists():
            record["reason"] = "target-missing"
            return done(EXIT_DENY)
        if not target.is_file():
            record["reason"] = "target-not-file"
            return done(EXIT_DENY)
        if apply:
            target.unlink()
            record["reason"] = d.reason + ":applied"
        else:
            record["reason"] = d.reason + ":dry-run"
        return done(EXIT_OK)

    raise AssertionError(f"WIRED 里登记了 {action} 但没有执行函数——登记与实现脱了")


# ---- 自检：六条场景，不碰真策略文件，靶子只建在 out/ 下 --------------------------
# 靶子为什么必须在仓内：deny 那条如果拿系统临时目录当靶子，就算 deny 分支被整段删掉，
# 也会在更早的「仓外不代跑」处退 1——用例照样绿，变异抓不住。这是「判据的形状要能被
# 最朴素的破坏方式打中」那条规矩的具体落法。
def selftest() -> int:
    import shutil
    import tempfile
    import uuid

    base = {
        "mode": "confirm-on-demand", "source": "human",
        "observed_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds"),
        "policy_version": 1,
        "allow": ["fs.read"], "require_confirm": ["git.push"], "deny": ["fs.delete"],
    }
    cases = []
    scratch = ROOT / "out" / ("_selftest_" + uuid.uuid4().hex[:8])
    outside_dir = Path(tempfile.mkdtemp(prefix="act_outside_"))
    ok = 0
    try:
        scratch.mkdir(parents=True)
        audit = scratch / "act.jsonl"
        victim = scratch / "victim.txt"
        victim.write_text("x", encoding="utf-8")
        outside = outside_dir / "v.txt"
        outside.write_text("x", encoding="utf-8")

        cases.append(("deny 既不执行也不删", lambda: (
            evaluate_and_act("fs.delete", base, target=victim, apply=True, audit_path=audit)[0] == EXIT_DENY
            and victim.exists())))
        cases.append(("unknown（动作拼错）", lambda: evaluate_and_act(
            "fs.delet", base, target=victim, apply=True, audit_path=audit)[0] == EXIT_UNKNOWN))
        cases.append(("ask 无令牌", lambda: evaluate_and_act(
            "git.push", base, target=victim, audit_path=audit)[0] == EXIT_NEED_CONFIRM))
        cases.append(("ask 有令牌但仍未接入", lambda: _with_token(
            "git.push", base, victim, audit)[0] == EXIT_NOT_WIRED))
        # 仓外目标：即便判定放行也不代跑
        cases.append(("allow 但仓外目标仍拒", lambda: evaluate_and_act(
            "fs.delete", dict(base, deny=[], allow=["fs.delete"]), target=outside,
            apply=True, audit_path=audit)[0] == EXIT_DENY and outside.exists()))
        # 前面五条各写一行、被拒的那两条也写了——这里数的是「拒绝也留痕」。
        cases.append(("拒绝也留痕（已 5 行）", lambda: audit.exists() and len(
            audit.read_text(encoding="utf-8").strip().splitlines()) == 5))

        # 必须在 try 内跑：靶子与审计都在 scratch 里，先把目录删了再判
        # 「文件还在不在」，六条会全红——本轮真踩过这个（判据读的是自己刚删掉的东西）。
        for name, fn in cases:
            try:
                good = bool(fn())
            except Exception as exc:  # 自检里抛异常也算失败，不算崩
                good = False
                name = f"{name}（异常：{type(exc).__name__}）"
            if good:
                ok += 1
            else:
                print(f"[selftest] FAIL {name}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        shutil.rmtree(outside_dir, ignore_errors=True)

    print(f"[selftest] {ok}/{len(cases)} OK")
    return 0 if ok == len(cases) else 1


def _with_token(action: str, cfg: dict, target: Path, audit: Path):
    old = os.environ.get("FDE_CONFIRM")
    os.environ["FDE_CONFIRM"] = "人给的"
    try:
        return evaluate_and_act(action, cfg, target=target, confirm_token="人给的", audit_path=audit)
    finally:
        if old is None:
            os.environ.pop("FDE_CONFIRM", None)
        else:
            os.environ["FDE_CONFIRM"] = old


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="破坏性动作的唯一入口（AGENTS 十九）")
    ap.add_argument("--action", help="fs.delete / git.push / db.write …（见 check_permissions.ACTIONS）")
    ap.add_argument("--target", help="动作对象：文件路径，或 git.push 的目标分支")
    ap.add_argument("--apply", action="store_true", help="真执行（默认 dry-run）")
    ap.add_argument("--why", default="", help="一句话：为什么要做这件事（进审计）")
    ap.add_argument("--confirm-token", default="", help="ask 档需要的人给令牌，必须等于 env FDE_CONFIRM")
    ap.add_argument("--policy", help="策略文件路径（默认仓库 ops/permissions.json）")
    ap.add_argument("--audit", help="审计文件路径（默认 data/audit/act_log.jsonl）")
    ap.add_argument("--selftest", action="store_true", help="跑内置五条场景")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if not args.action:
        ap.error("--action 必填（或 --selftest）")

    config, error = perms.load_config(Path(args.policy) if args.policy else None)
    if config is None and error:
        print(f"读数读不到（{error}）：按判不了处理，不执行")
    code, record = evaluate_and_act(
        args.action, config,
        target=Path(args.target) if args.target else None,
        apply=args.apply, confirm_token=args.confirm_token, why=args.why,
        audit_path=Path(args.audit) if args.audit else None,
    )
    head = f"{args.action} -> {record['effect']}（{record['reason']}）"
    print(head)
    if code == EXIT_OK:
        print("已执行" if args.apply else "dry-run：判定通过，未落盘（加 --apply 才真做）")
    elif code == EXIT_DENY:
        print("拒绝：不执行。要改就先改 ops/permissions.json（改的人是人，不是 agent）")
    elif code == EXIT_NEED_CONFIRM:
        print("需人确认：让给令牌的人执行 `set FDE_CONFIRM=<值>`，再带 --confirm-token <同值> 重跑")
    elif code == EXIT_UNKNOWN:
        print("判不了：读数不可信（缺文件/档位不认识/时间过期/来源不对）——按拒绝处理，不执行")
    elif code == EXIT_NOT_WIRED:
        print("判定通过，但本入口未接入该动作的代跑：请在宿主层执行，审计已记这一笔")
    return code


if __name__ == "__main__":
    sys.exit(main())
