"""编排：拿锁 → 清孤儿 → 挑一条 → 诊断 → 复核 → 写回 → 关自己 → 放锁。

退什么码
--------
- `0` 正常：跑完且结论可用 / 没有待诊断的活事件 / 锁被占（让路也是正常）
- `1` 要人看：诊断 error / timeout / blocked / insufficient，或诊断期间目标已归零
- `2` 自身出错：连库失败、SQL 失败等（与 `patrol.py` 的 2 = 自身出错同义）

`0` 里包含「锁被占」是有意的：定时任务和手动跑撞车时后来的那个让路，
这在语义上不是错误。把让路报成红，会让人以为系统坏了。

锁为什么自己一把
----------------
不复用 `patrol.py` 的锁文件：那把锁的 TTL 是 900 s，因为巡检要跑 5 组判据
（每组上限 180 s）。autodiag 只跑 1 条诊断（硬上限 60 s），两者共用一把锁的
后果是——巡检刚持锁 15 分钟，autodiag 在这期间一次都跑不了；或者反过来
autodiag 崩了留下的锁把巡检挡 5 分钟。**锁的 TTL 必须与自己的最长运行时间同量级**，
这就是 B-04「锁 TTL 没跟着变长」的反面：不是照抄别人的值，而是各算各的。

锁还要**跑完就放**：只靠 TTL 会出一个很难查的错——定时周期比 TTL 短时，
上一轮早跑完了，下一轮到点却被自己留下的锁挡成 `locked`，看起来像「系统没在干活」。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app.autodiag import prompt, sample, sink, source
from app.autodiag.diagnose import DIAG_TIMEOUT_S, agent_diagnose
from app.autodiag.contract import DiagOutcome, DiagResult, DiagStatus
from app.autodiag.judge import assert_not_false_green

# 自己那把锁的 TTL（秒）。
# 依据：DIAG_TIMEOUT_S(60) + 写回与连库重试的余量，取 5 倍。
# 为什么不是 patrol 的 900：见模块 docstring。
# 失效条件：DIAG_TIMEOUT_S 被调大时，这个值必须一起跟着调（B-04），
#           否则会出现「上一轮还在跑、下一轮已抢锁」的双跑。
# 它只是崩溃保护；正常结束会删锁。
LOCK_TTL_S = 300

# 一轮最多诊断几条。演示定 1：一条够让中控台出现结论，也够让「超时/失败」
# 这类慢路径在演示里可控。
# 放宽前先按 B-08 算成本：单条 token 量 × 条数 × 频次，没有计价口径就别放宽。
MAX_PER_RUN = 1

# 事件在哪个库：`fde_client`。与 `raise_alerts.py:41` 同源，变量名也一致，
# 免得有人以为 autodiag 用的是 agent 那个 `fde_rag`。
DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5432/fde_client"

_LOCK_PATH = Path(__file__).resolve().parents[2] / "data" / "autodiag.lock"


@dataclass
class RunReport:
    """一轮的账。脚本把它打成中文行，测试直接断言字段。"""

    status: str                      # ok / no_candidate / locked / stale / failed
    exit_code: int
    note: str = ""
    target: dict | None = None
    result: DiagResult | None = None
    alert_id: int | None = None
    is_new: bool = False
    closed_own: int = 0
    # 本轮开始时清掉的孤儿事件数（目标已关、自己还开着的旧结论）
    orphans: int = 0
    extra: dict = field(default_factory=dict)


def _dsn(dsn: str | None) -> str:
    return dsn or os.environ.get("FDE_CLIENT_DSN", DEFAULT_DSN)


def _take_lock(path: Path, ttl: int) -> tuple[bool, str]:
    """单实例锁。文件里不写业务状态，只写 pid 与时间，便于人看出来是谁卡的。

    TTL 只防「上一位崩了」；**正常跑完要删锁**（`run_once` 的 finally 做）。
    只靠 TTL 会出一个很难查的错：定时周期比 TTL 短时，上一轮早就跑完了，
    下一轮到点却被自己留下的锁挡成 `locked`——看起来像「系统没在干活」。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            age = time.time() - path.stat().st_mtime
            if age < ttl:
                body = path.read_text(encoding="utf-8").strip()
                return False, f"上一轮还在跑（{age:.0f}s < ttl {ttl}s，锁 {body or '空'}）"
        except OSError:
            pass
    path.write_text(
        f"pid={os.getpid()} at={time.strftime('%Y-%m-%d %H:%M:%S')}", encoding="utf-8"
    )
    return True, ""


