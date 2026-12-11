"""编排：探环境 → 拿锁 → 挑一条 → 诊断 → 复核 → 写回 → 记账 → 放锁。

这一层只按顺序调用，不含业务判断：判 env 是 `probe` 的事，判五态是 `judge` 的事，
判台账状态是 `ledger` 的事。它的行数应该随模块数增长，不随规则增长——涨了就说明规则漏进来了。

退什么码（`contract.ExitCode`）
------------------------------
- `OK = 0`：跑完且结论可用 / 没有待诊断的活事件 / 锁被占（让路也是正常）
- `NEEDS_HUMAN = 1`：诊断 error / timeout / blocked / insufficient，或诊断期间目标已归零
- `REFUSED = 3`：**环境没起，拒跑**。不写 fail、不推事件，台账留 `error + verdict=env`
- `BUG = 2`：自身异常（SQL 失败、代码 bug、台账写不进去）

`REFUSED` 与 `BUG` 必须分开：前者要人去修环境，后者要人去修代码。混成一个码，
值班人看到红只能猜——这正是 DOC-151 要堵的「把环境没起记成模型退化」。

锁为什么自己一把
----------------
不复用 `patrol.py` 的锁文件：那把锁的 TTL 是 900 s，因为巡检要跑 5 组判据
（每组上限 180 s）。autodiag 只跑 1 条诊断，两者共用一把锁的后果是——
巡检刚持锁 15 分钟，autodiag 在这期间一次都跑不了；或者反过来 autodiag 崩了
留下的锁把巡检挡 5 分钟。

锁还要**跑完就放**：只靠 TTL 会出一个很难查的错——定时周期比 TTL 短时，
上一轮早跑完了，下一轮到点却被自己留下的锁挡成 `locked`，看起来像「系统没在干活」。

台账为什么在锁外写
------------------
`ledger.record` 自己开连接、自己提交。放在 `run_once` 的末尾、锁释放之后，
是为了让「跑完」和「记上账」分成两步：诊断本身成功了但台账没写进去，
不能把整轮当成没跑；反过来，台账写进去了诊断崩了，也要能从台账看出来。
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app.autodiag import ledger, probe, prompt, sample, sink, source
from app.autodiag.contract import (
    SELF_CHECK_ID,
    DiagOutcome,
    DiagResult,
    DiagStatus,
    ExitCode,
)
from app.autodiag.diagnose import DIAG_TIMEOUT_S, agent_diagnose
from app.autodiag.judge import assert_not_false_green

# 自己那把锁的 TTL（秒）。
# 依据：DIAG_TIMEOUT_S × 5——诊断硬上限 60 s，留写回与连库重试的余量。
# 为什么是乘法不是常数：DOC-152 第五节要求「两个必须同步的常量写成推导关系」，
#   原先这里写死 300 再加一段「DIAG_TIMEOUT_S 调大时必须一起调」的注释，
#   注释不会红，表达式会跟着变。
# 失效条件：DIAG_TIMEOUT_S 被调大时锁会一起变长，这是想要的；但若诊断条数
#   （MAX_PER_RUN）将来大于 1，TTL 必须改成 DIAG_TIMEOUT_S × MAX_PER_RUN × 5。
LOCK_TTL_S = int(DIAG_TIMEOUT_S * 5)

# 一轮最多诊断几条。演示定 1：一条够让中控台出现结论，也够让「超时/失败」
# 这类慢路径在演示里可控。
# 放宽前先按 B-08 算成本：单条 token 量 × 条数 × 频次，没有计价口径就别放宽。
MAX_PER_RUN = 1

# 事件在哪个库：`fde_client`。与 `raise_alerts.py` / `runlog.py` 同源，
# 从 runlog 取而不是再写一遍字面量——两处各写一遍，改一处忘一处就是把两个库指叉。
from app.ds.runlog import CLIENT_DSN as DEFAULT_DSN  # noqa: E402

_LOCK_PATH = Path(__file__).resolve().parents[2] / "data" / "autodiag.lock"


@dataclass
class RunReport:
    """一轮的账。脚本把它打成中文行，测试直接断言字段。"""

    status: str                      # ok / no_candidate / locked / stale / refused / failed
    exit_code: int
    note: str = ""
    target: dict | None = None
    result: DiagResult | None = None
    alert_id: int | None = None
    is_new: bool = False
    # 台账写进去的 run_id；dry-run 或写失败时为 None
    run_id: int | None = None
    # 这一轮的归因：ok / model / env / bug / no_work
    verdict: str = ""
    # 兼容旧调用方：自动关单已撤（DOC-151），这两个字段恒 0，下一批删。
    closed_own: int = 0
    orphans: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def red_count(self) -> int:
        """这一轮落了几条红。可用结论才是红，amber 不算。"""
        return 1 if (self.result is not None and self.result.outcome.usable) else 0


def _dsn(dsn: str | None) -> str:
    return dsn or os.environ.get("FDE_CLIENT_DSN", DEFAULT_DSN)


def _take_lock(path: Path, ttl: int) -> tuple[bool, str]:
    """单实例锁。文件里不写业务状态，只写 pid 与时间，便于人看出来是谁卡的。

    TTL 只防「上一位崩了」；**正常跑完要删锁**（`run_once` 的 finally 做）。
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
             lock_path: Path | None = None,
             record=None, env_probe=None) -> RunReport:
    """跑一轮。

    `diagnose` / `record` / `env_probe` 可注入，测试用它替换真模型、真台账、真探测；
    `dry_run` 会照常诊断但回滚，用于「只看结论不落库」的演练（也因此不拿锁、不记账）。
    """
    now = now or datetime.now(timezone.utc)
    path = lock_path or _LOCK_PATH
    t0 = time.perf_counter()

    got_lock = False
    if not dry_run:
        got_lock, why = _take_lock(path, LOCK_TTL_S)
        if not got_lock:
            return RunReport(status="locked", exit_code=ExitCode.OK, note=why)

    try:
        rep = _run_locked(dsn, dry_run=dry_run, diagnose=diagnose, now=now,
                          env_probe=env_probe)
    finally:
        if got_lock:
            _release_lock(path)

    if not dry_run:
        _write_ledger(rep, dsn, t0, record)
    return rep


