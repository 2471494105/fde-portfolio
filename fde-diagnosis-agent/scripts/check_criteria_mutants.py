# -*- coding: utf-8 -*-
"""判据变异探针：把判据故意改坏，看测试能不能发现。

为什么要有它：2026-12-01 之前，把 semantic_ok 的合取式删掉几项，730 条
测试仍然全绿——判据本体根本没有测试守着。回归测试补上之后，这个脚本
用来自证"那些测试真的能抓住改坏"。以后**每新增一条判据，就加一个变异体**，
否则新判据很可能又是一个没人守的空洞。

用法
    python -X utf8 scripts/check_criteria_mutants.py               # 全跑
    python -X utf8 scripts/check_criteria_mutants.py --list        # 只列
    python -X utf8 scripts/check_criteria_mutants.py --only group  # 名字含 group 的
    python -X utf8 scripts/check_criteria_mutants.py --verify-anchors  # 只验表是否过期（秒级，CI 用）

2026-12-02 加的 `--verify-anchors` 解决一个真实事故：这份表里两条锚点早已
随源码重构失效（HASH_SCHEME 从 lf-v1 升到 lf-v2、_call_succeeded 那行加了
`and not _negative_result(e)`），但因为它不进 CI，没人跑，烂了没声音——全跑时
只显示「跳过 2 个」，读起来像「不严重」。锚点过期等于这条变异体不存在，
判据就少一个守卫。所以拆出一个不跑测试的秒级模式，供 CI 每 push 检查一次。

判读
    基线必须是 "OK"。"杀死"= 改坏后测试变红，这是想要的；
    "存活"= 改坏了测试还绿，说明那处判据仍然没被测到，退出码 1。

安全（这个脚本会改源文件，所以恢复必须比改更可靠）
- 跑之前要求 git 工作区对这些文件是干净的：否则 finally 写回原字节
  会把用户还没提交的改动一起冲掉。
- 锚点必须唯一，不唯一就跳过——不猜是哪一处。
- 原字节在内存和临时目录各留一份；finally 里无条件写回；
  结束后逐个比对 sha256，不一致就打印备份路径并非 0 退出。
"""

import argparse
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "venv" / "Scripts" / "python.exe"
if not PY.exists():  # 非 Windows / 未建 venv 时退回当前解释器
    PY = Path(sys.executable)

# (文件, 原文片段, 变异后片段, 说明)
# 每一条都对应 tests/ 里至少一条断言；没有对应测试的改动不该进这个表。
MUTANTS = [
    # ── 27 项判据里的空洞 ──────────────────────────────────────
    ("eval/run_eval.py", "        and not terminal_hit", "        and True",
     "semantic_ok 删掉终态词那一项"),
    ("eval/run_eval.py", "CITE_RATE_FLOOR = 0.60", "CITE_RATE_FLOOR = 0.0",
     "出处率下限归零"),
    ("eval/run_eval.py", "        return sub in (faces or _ALL_ASPECTS)", "        return True",
     "工具子面匹配恒真"),
    ("eval/run_eval.py", "    return lo <= steps and (hi is None or steps <= hi)",
     "    return lo < steps and (hi is None or steps <= hi)", "步数下界 <= 改 <"),
    ("eval/run_eval.py", "        and not fc_fail", "        and True",
     "semantic_ok 删掉工具格式错那一项"),
    ("eval/trials.py", "    scope_bad = scope_issues(reports, len(order))",
     "    scope_bad = []", "聚合范围判据恒空"),
    ("app/meta.py", 'HASH_SCHEME = "lf-v2"', 'HASH_SCHEME = "lf-v1"',
     "指纹方案号退回 lf-v1（旧口径，报告分不出「算法换了」）"),
    # ── 三态与半成品 ──────────────────────────────────────────
    ("eval/run_eval.py",
     '_UNSCORED_OWNERS = ("env", "case", "scorer", "uncertain")',
     '_UNSCORED_OWNERS = ("case", "scorer", "uncertain")',
     "env 不再算 unscored（机器的锅记到模型头上）"),
    ("eval/run_eval.py",
     "        and stop_reason not in _HALF_BAKED",
     "        and True",
     "半成品重新放行（stop_reason 不参与判定）"),
    ("eval/run_eval.py",
     "    elif failure and all(f.get(\"owner\") in _UNSCORED_OWNERS for f in failure):",
     "    elif False:",
     "三态退化成两态（unscored 分支永远不成立）"),
    # ── group_by 默认值与失败调用 ─────────────────────────────
    ("eval/run_eval.py",
     '        if not parts and default_gb and e.get("tool") == "inspect_device" \\',
     '        if False and default_gb and e.get("tool") == "inspect_device" \\',
     "group_by 不补工具默认值（假红回来）"),
    ("eval/run_eval.py",
     '    return "defect" in (faces or _ALL_ASPECTS)',
     "    return True",
     "只查档案也算按工位聚合过（假绿）"),
    ("eval/run_eval.py",
     "        if _call_succeeded(e) is False and not _negative_result(e):",
     "        if _call_succeeded(e) is False:",
     "二段 token 不认业务性否定（问不存在的设备被判「工具没查成」）"),
]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def verify_anchors(picked):
    """只查锚点：每个 old 片段必须在对应文件里恰好出现 1 次。

    不跑测试，秒级。锚点过期 = 这条变异体已经不存在，但它不会报错，
    只会被记成「跳过」——所以需要一个便宜的方式在每次 push 时发现它。
    返回 [(说明, 原因)]，空列表表示全部有效。
    """
    bad = []
    for rel, old, _new, desc in picked:
        path = ROOT / rel
        if not path.exists():
            bad.append((desc, f"文件不存在：{rel}"))
            continue
        n = path.read_text(encoding="utf-8").count(old)
        if n != 1:
            bad.append((desc, f"锚点出现 {n} 次（应为 1）：{old.strip()[:60]}"))
    return bad


