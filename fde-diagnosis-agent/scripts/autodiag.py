"""跑一轮定时自动诊断，或不落库演练一遍。

两种输入，共用一把锁、一个探针、一本台账：

    # 事件模式（默认）：挑一条挂着的红事件做根因，结论写回那条事件旁边
    python -X utf8 scripts/autodiag.py --once
    python -X utf8 scripts/autodiag.py --dry-run

    # 回归模式：按时间槽取固定题面各跑一遍，汇总成一条「定期回归」事件
    python -X utf8 scripts/autodiag.py --from-prompts
    python -X utf8 scripts/autodiag.py --from-prompts --limit 1 --dry-run

    # 定时入口（计划任务调它）：开关 `FDE_AUTODIAG_SCHEDULE` 默认 off，
    # off 时打一行 [skip] 就退出（不写台账）；on 时等价于 --from-prompts
    python -X utf8 scripts/autodiag.py --scheduled

退出码与 `app/autodiag/contract.py` 的 `ExitCode` 一致：
0 正常 / 1 要人看 / 2 自身出错 / 3 环境不满足，拒跑。
`--scheduled` 在开关关闭时返回 0（"按设计不跑"不是错误，也不该让计划任务报红）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_dotenv(path: Path) -> None:
    """把 .env 里尚未存在的键补进环境；显式导出的环境变量优先。

    与 `scripts/raise_alerts.py:79` 同一份口径：DSN 的名字两边必须一致
    （`FDE_CLIENT_DSN`），否则同一个库在两处被指成不同的连接串。
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="定时自动诊断：巡检红了跑根因，或跑一轮定期回归")
    ap.add_argument("--once", action="store_true", help="跑一轮（默认，显式写出来便于日志搜）")
    ap.add_argument("--dry-run", action="store_true", help="照常诊断但回滚，不落库")
    ap.add_argument("--dsn", default="", help="覆盖 FDE_CLIENT_DSN（fde_client 库）")
    ap.add_argument("--from-prompts", action="store_true",
                    help="回归模式：跑固定题面而不是挑红事件")
    ap.add_argument("--limit", type=int, default=None,
                    help="回归模式一轮跑几条（默认 PATROL_LIMIT）")
    ap.add_argument("--prompts", default="",
                    help="题面文件，默认 eval/autodiag_prompts.json")
    ap.add_argument("--shadow", action="store_true",
                    help="回归模式读影子库（FDE_SHADOW_DSN），先核结构一致与同步时间")
    ap.add_argument("--scheduled", action="store_true",
                    help="定时入口：先看 FDE_AUTODIAG_SCHEDULE，off（默认）就跳过退出")
    a = ap.parse_args(argv)
    if a.scheduled and a.once:
        ap.error("--scheduled 是回归定时入口，不能和 --once（事件模式）同用")

    _load_dotenv(ROOT / ".env")

    if a.scheduled:
        # 定时入口：开关关着就**什么都不做**地退出——不写台账、不产事件。
        # 写一行 status=ok 就是「跑过但没做事」，下一步静默判定会以为它刚跑过，
        # 那是 `#12` 那一类假绿的入口。不跑就不留痕。
        from app.autodiag import schedule

        try:
            state = schedule.parse(os.environ.get(schedule.ENV_KEY))
        except ValueError as exc:
            # 配置写错是「自身出错」，按 exit 2 报，不按 off 静默降级：
            # 把开关写成 true/1 的人以为自己开着，日志却天天 skip，最难查。
            print(f"[X] {exc}")
            return 2
        if state != schedule.ON:
            print(f"[skip] 定时开关关闭（{schedule.ENV_KEY}={state}），按设计不跑；"
                  f"手动跑用 --once / --from-prompts")
            return 0
        a.from_prompts = True

    from app.autodiag.runner import PATROL_LIMIT, run_once
    from app.autodiag import patrol

    if a.limit is not None and not a.from_prompts:
        ap.error("--limit 只对 --from-prompts 有意义；事件模式一轮固定 1 条")
    if a.shadow and not a.from_prompts:
        ap.error("--shadow 只对 --from-prompts 有意义；事件诊断必须读真库")

    rep = run_once(
        a.dsn or None,
        dry_run=a.dry_run,
        from_prompts=a.from_prompts,
        limit=a.limit if a.limit is not None else PATROL_LIMIT,
        prompts_path=a.prompts or None,
        shadow_mode=a.shadow,
    )

    print(f"自动诊断 · {rep.status}"
          + ("（回归模式" + ("·影子库）" if a.shadow else "）") if a.from_prompts else ""))
    sh = rep.extra.get("shadow")
    if sh:
        print(f"  影子库：{sh.get('banner') or '未记录同步时间'}"
              + ("  ← 过期，数字不代表现在" if sh.get("stale") else ""))
    pool = rep.extra.get("patrol_pool")
    if pool:
        # 「这轮跑了 3 条」不等于「池子里只有 3 条」。排除数打出来，
        # 免得看的人以为回归已经覆盖了全部题面。
        #
        # 理由**从数据算**，不写死。上一版这里是硬编码的
        # 「排除 action/refuse/多轮：这层拿不到证据」——action 和 refuse 陆续
        # 进了池，这行字没人改，屏幕上还在说"拿不到"：它正在池里跑。
        # 一句说反了的话比没说更坏，读的人会照着它判断覆盖范围。
        skipped = pool["total"] - pool["usable"]
        why = ""
        if skipped:
            bits = [f"排除 {skipped} 条"]
            if patrol.EXCLUDE_IDS:
                bits.append("按题号 " + "/".join(sorted(patrol.EXCLUDE_IDS)))
            if patrol.EXCLUDE_TYPE:
                bits.append(f"{patrol.EXCLUDE_TYPE}题单跑缺上文")
            why = "（" + "；".join(bits) + "）"
        print(f"  题面：池 {pool['total']} 条 · 回归可用 {pool['usable']} 条{why}")
    for it in rep.extra.get("patrol_items", []):
        # 过不过看 passed（题面声明的 expect_intent），不看 usable：
        # 「信息不全」的题追问是通过，标成红会让人去修模型，而模型是对的。
        mark = "ok " if it.get("passed", it["usable"]) else "红 "
        tag = " 追问" if it.get("intent") == "clarify" else ""
        print(f"  {mark}{it['id']:>3} · {it['status']:<12} {it['elapsed_s']:>5.1f}s{tag} · {it['headline']}")
        if it["error"]:
            last = it["error"].splitlines()[-1] if it["error"].splitlines() else it["error"]
            print(f"           {last}")
        # 引用口径没过时那句人话，必须和这条红印在一起（D-93）。
        # 只写进台账等于没写：会去翻台账的人，已经不是被这行红挡住的那个人了。
        if it.get("cite_note"):
            print(f"           引用：{it['cite_note']}")
    if rep.target:
        t = rep.target
        print(f"  挑中：{t.get('title')}")
        print(f"  判据：{t.get('check_id')} · 上次活动 {t.get('last_seen')}")
    if rep.result:
        o = rep.result.outcome
        print(f"  结论：{o.status.value} · {o.headline}")
        print(f"  用时：{o.elapsed_s:.1f}s")
        if a.from_prompts:
            # 回归是十七条拼成一条结论，逐条的引用要加总后再算比率（见 patrol_cite）。
            pc = rep.extra.get("patrol_cite") or {}
            if pc.get("with_cite"):
                rate = (f"{pc['rate']*100:.1f}%" if pc.get("rate") is not None
                        else "分母为 0")
                print(f"  引用：{pc['items']} 条里 {pc['with_cite']} 条回传；"
                      f"合计 {pc['cited_ok']}/{pc['qty']} 条成立（{rate}）")
            else:
                print(f"  引用：{pc.get('items', 0)} 条都没回传 quote 统计")
            # 轮级只印「3/18 成立」时，读的人分不出这是"三条数没出处"还是
            # "十八条全没出处、其中三条碰巧对上了"。点名（D-93）：哪几条被引用
            # 这一项判红。比率与名单必须同屏，否则名单会被当成另一轮的账。
            if pc.get("cite_fail_n"):
                ids = "、".join(str(x.get("id")) for x in pc["cite_fail"])
                print(f"  引用不过：{pc['cite_fail_n']} 条（{ids}）· 逐条原因见上")
        else:
            print(f"  引用：{o.cite or '未回传'}")
        if o.trace_id:
            print(f"  轨迹：{o.trace_id}")
        if o.error:
            print(f"  错误：{o.error.splitlines()[-1] if o.error.splitlines() else o.error}")
    if rep.alert_id:
        print(f"  写回：gov_alert.alert_id={rep.alert_id}"
              f"（{'新建' if rep.is_new else '更新'}）" + (" · dry-run 已回滚" if a.dry_run else ""))
    if rep.verdict:
        print(f"  归因：{rep.verdict}" + (f" · 台账 run_id={rep.run_id}" if rep.run_id else ""))
    if rep.note:
        print(f"  说明：{rep.note}")
    print(f"退出码 {rep.exit_code}")
    return int(rep.exit_code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
