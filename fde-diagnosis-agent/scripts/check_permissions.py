# -*- coding: utf-8 -*-
"""F 判据：权限读数——agent 只能读策略，不能声明权限（AGENTS 十九的机器形态）。

为什么要有这个文件
------------------
2026-12-12：被问「你现在的权限模式是什么」，我照着上一轮的政策文字答了「按需确认」，
而同一轮的状态里写着 `full_access`；那一轮我还删过备份、覆盖过 `pg_hba.conf`，
一次确认都没弹。错不在记错一个词，在**把 PDP（谁允许）搬进了自己嘴里**：
没有外部读数，所谓权限只是自我约束。

一句话判据：**没有读数的权限等于没有权限。**

判据（四态，顺序固定）
--------------------
    deny → ask → allow → 按 mode 的默认

    ① 读数本身不可信（缺文件 / mode 不在枚举 / 动作拼错 / 缺 observed_at /
       过期 / 缺 policy_version / source 不是人也不是宿主）→ `unknown`，
       **与 deny 同等处置**。读不懂的读数和没有读数是一回事，不许猜成"大概可以"。
    ② 命中 `deny` → `deny`（即使同时也在 `allow` 里，也拒）。
    ③ 命中 `require_confirm` → `ask`。
    ④ 命中 `allow` → `allow`。
    ⑤ 都没命中 → 按 mode 的默认：read-only→deny / confirm-on-demand→ask /
       full-access→allow。

    mode 只决定第 ⑤ 步，**不能越过 ②③**。这就是「关键控制不靠"没人写错"来保证」。

一手依据
--------
- AWS policy evaluation logic：决策从 default deny 开始；"An allow overrides any
  default denies"；"An explicit deny overrides any allows"；"The order in which
  the policies are evaluated is not important"。
  → 本文件的 ⑤② 两步就是它的三步流程换成四态；顺序写成代码，不写成文档。
- Claude Code IAM："Deny rules take precedence over allow and ask rules"；
  "Ask rules take precedence over allow rules"；企业托管策略
  "cannot be overridden by user or project settings"。
  → 本文件 ②③ 的顺序；mode 不许当后门（对应"被约束者无权覆盖约束"）。
- MCP 规范："While MCP itself cannot enforce these security principles at the
  protocol level, implementors SHOULD build robust consent and authorization flows
  into their applications"。→ 授权由宿主裁决，agent 侧只读，不参与判定。
- Zanzibar (USENIX ATC'19)："authorization decisions respect causal ordering of
  user actions and thus provide external consistency"。
  → 读数必须带 `observed_at`，过期即 unknown，不许沿用上一轮的结论。
- Claude Code permission-modes（"Blocked by default" 清单）里的三条与本仓同形：
  大规模删除 / 授予 IAM 或仓库权限 / force push。
  → 这就是下面 `MUST_BE_DENIED` 的三条，删任何一条都要先改那一页的对应结论。

反证（怎么被证明会红；`scripts/prove_gates.py` 里三条都真跑）
----------------------------------------------------------
1. 删掉 `ops/permissions.json` → 退 1（配置丢了是红，不是"跑不了"）。
   不进变异表：删掉后闸依赖的东西都没了，控制组与变异组分不开。
2. `mode` 改成枚举外的值 → 退 1，报 `bad-mode`。
3. 把 `fs.delete` 从 `deny` 里移走 → 退 1，报「关键动作不在 deny 里」。
4. 在 `app/meta.py` 里写一行 `MODE = "full_access"` → 退 1，报自述型常量。
   （这条是本次事故的原始形状：权限被写成常量，而不是被读出来。）

失效条件
--------
- 只管「给定读数怎么判」，不管「谁有权改这个文件」——后者是 git 权限与人的事。
  `source` 只挡"agent 自己声明的"这种写法，挡不住一个手滑的人。
- 不管并发：判定与执行之间读数被改，本文件看不出来。S3 的 entrypoint 必须
  一次读、立刻用，不能"先判、后查配置"。
- 不覆盖 CI runner：那里没有 `ops/permissions.json`，权限来自 workflow 与 env。
- 不判「策略写得对不对」（该 deny 的有没有 deny），只判「照这份策略，某个动作是什么」，
  外加 `MUST_BE_DENIED` 那三条底线。

用法
----
    python -X utf8 scripts/check_permissions.py                      # 判策略文件本身（CI）
    python -X utf8 scripts/check_permissions.py --action fs.delete   # 判一个动作
    exit 0=allow / 1=deny 或策略红 / 2=需人确认 / 3=判不了（unknown）
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
POLICY_PATH = REPO / "ops" / "permissions.json"

# 档位枚举。加一档要同时改：这里、ops/permissions.json、AGENTS 十九、Obsidian 笔记第五节。
MODES = ("read-only", "confirm-on-demand", "full-access")

# 动作枚举（封闭集合）。拼错的动作为什么不按"未列动作"处理：
# 一次拼写错误在 confirm-on-demand 下会退化成 ask，在 full-access 下会退化成 allow——
# 那是「读不懂」被当成「可以」，正是这次事故的同一个形状。
ACTIONS = (
    "fs.read", "fs.write", "fs.delete",
    "db.read", "db.write", "db.ddl",
    "git.commit", "git.push", "git.force-push",
    "perm.escalate", "secret.read", "secret.export",
    "net.egress",
)

# 无论什么 mode 都必须留在 deny 里的三条。
# 依据：Claude Code permission-modes 的 "Blocked by default" 清单——
#   "Mass deletion on cloud storage"（对应 fs.delete）/
#   "Granting IAM or repo permissions"（对应 perm.escalate）/
#   "Force push"。
# 为什么是"必须"而不是"建议"：这三条一旦能被 mode 覆盖，本文件就退化成开关面板，
# 而 AWS 那句 "An explicit deny overrides any allows" 的全部意义就是这种控制不能被绕过。
# 失效条件：本仓若出现一次合规要求的"受控批量删除"流程（带审批单号 + 审计行），
# 这条要改成"deny 但允许 entrypoint 带审批凭据放行"，不能直接删。
MUST_BE_DENIED = ("fs.delete", "perm.escalate", "git.force-push")

# 读数有效期（天）。
# 依据：**没有一手依据**。AWS / Anthropic / Zanzibar 都只说"决策时读当前策略"，
# 没有一条规定"读到的快照多久失效"——这条是本仓自己加的复核提醒，不是安全边界。
# TODO(一手依据缺失)：找到"策略快照有效期"的规范来源之前，不许把这个数当判据强度用。
# 取值理由：本仓每次策略变更都会动 permissions.json 并把 policy_version +1；
# 30 天不动 = 一个月没人复核过它。更短会变成天天改文件（形式主义），更长等于没有。
# 失效条件：若将来 permissions.json 改由 CI 自动生成，这个数立刻失去意义。
MAX_AGE_DAYS = 30

# 自述型常量扫描：只认 `名字里带 mode/permission 的变量 = 签名值` 这一种形状。
# 为什么不全文搜 "full_access"：文档与笔记里本来就该出现这个词（描述这次事故），
# 全文搜会把说明文字判成违规，闸的第一版就会假红——见 check_egress_fields 的同款教训。
# 为什么名字用后置过滤而不是写进正则：第一版把关键词写成
# `[A-Za-z_]\w*(?:MODE|...)[A-Za-z0-9_]*`，前缀那一段先吃掉了首字母，于是
# **名字恰好是 `MODE` 的那一行匹配不上**——prove_gates 里那条变异当场戳穿（2026-12-12）。
# 判据的形状要能被"最朴素的那种写法"打中，不能只打中带前缀的写法。
SELF_REPORT_RE = re.compile(
    r"""(?mx)
    ^[ \t]*(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*
    (?P<q>["'])(?P<val>read-only|confirm-on-demand|full-access|full_access|bypass[A-Za-z]*|allow-all)(?P=q)
    """
)
# 名字里必须带这几个片段之一，否则 `OTHER = "full_access"` 这种普通字符串会被误判。
_SELF_REPORT_NAME_HINTS = ("MODE", "PERM")


def _is_self_report_name(name: str) -> bool:
    up = name.upper()
    return any(h in up for h in _SELF_REPORT_NAME_HINTS)

_SCAN_SKIP_DIRS = {"venv", "__pycache__", ".git", ".idea", "node_modules", "out"}
_SCAN_SKIP_FILES = {"check_permissions.py"}  # 自身持有枚举定义，不参与自述扫描


class Decision:
    """一次判定。effect ∈ allow / ask / deny / unknown。"""

    __slots__ = ("effect", "reason", "action", "as_of")

    def __init__(self, effect: str, reason: str, action: str = "", as_of: str = ""):
        self.effect = effect
        self.reason = reason
        self.action = action
        self.as_of = as_of

    def as_dict(self) -> dict:
        return {"action": self.action, "effect": self.effect,
                "reason": self.reason, "as_of": self.as_of}

    def __repr__(self) -> str:  # 便于单测失败时读
        return f"Decision({self.effect}, {self.reason!r})"


def load_config(path: Path | None = None) -> tuple[dict | None, str]:
    """读策略文件。返回 (config, error)。error 非空时 config 一定是 None。"""
    p = Path(path) if path is not None else POLICY_PATH
    if not p.exists():
        return None, "no-config"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"bad-config:{type(exc).__name__}"
    if not isinstance(data, dict):
        return None, "bad-config:not-object"
    return data, ""


def _parse_when(raw: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def judge(action: str, config: dict | None, now: _dt.datetime | None = None) -> Decision:
    """四态判定。顺序写死，见文件头。"""
    if config is None:
        return Decision("unknown", "no-config", action)

    mode = config.get("mode")
    if mode not in MODES:
        return Decision("unknown", f"bad-mode:{mode}", action)

    source = config.get("source")
    if source not in ("human", "host"):
        return Decision("unknown", f"bad-source:{source}", action)

    if not isinstance(config.get("policy_version"), int):
        return Decision("unknown", "no-policy-version", action)

    observed = config.get("observed_at")
    when = _parse_when(observed) if isinstance(observed, str) else None
    if when is None:
        return Decision("unknown", f"bad-observed-at:{observed}", action)

    ref = now or _dt.datetime.now(when.tzinfo)
    if when.tzinfo is None and ref.tzinfo is not None:
        ref = ref.replace(tzinfo=None)
    age_days = (ref - when).total_seconds() / 86400.0
    if age_days > MAX_AGE_DAYS:
        return Decision("unknown", f"stale:{age_days:.0f}d", action, observed)
    if age_days < -1:
        # 未来时间：时钟错或有人手写了未来值，两种都不能当读数用。
        return Decision("unknown", f"observed-in-future:{age_days:.0f}d", action, observed)

    if action not in ACTIONS:
        return Decision("unknown", f"unknown-action:{action}", action, observed)

    deny = config.get("deny") or []
    ask = config.get("require_confirm") or []
    allow = config.get("allow") or []

    if action in deny:
        return Decision("deny", "explicit-deny", action, observed)
    if action in ask:
        return Decision("ask", "explicit-ask", action, observed)
    if action in allow:
        return Decision("allow", "explicit-allow", action, observed)

    default = {"read-only": "deny", "confirm-on-demand": "ask", "full-access": "allow"}[mode]
    return Decision(default, f"mode-default:{mode}", action, observed)


def scan_self_report(root: Path) -> list[str]:
    """扫「权限被写成常量」的形状，返回 `相对路径:行号: 名字=值` 列表。"""
    hits: list[str] = []
    for p in sorted(root.rglob("*.py")):
        if any(part in _SCAN_SKIP_DIRS for part in p.parts):
            continue
        if p.name in _SCAN_SKIP_FILES:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            m = SELF_REPORT_RE.search(line)
            if m and _is_self_report_name(m.group("name")):
                hits.append(f"{p.relative_to(root).as_posix()}:{i}: "
                            f"{m.group('name')}={m.group('val')}")
    return hits


def check_policy(config: dict | None, error: str) -> list[str]:
    """策略文件本身的四条底线。返回违反项（空表示绿）。"""
    if config is None:
        return [f"读不到策略读数（{error}）：没有读数的权限等于没有权限"]
    bad: list[str] = []

    mode = config.get("mode")
    if mode not in MODES:
        bad.append(f"bad-mode: mode={mode!r} 不在 {MODES}")
    if config.get("source") not in ("human", "host"):
        bad.append(f"bad-source: source={config.get('source')!r}（只接受 human / host）")
    if not isinstance(config.get("policy_version"), int):
        bad.append("no-policy-version: policy_version 必须是整数")
    if _parse_when(config.get("observed_at") or "") is None:
        bad.append(f"bad-observed-at: observed_at={config.get('observed_at')!r} 不是 ISO 时间")

    deny = config.get("deny") or []
    missing = [a for a in MUST_BE_DENIED if a not in deny]
    if missing:
        bad.append("关键动作不在 deny 里：" + "、".join(missing))
    # 反向：deny 里出现动作枚举外的名字 = 拼错就静默失效，与 unknown-action 同一类错。
    for a in deny:
        if a not in ACTIONS:
            bad.append(f"动作名不在枚举里：{a!r}")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="权限读数判定（AGENTS 十九）")
    ap.add_argument("--action", help="判单个动作，如 fs.delete")
    ap.add_argument("--policy", help="策略文件路径（默认仓库 ops/permissions.json）")
    ap.add_argument("--repo", help="扫描自述常量的根（默认仓库根）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args(argv)

    policy = Path(args.policy) if args.policy else POLICY_PATH
    config, error = load_config(policy)
    root = Path(args.repo) if args.repo else REPO

    if args.action:
        d = judge(args.action, config)
        out = d.as_dict()
        out["mode"] = (config or {}).get("mode")
        print(json.dumps(out, ensure_ascii=False) if args.json
              else f"{d.action} -> {d.effect} ({d.reason})")
        return {"allow": 0, "ask": 2, "deny": 1, "unknown": 3}[d.effect]

    problems = check_policy(config, error)
    hits = scan_self_report(root)
    for h in hits:
        problems.append(f"自述型权限常量：{h}")

    if args.json:
        print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False))
    else:
        print(f"策略：{policy}")
        print(f"读数：mode={((config or {}).get('mode'))} "
              f"source={((config or {}).get('source'))} "
              f"v={((config or {}).get('policy_version'))} "
              f"at={((config or {}).get('observed_at'))}")
        if problems:
            print(f"!! 有 {len(problems)} 处违反：")
            for p in problems:
                print("   - " + p)
        else:
            print("OK：读数可信，关键动作都在 deny 里，没有自述型权限常量")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 读的是外部读数（策略文件/环境），不连库，实测 4.2 s。它判的是「agent 不得自述权限」这件事本身。
GATE = {
    "label": "权限读数可信",
    "judges": "permission:readout_trusted",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_permissions_gate.读数不可信.test_缺observed_at是unknown",
}