def _release_lock(path: Path) -> None:
    """只删自己拿到的锁。删不掉不算错——TTL 会兜住。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _conn(dsn: str):
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(dsn, row_factory=dict_row)


def run_once(dsn: str | None = None, *, dry_run: bool = False,
             diagnose=None, now: datetime | None = None,
             lock_path: Path | None = None) -> RunReport:
    """跑一轮。

    `diagnose` 可注入，测试用它替换真模型；`dry_run` 会照常诊断但回滚，
    用于「只看结论不落库」的演练（也因此不拿锁、不清孤儿——它不改库）。
    """
    now = now or datetime.now(timezone.utc)
    path = lock_path or _LOCK_PATH

    got_lock = False
    if not dry_run:
        got_lock, why = _take_lock(path, LOCK_TTL_S)
        if not got_lock:
            return RunReport(status="locked", exit_code=0, note=why)

    try:
        return _run_locked(dsn, dry_run=dry_run, diagnose=diagnose, now=now)
    finally:
        if got_lock:
            _release_lock(path)


def _run_locked(dsn: str | None, *, dry_run: bool, diagnose, now: datetime) -> RunReport:
    try:
        conn = _conn(_dsn(dsn))
    except Exception as exc:  # noqa: BLE001 — 连不上就是 2，不能装成没问题
        return RunReport(status="failed", exit_code=2,
                         note=f"连库失败：{type(exc).__name__}: {exc}")

    try:
        # 开跑先清孤儿：目标在两次运行之间被别人关掉的，那条诊断结论已经失效，
        # 但 pick 不会再挑它，不主动关就会永远挂在中控台上（B-05 的反面）。
        orphans = 0
        if not dry_run:
            orphans = sink.close_orphans(conn, now)
            if orphans:
                conn.commit()

        ran = 0
        while ran < MAX_PER_RUN:
            event = source.pick(conn)
            if event is None:
                note = "没有待诊断的活事件" if ran == 0 else f"本轮已诊断 {ran} 条，无更多候选"
                return RunReport(status="no_candidate" if ran == 0 else "ok",
                                 exit_code=0, note=note, orphans=orphans)

            # 先把「判据红了」落到一台具体设备：agent 的诊断入口是单台设备，
            # 没设备号它会降级成追问（`app/graph/nodes.py:295`），整轮等于没诊断。
            hit = sample.device_of(conn, event)
            if hit:
                device, why = hit
                outcome = agent_diagnose(prompt.to_prompt(event, device, why),
                                         invoke=diagnose)
            else:
                # 落不到设备就不调模型：省一次调用，也免得它反问出一个假结论。
                device, why = "", ""
                outcome = DiagOutcome(
                    status=DiagStatus.INSUFFICIENT,
                    headline="事件里的样本行落不到单台设备，没有诊断对象",
                    error="no_device: gov_check_run.details 里没有能 join 出设备号的样本",
                )
            # 假绿闸：非 ok 态的 headline 不许写「无异常」（B-06）。
            # 它抛 ValueError 就让它抛——那是代码 bug，不能写进库。
            assert_not_false_green(outcome)

            result = DiagResult(
                target_dedup_key=event["dedup_key"],
                target_check_id=event["check_id"],
                target_title=event["title"],
                outcome=outcome,
                device=device,
                device_evidence=why,
            )

            # 复核：诊断这几秒/几十秒里，巡检可能已经把目标关掉了。
            if not source.is_alive(conn, event["dedup_key"]):
                closed = sink.close_own(
                    conn, event["dedup_key"], now,
                    "目标事件在诊断期间已归零，本条结论不再适用",
                )
                if dry_run:
                    conn.rollback()
                else:
                    conn.commit()
                return RunReport(
                    status="stale", exit_code=1, target=event, result=result,
                    closed_own=closed, orphans=orphans,
                    note="目标在诊断期间已归零；结论未落库，已关掉自己的旧事件",
                )

            alert_id, is_new = sink.write(conn, result, now)
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
            ran += 1
            return RunReport(
                status="ok", exit_code=0 if outcome.usable else 1,
                target=event, result=result, alert_id=alert_id,
                is_new=is_new, orphans=orphans,
                note=("诊断完成，结论已写回" if not dry_run else "dry-run：已诊断，未落库"),
            )
        return RunReport(status="ok", exit_code=0, note=f"本轮已诊断 {ran} 条", orphans=orphans)
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return RunReport(status="failed", exit_code=2,
                         note=f"运行出错：{type(exc).__name__}: {exc}")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
