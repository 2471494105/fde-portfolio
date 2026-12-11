"""跑一轮定时自动诊断，或不落库演练一遍。

用法：
    python -X utf8 scripts/autodiag.py --once
    python -X utf8 scripts/autodiag.py --dry-run
    python -X utf8 scripts/autodiag.py --once --dsn=postgresql://...

退出码与 `app/autodiag/contract.py` 的 `ExitCode` 一致：
0 正常 / 1 要人看 / 2 自身出错 / 3 环境不满足，拒跑。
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
    ap = argparse.ArgumentParser(description="定时自动诊断：巡检红了就跑一次根因判断")
    ap.add_argument("--once", action="store_true", help="跑一轮（默认，显式写出来便于日志搜）")
    ap.add_argument("--dry-run", action="store_true", help="照常诊断但回滚，不落库")
    ap.add_argument("--dsn", default="", help="覆盖 FDE_CLIENT_DSN（fde_client 库）")
    a = ap.parse_args(argv)

    _load_dotenv(ROOT / ".env")

    from app.autodiag.runner import run_once

    rep = run_once(a.dsn or None, dry_run=a.dry_run)

    print(f"自动诊断 · {rep.status}")
    if rep.target:
        t = rep.target
        print(f"  挑中：{t.get('title')}")
        print(f"  判据：{t.get('check_id')} · 上次活动 {t.get('last_seen')}")
    if rep.result:
        o = rep.result.outcome
        print(f"  结论：{o.status.value} · {o.headline}")
        print(f"  用时：{o.elapsed_s:.1f}s · 引用 {o.cite or '未回传'}")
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
