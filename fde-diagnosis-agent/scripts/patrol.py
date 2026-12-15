#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一条命令跑完一次巡检：三道判据 → 事件 → 页面数字。

为什么要有这个入口
----------------
到 T23 为止演示要敲四条命令（三条判据 + 一次扫描），顺序错了事件会基于旧台账。
「简易操作」不是把步骤藏起来，而是**把顺序写成代码**：先判据、后事件、再自检，
每一步失败都停在那儿并说清楚，而不是接着往下跑出一堆看起来正常的数字。

用法
----
    python -X utf8 scripts/patrol.py              # 跑巡检（默认不外发，只落投递箱）
    python -X utf8 scripts/patrol.py --quiet      # 只打结论行
    python -X utf8 scripts/patrol.py --webhook=https://... --channel=feishu

退出码：0 巡检完成且无新增事件 / 1 有新增事件需要人处理 / 2 有判据或扫描自身出错
"""

from __future__ import annotations

import subprocess
import sys
import os
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
# 崩了要把这一轮落进台账（app/ds/runlog.py），脚本入口得能 import 到仓库根
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

CHECKS = [
    ("station_contract", "工位归属判据 I/J", "check_station_contract.py"),
    ("status_policy", "口径判据 A–H", "check_status_policy.py"),
    ("defect_fields", "缺陷字段判据 K", "check_defect_fields.py"),
    # 契约与值域两道判据早就有，但只打在终端上；T26 由 collect_issues 把结果落成台账，
    # 中控台才会多出「隔离区」「值域」两类事件。判据本身没搬进来，避免第二套实现。
    ("data_contract+source_values", "契约/隔离区 + 源端值域（接线）", "collect_issues.py"),
    # T27：报警闭环。判据进了巡检，才不会「不上中控台就静默」——
    # 一条命令跑不到它，页面上那一行就永远是上一轮的。
    ("alarm_ack", "报警闭环判据 L", "check_alarm_ack.py"),
    # T28：源端结构漂移（S1–S4）。原来它不落台账、也不进巡检，跑到绿也没人知道跑过，
    # 页面上那一行永远写「未跑」——判据不进巡检就等于不存在。
    ("source_schema", "源端结构判据 S1–S4", "check_source_schema.py"),
    # T32：数据新鲜度（F1 陈旧 / F2 未来）。页面早就显示「陈旧 4 表」，但那是 KPI：看得见不响。
    # 清单原来只活在 mock-mes 的 obs.py 里，这里改成两边读同一份 freshness_map.json；
    # 判据只落台账、**故意不进事件流**（静态样本会让它常红，理由见 DOC-72 第七节）。
    ("freshness", "数据新鲜度判据 F1–F2", "check_freshness.py"),
    # T34：跨表引用一致性（判据 M）。前三类都在看「一张表内部对不对」，这一条看「join 得起来吗」：
    # 缺陷记录说设备是 CX-999，主数据里根本没有这台机器——单看那张表每一列都填了。
    # 已确认是「两套叫法」的字段（工单 1号工位 vs 产线A-01、缺陷批次 vs 检验批）**不比对**，
    # 原因写进台账 not_compared，字面对齐会造 60 条假红。
    ("ref_integrity", "跨表引用判据 M", "check_ref_integrity.py"),
]


def run_one(rel: str, extra: list[str], quiet: bool, timeout: int = 180) -> tuple[int, str, float]:
    """跑一个判据脚本。返回 (退出码, 末行/错误, 耗时秒)。

    超时为什么必须在这里捕获（2026-11-29 修）：
    `subprocess.run(timeout=...)` 抛的 `TimeoutExpired` 原先没人接，会一路冒到 main，
    整个巡检带 traceback 死掉，退出码是 Python 默认的 1——而 1 在这个脚本里的含义是
    「有新增事件，结论正常」。也就是说：一条判据卡住，巡检既不报「自身出错」，
    也不跑后面 7 条，却对外宣告了一个看起来正常的退出码。
    现在改成 2（脚本自己约定：2 = 自身出错，既不是红也不是绿），并且**继续跑后面的判据**——
    这正是 `_patrol` 那句「不因上一条红就停」原本的意图。
    """
    t0 = time.time()
    cmd = [PY, "-X", "utf8", os.path.join(ROOT, "scripts", rel), *extra]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        last = [ln for ln in out.splitlines() if ln.strip()][-1:] if out else []
        msg = f"超时 {timeout}s 未完成（进程已终止）"
        if last:
            msg += f"，最后一行：{last[0].strip()[:160]}"
        if not quiet:
            for ln in out.splitlines():
                print("    " + ln)
        return 2, msg, time.time() - t0

    out = (p.stdout or "").strip()
    tail = [ln for ln in out.splitlines() if ln.strip()][-1:] if out else []
    if not quiet:
        for ln in out.splitlines():
            print("    " + ln)
    err = (p.stderr or "").strip() + ("\n" if p.stderr else "") + (tail[0] if tail else "")
    return p.returncode, err, time.time() - t0


def take_lock(path: str, ttl: int) -> tuple[bool, str]:
    """单实例锁：定时任务和「人手动跑一次」撞车时，后来的那个直接让路。

    为什么需要：T28 之后巡检不再只由人触发（计划任务每 30 分钟一次）。两次
    同时跑会写两行台账、把 seen_count 一次推两轮，页面上的「多久没人动」就失真了。
    锁文件里写 pid 与时间；超过 ttl 秒视为上一位已经崩了，允许抢（不许因为一次
    崩溃就永久不再巡检）。
    """
    import time as _t

    p = Path(path)
    if p.exists():
        try:
            age = _t.time() - p.stat().st_mtime
            if age < ttl:
                body = p.read_text(encoding="utf-8").strip()
                return False, f"上一次还在跑（{age:.0f}s < ttl {ttl}s，锁内容 {body or '空'}）"
        except OSError:
            pass
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"pid={os.getpid()} at={_t.strftime('%Y-%m-%d %H:%M:%S')}", encoding="utf-8")
    return True, ""


def _default_lock_ttl(check_timeout: int) -> int:
    """最坏一轮的总耗时上界，用作锁的默认 TTL。

    约束来源：每个 `CHECKS` 条目各卡满一次 `check_timeout`，再加最后那次
    事件扫描（`run_one("raise_alerts.py")`）。`CHECKS` 里「data_contract+source_values」
    是**一个脚本产两个 check_id**，所以按脚本数算，不按 check_id 数算。

    为什么单独一个函数：原来 900 是硬编码，和「8×180」从来没有被写在一起对过，
    最坏路径上锁先过期，第二个巡检能合法抢进来，两轮同时写台账
    （《谁在看着闸》§5）。抽成函数后 `tests/test_patrol_lock.py` 能直接算它，
    不用跑一遍 main 去反推。

    失效条件（任一成立，这个乘法就不再覆盖最坏路径）：
    ① 巡检改成并发跑判据——要按最长路径重算，不是求和；
    ② `CHECKS` 里出现会自己 spawn 子进程的脚本；
    ③ `_patrol` 里新增了 `run_one` 调用而这里没跟着 +1。
    显式 `--lock-ttl=` 走另一条路，不与 `check_timeout` 联动（反证要用）。
    """
    return (len(CHECKS) + 1) * check_timeout


def main(argv: list[str]) -> int:
    quiet = "--quiet" in argv
    extra: list[str] = []
    lock_file = os.path.join(ROOT, "logs", "patrol.lock")
    # 默认 TTL 由 `_default_lock_ttl` 现算（见那里的约束与失效条件）；
    # `--lock-ttl=` 显式给了就按给定的来。原来这里是硬编码 900，覆盖不了最坏一轮。
    lock_ttl = None
    # 单条判据的超时。实测 8 道合计 12 s、最慢单条 14.2 s（edge 渲染那条在 mock-mes 侧，
    # 这里最快），180 s 约 12 倍余量；原来是 300 s（25 倍），人手动跑时卡住要干等 5 分钟。
    # 可配：`--check-timeout=1` 就是用来反证「超时会不会被正确报成 exit=2」的。
    check_timeout = 180
    for a in argv:
        if a.startswith("--webhook=") or a.startswith("--channel=") or a.startswith("--dsn="):
            extra.append(a)
        elif a.startswith("--lock-file="):
            lock_file = a.split("=", 1)[1]
        elif a.startswith("--lock-ttl="):
            lock_ttl = int(a.split("=", 1)[1])
        elif a.startswith("--check-timeout="):
            check_timeout = int(a.split("=", 1)[1])
    if lock_ttl is None:
        lock_ttl = _default_lock_ttl(check_timeout)

    got, why = take_lock(lock_file, lock_ttl)
    if not got:
        print(f"[skip] 本次不跑：{why}")
        print("       定时任务与手动巡检撞车时这样让路，避免一次巡检写两行台账。")
        return 75
    try:
        return _patrol(quiet, extra, check_timeout)
    finally:
        Path(lock_file).unlink(missing_ok=True)


def _record_crash(check_ids: list[str], code: int, secs: float, tail: str) -> None:
    """把「这一步跑挂了」写进运行台账。写不进去只说一句，不改这一轮的结论。

    为什么必须写（2026-12-11 补）：`plan_transition` 早就有 `status == 'error'`
    分支，标题就叫「判据自己跑挂了」。但巡检崩的时候**什么都不落库**，
    那条分支从来没有被喂过一次数据。于是：

    - 判据崩了 → 台账没有新行 → 它的 `ran_at` 只是变旧 → 24 小时后被报成
      「N 小时没复跑」。**崩和迟到是两件事**，前者不会自己好，后者会。
    - `raise_alerts.py` 自己崩了 → `alert_sweep` 那行没人写 → 而检测它的就是它自己。
      哨兵的水位必须由看着它的人来写，否则哨兵一倒，水位就永远停在最后一次。

    写失败（库不通）是允许的：那时本来就报不出去。但**不许静默**——打一行，
    让人知道这一轮的"自身出错"只落在退出码里。
    """
    try:
        from app.ds import red_items as dsred
        from app.ds import runlog

        for cid in check_ids:
            runlog.record(
                cid, "error", 0, int(secs * 1000), dataset=None,
                details={"error": f"exit={code}", "tail": tail[-400:],
                         # 逐项身份（K-20）：判据自己崩了，红 0 —— 这一维明确是空，
                         # 不是「没写」。读侧据此才敢说「这一轮清了什么」。
                         **dsred.payload([])},
            )
    except Exception as e:  # noqa: BLE001 —— 库不通时不能再把巡检弄挂一次
        print(f"[!] 「{'+'.join(check_ids)}」的 error 没写进台账"
              f"（{type(e).__name__}: {e}）——这一轮的自身出错只留在退出码里")


def _patrol(quiet: bool, extra: list[str], timeout: int = 180) -> int:
    crashed = False
    for check_id, label, script in CHECKS:
        code, tail, secs = run_one(script, [], quiet, timeout)
        # 判据自己约定：0 绿 / 1 红（预期内）/ 2+ 自身出错（不许当红也不许当绿）
        if code >= 2:
            crashed = True
            print(f"[崩] {check_id}（{label}） · {secs:.1f}s · exit={code}：{tail[-400:]}")
            # 一个脚本产两个 check_id 的（data_contract+source_values）两个都记：
            # 崩的是脚本，但它让两道判据都成了盲区。
            _record_crash(check_id.split("+"), code, secs, tail)
            continue
        tag = "红" if code == 1 else "绿"
        # 接线那一步含两道判据：1 = 有红或有黄，不能只念「红」
        if "+" in check_id and code == 1:
            tag = "红/黄"
        print(f"[{tag}] {check_id}（{label}） · {secs:.1f}s")

    print("— 判据跑完，开始扫描事件 —")
    code, tail, secs = run_one("raise_alerts.py", extra, quiet, timeout)
    new_events = 0
    if code >= 2:
        crashed = True
        print(f"[崩] 事件扫描 · {secs:.1f}s · exit={code}：{tail[-400:]}")
        # 哨兵的哨兵：`alert_sweep` 的正常水位是 raise_alerts 自己写的，
        # 它一崩就永远不写。这里由巡检补一行，才破得掉这个自指。
        _record_crash(["alert_sweep"], code, secs, tail)
    else:
        print(f"[·] 事件扫描 · {secs:.1f}s")
        new_events = 1 if code == 1 else 0
        sweep_line = [ln for ln in tail.splitlines() if "扫描自检" in ln]
        if sweep_line:
            print("    " + sweep_line[-1])

    print("")
    print(f"巡检完成：判据 {len(CHECKS)} 道 · 事件扫描 {'有新增，需人处理' if new_events else '无新增'} · "
          f"{'出现自身错误，结论不可信' if crashed else '中控台 http://127.0.0.1:8021/console 已可看'}")
    if crashed:
        return 2
    return 1 if new_events else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