def run_tests():
    p = subprocess.run(
        [str(PY), "-X", "utf8", "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace")
    tail = (p.stdout or "").strip().splitlines()[-1:] or [""]
    return p.returncode, tail[0].strip()


def ensure_clean(paths):
    """这些文件必须没有未提交改动，否则恢复会冲掉用户的编辑。"""
    rels = [str(p.relative_to(ROOT)).replace("\\", "/") for p in paths]
    r = subprocess.run(["git", "status", "--porcelain", "--"] + rels,
                       cwd=str(ROOT), stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True,
                       encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    if out:
        print("!! 下列文件有未提交改动，拒绝运行——恢复原字节会冲掉你的改动：")
        for line in out.splitlines():
            print("   " + line)
        print("   先提交或撤销，再跑。")
        return False
    return True


def main(argv):
    ap = argparse.ArgumentParser(description="判据变异探针")
    ap.add_argument("--list", action="store_true", help="只列变异体，不执行")
    ap.add_argument("--only", default="", help="只跑说明里含该片段的变异体")
    ap.add_argument("--verify-anchors", action="store_true",
                    help="只验证锚点是否仍唯一存在（不跑测试，秒级）")
    args = ap.parse_args(argv)

    picked = [m for m in MUTANTS if not args.only or args.only in m[3]]
    if not picked:
        print(f"没有说明含 '{args.only}' 的变异体")
        return 2

    if args.verify_anchors:
        bad = verify_anchors(picked)
        if bad:
            print("!! 锚点失效：变异表已过期（源码改过，表没跟上）")
            for desc, why in bad:
                print(f"  - {desc}：{why}")
            print("   修法：把 old 片段换成当前源码里的原文；语义变了就改说明。")
            print("   不修 = 这条变异体不存在，判据少一个守卫。")
            return 1
        print(f"锚点全部有效：{len(picked)} 个，各出现 1 次")
        return 0

    if args.list:
        for rel, _, _, desc in picked:
            print(f"  {rel:<22} {desc}")
        print(f"\n共 {len(picked)} 个")
        return 0

    targets = sorted({ROOT / m[0] for m in picked})
    if not ensure_clean(targets):
        return 2

    # 备份：内存一份、临时目录一份。进程被强杀时，靠临时目录那份救。
    backup_dir = Path(tempfile.mkdtemp(prefix="mut_backup_"))
    originals = {}
    for p in targets:
        b = p.read_bytes()
        originals[p] = b
        (backup_dir / p.name).write_bytes(b)
    print(f"备份目录：{backup_dir}")

    code, last = run_tests()
    print(f"基线：{'OK' if code == 0 else 'FAIL'}  {last}")
    if code != 0:
        print("!! 基线就是红的，先修测试再跑变异。")
        return 2

    killed, survived, skipped = [], [], []
    try:
        for rel, old, new, desc in picked:
            path = ROOT / rel
            text = originals[path].decode("utf-8")
            if text.count(old) != 1:
                skipped.append((desc, text.count(old)))
                print(f"  过期  {desc}：锚点出现 {text.count(old)} 次（表过期，这条变异体等于不存在）")
                continue
            try:
                path.write_bytes(text.replace(old, new).encode("utf-8"))
                code, last = run_tests()
            finally:
                path.write_bytes(originals[path])
            if code != 0:
                killed.append(desc)
                print(f"  红    {desc}  <- {last}")
            else:
                survived.append(desc)
                print(f"  绿!   {desc}  <- 改坏了测试没发现")
    finally:
        # 二次兜底：不管上面怎么结束，目标文件必须是原字节。
        for p, b in originals.items():
            p.write_bytes(b)

    bad = [p for p in targets if sha(p) != hashlib.sha256(originals[p]).hexdigest()[:16]]
    if bad:
        print("\n!! 恢复后内容不一致，原始备份在：", backup_dir)
        for p in bad:
            print("   ", p)
        return 3

    print(f"\n共 {len(picked)} 个变异体：杀死 {len(killed)}，"
          f"存活 {len(survived)}，跳过 {len(skipped)}")
    if survived:
        print("\n存活（这几处判据仍没有测试守着）：")
        for s in survived:
            print("  -", s)
        return 1
    if skipped:
        print("\n跳过（锚点不唯一或找不到，说明源码改过，表该更新了）：")
        for s, n in skipped:
            print(f"  - {s}（出现 {n} 次）")
        return 1
    print("\n全部被杀死：现在改坏这些判据，测试都会叫。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