def _refuse(why: str, detail: dict) -> RunReport:
    """环境不满足：拒跑。不推事件，也不写 fail——只让台账留一行。"""
    return RunReport(
        status="refused", exit_code=ExitCode.REFUSED, verdict="env",
        note=f"环境不满足，拒跑：{why}", extra={"env": detail},
    )


def _run_locked(dsn: str | None, *, dry_run: bool, diagnose, now: datetime,
                env_probe) -> RunReport:
    env_dsn = _dsn(dsn)

    # 1. 先探环境。探不通就拒跑，绝不把空结果当「没有红」。
    env = (env_probe or probe.probe)(env_dsn)
    if not env.ok:
        return _refuse("；".join(env.failed), env.detail)

    # 2. 连库。连不上仍是 env：探针刚过、这里失败，说明是瞬间断连，同样不该算模型的事。
    try:
        conn = _conn(env_dsn)
    except Exception as exc:  # noqa: BLE001
        return _refuse(f"连库失败：{type(exc).__name__}: {exc}", {})

    try:
        event = source.pick(conn)
        if event is None:
            return RunReport(status="no_candidate", exit_code=ExitCode.OK,
                             verdict="no_work", note="没有待诊断的活事件")

        # 先把「判据红了」落到一台具体设备：agent 的诊断入口是单台设备，
        # 没设备号它会降级成追问（`app/graph/nodes.py`），整轮等于没诊断。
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

        # 3. 复核：诊断这几秒/几十秒里，巡检可能已经把目标关掉了。
        #    结论不落库——但**也不关自己那条**（DOC-151：关单归人）。
        if not source.is_alive(conn, event["dedup_key"]):
            if dry_run:
                conn.rollback()
            return RunReport(
                status="stale", exit_code=ExitCode.NEEDS_HUMAN, verdict="no_work",
                target=event, result=result,
                note="目标在诊断期间已归零；结论不落库，历史结论保留待人认领",
                extra={"stale": True},
            )

        alert_id, is_new = sink.write(conn, result, now)
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        # 归因：能用的结论算 ok；没落上设备（模型根本没被调过）单列 no_device；
        # 其余不可用的才是模型自己的问题。把 no_device 记成 model 是撒谎。
        if outcome.usable:
            verdict = "ok"
        elif not device and outcome.status is DiagStatus.INSUFFICIENT:
            verdict = "no_device"
        else:
            verdict = "model"
        return RunReport(
            status="ok",
            exit_code=ExitCode.OK if outcome.usable else ExitCode.NEEDS_HUMAN,
            verdict=verdict,
            target=event, result=result, alert_id=alert_id, is_new=is_new,
            note=("诊断完成，结论已写回" if not dry_run else "dry-run：已诊断，未落库"),
        )
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return RunReport(status="failed", exit_code=ExitCode.BUG, verdict="bug",
                         note=f"运行出错：{type(exc).__name__}: {exc}")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _write_ledger(rep: RunReport, dsn: str | None, t0: float, record) -> None:
    """记一行台账。这里不抛：写失败要写进 note 并把退出码升成 BUG，不能吞掉。"""
    if rep.status == "locked":
        return
    detail = {
        "alert_id": rep.alert_id,
        "target": (rep.target or {}).get("dedup_key"),
        "device": (rep.result.device if rep.result else ""),
        "trace_id": (rep.result.outcome.trace_id if rep.result else ""),
        "status": rep.status,
    }
    detail.update(rep.extra)
    try:
        fn = record or ledger.record
        rep.run_id = fn(
            verdict=rep.verdict or "no_work",
            duration_ms=int((time.perf_counter() - t0) * 1000),
            red_count=rep.red_count,
            details=detail,
            dsn=_dsn(dsn),
        )
    except Exception as exc:  # noqa: BLE001 — 不吞：改成 note + BUG 退出码
        rep.exit_code = ExitCode.BUG
        rep.note = (rep.note + "；" if rep.note else "") + f"台账写入失败：{exc}"
        print(f"[autodiag] 台账写入失败（{SELF_CHECK_ID}）：{exc}", file=sys.stderr)
