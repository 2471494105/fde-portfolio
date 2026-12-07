"""轨迹阅读器：把一次 run 的 JSONL 打印成时间线。

**这不是重放（replay）。** 不连库、不建图、不调模型、不需要 key。

它只证明两件事：这次跑的事件序列能被读出来、结论全文当时确实写进了轨迹。
它**不**证明模型能重跑出同样结论——可复现性靠的是 27 条用例 + 四轴 hash
（code / seed / grader / cases），不是靠这个脚本。

名字保留 `replay` 是因为改文件名会断外部调用；改的是自我描述与输出。
打开任何一条轨迹时，第一屏会报出它是哪个 commit / code_hash 跑的，
和当前工作区不一致时明说不一致——**否则读的人会以为看的是现在**。

用法：
    python scripts/replay.py --list                 列出所有轨迹（含入库的两条示例）
    python scripts/replay.py                        回放最新一条
    python scripts/replay.py --id 20261116_0930_ab12  回放指定
    python scripts/replay.py --demo                 回放入库示例（打完整结论）
    python scripts/replay.py --file eval/demo/trace_cx101_workorder.jsonl  回放任意轨迹文件
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import trace  # noqa: E402

# 入库示例：真实跑出来的两条轨迹（deepseek-chat、官方端点、commit 0940604）。
# 放在 eval/ 下而不是 runs/ —— runs/ 被 .gitignore 整个忽略，那是本机运行状态。
DEMO_DIR = ROOT / "eval" / "demo"
DEMO_TRACE = DEMO_DIR / "trace_cx101_night.jsonl"
DEMO_TRACE_WO = DEMO_DIR / "trace_cx101_workorder.jsonl"


def fmt_t(ms):
    if ms < 1000:
        return f"{ms:>6}ms"
    return f"{ms / 1000:>6.1f}s"


def _current_code_hash():
    """当前工作区的 code_hash；算不出来就返回 None。

    阅读器不该因为算 hash 失败而看不了轨迹——这个功能是尽力而为。
    """
    try:
        from app.meta import code_hash
        return code_hash()
    except Exception:
        return None


def _print_version(events):
    """第一屏说清：这条轨迹是哪个版本跑的。

    一个阅读器如果不说自己读的是哪一版，它就在制造"这是现在的"这种错觉。
    入库示例是 `0940604` 跑的，而 HEAD 一直在往前走——这个差异以前跑的人看不到。
    """
    head = next((e for e in events if e.get("event") == "run_start"), {})
    t_hash = head.get("code_hash") or ""
    commit = head.get("commit") or ""
    if not t_hash:
        print("版本    轨迹里没记 code_hash（早期轨迹），无法判断是不是当前代码")
        return
    tag = f"commit {commit[:7]}" if commit else "commit 未知"
    cur = _current_code_hash()
    if cur is None:
        print(f"版本    {tag} · code_hash {t_hash}（当前工作区算不出 hash，未比对）")
    elif cur == t_hash:
        print(f"版本    {tag} · code_hash {t_hash}（与当前工作区一致）")
    else:
        print(f"版本    {tag} · code_hash {t_hash}")
        print(f"        注意：当前工作区是 {cur}。轨迹可读，但结论属于那个版本，")
        print("        别拿它当当前行为的证据。")


def show(path, full=False):
    events = trace.load(path)
    print(f"=== {path.name} ===")
    _print_version(events)

    for e in events:
        t = fmt_t(e.get("t", 0))
        ev = e["event"]

        if ev == "run_start":
            print(f"[{t}] 开始    model={e.get('model')}")
            print(f"          输入: {e.get('user_msg')}")
        elif ev == "intake":
            if e.get("device_id"):
                print(f"[{t}] 识别    设备号 {e['device_id']}")
            else:
                print(f"[{t}] 识别    未抽到设备号 → 追问")
        elif ev == "ask_user":
            print(f"[{t}] 追问    缺少设备号，程序直接生成追问")
        elif ev == "plan":
            calls = "、".join(e.get("calls") or []) or "（无工具调用，准备收尾）"
            print(f"[{t}] 推理    token {e.get('prompt_tokens')}+{e.get('completion_tokens')}  "
                  f"{(e.get('ms', 0) / 1000):.1f}s → {calls}")
        elif ev == "tool":
            mark = "ok  " if e.get("ok") else "ERR "
            print(f"[{t}] 工具    {mark}{e.get('name')}  {(e.get('ms', 0))}ms  "
                  f"{str(e.get('result_head', ''))[:110]}")
            if not e.get("ok"):
                print(f"          错误: {e.get('error')}")
        elif ev == "verify":
            blocked = e.get("blocked") or []
            tail = f"未溯源 {blocked}" if blocked else "数字全部可溯源"
            # pct_count 在早期轨迹里没落盘，直接打印会看到 "含 None 个百分比"
            pct = e.get("pct_count")
            if pct is None:
                print(f"[{t}] 校验    {tail}（结论 {e.get('final_len')} 字）")
            else:
                print(f"[{t}] 校验    {tail}（结论含 {pct} 个百分比，{e.get('final_len')} 字）")
        elif ev == "result":
            print(f"[{t}] 结果    步数 {e.get('steps')} / 工具 {len(e.get('tools') or [])} 次 "
                  f"/ 未溯源 {len(e.get('blocked') or [])} 个")
            # 默认只给一行开头：全量跑一条 27 用例时，27 段全文会把终端刷掉。
            # 示例模式（--demo / --file）才把正文整段铺开——那时候人是要读它的。
            if full:
                print("          ── 结论全文 ──")
                for line in str(e.get("final_text") or "").splitlines():
                    print(f"          {line}")
                print("          ── 全文结束 ──")
            else:
                print(f"          结论开头: {str(e.get('final_head', ''))[:150]}")
        elif ev == "run_end":
            print(f"[{t}] 结束    总耗时 {(e.get('elapsed_ms', 0) / 1000):.1f}s，"
                  f"token 合计 {e.get('tokens_total')}")
            if e.get("error") and e["error"] != "None":
                print(f"          异常: {e['error']}")


def main():
    args = sys.argv[1:]
    runs = trace.list_runs()

    if "--list" in args:
        if not runs:
            print("本机还没有轨迹文件（跑一次 scripts\\run_case.py 才会生成）。")
        else:
            print(f"本机共 {len(runs)} 条轨迹（按时间倒序）：\n")
            for p in runs[:20]:
                ev = trace.load(p)
                head = next((x for x in ev if x["event"] == "run_start"), {})
                end = next((x for x in ev if x["event"] == "run_end"), {})
                msg = str(head.get("user_msg", ""))[:42]
                print(f"  {p.stem}   {(end.get('elapsed_ms', 0) / 1000):>5.1f}s   {msg}")
        print(f"\n入库示例轨迹（clone 就有，不需要跑过任何东西）：\n")
        for p, why in ((DEMO_TRACE, "诊断：现场问题 → 3 次工具取证 → 结论"),
                       (DEMO_TRACE_WO, "建单：同一台设备 → 幂等命中已有工单")):
            if p.exists():
                print(f"  {p.relative_to(ROOT)}   {why}")
        return

    target = None
    full = False
    for i, a in enumerate(args):
        if a == "--id" and i + 1 < len(args):
            target = trace.RUNS_DIR / f"{args[i + 1]}.jsonl"
        elif a == "--file" and i + 1 < len(args):
            target = Path(args[i + 1])
            full = True
        elif a == "--demo":
            target = DEMO_TRACE
            full = True
        elif not a.startswith("-") and Path(a).is_file():
            target = Path(a)
            full = True

    if target is None:
        if not runs:
            print("本机还没有轨迹文件。")
            print("但仓库里带着两条真实轨迹，先看这个：")
            print("  python scripts\\replay.py --demo")
            return
        target = runs[0]

    if not target.exists():
        print(f"找不到轨迹文件: {target}")
        return
    show(target, full=full)


if __name__ == "__main__":
    main()
