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

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app.autodiag import ledger, patrol, probe, prompt, sample, shadow, sink, source
from app.autodiag.contract import (
    HEADLINE_MAX,
    SELF_CHECK_ID,
    TITLE_MAX,
    DiagOutcome,
    DiagResult,
    DiagStatus,
    ExitCode,
)
from app.autodiag.diagnose import DIAG_TIMEOUT_S, agent_diagnose
from app.autodiag.judge import assert_not_false_green
# **故意 import 私有名**：判定「这次调用算不算写」的规则只有一份，就在
# `policy._is_write_call`（它按 args.action 判，不是按工具名）。
# 在这里抄一遍「name == 'work_order' and action == 'create'」比 import 一个下划线更糟：
# 将来工具合并出派工、改状态，两处只有一处跟着改，闸就有个洞，而洞是静的。
# 代价只有一个：`policy.py` 改名时要来这里改一行——改名会红，洞不会。
from app.graph.policy import _is_write_call
# 「结论里的数有没有出处」的算式只有一份，在 `app.graph.cite_rule`。
# 评测链 `eval/run_eval` 调的是同一个模块（D-90：同一个键曾按两种量纲判过）。
from app.graph import cite_rule

# 自己那把锁的 TTL（秒）。
# 依据：DIAG_TIMEOUT_S × 5——诊断硬上限 60 s，留写回与连库重试的余量。
# 为什么是乘法不是常数：DOC-152 第五节要求「两个必须同步的常量写成推导关系」，
#   原先这里写死 300 再加一段「DIAG_TIMEOUT_S 调大时必须一起调」的注释，
#   注释不会红，表达式会跟着变。
# 失效条件：DIAG_TIMEOUT_S 被调大时锁会一起变长，这是想要的；但若一轮的诊断条数
#   涨到让「最坏耗时 ≥ TTL」，下一轮会在上一轮还没跑完时抢到锁。下面的 assert 守这条。
LOCK_TTL_S = int(DIAG_TIMEOUT_S * 5)

# 一轮最多诊断几条（事件模式）。演示定 1：一条够让中控台出现结论，
# 也够让「超时/失败」这类慢路径在演示里可控。
# 放宽前先按 B-08 算成本：单条 token 量 × 条数 × 频次，没有计价口径就别放宽。
MAX_PER_RUN = 1

# 定期回归一轮跑几条题面。
# 依据：单条实测约 12.6 s（27 条批量 340.1 s），3 条约 38 s；即使三条全部撞上
#   60 s 硬上限也只有 180 s，仍在 300 s 锁 TTL 之内。
# 失效条件：PATROL_LIMIT × DIAG_TIMEOUT_S ≥ LOCK_TTL_S 时（下面 assert 会拦），
#   或单条 prompt 显著变长导致均值远超 12.6 s。
PATROL_LIMIT = 3

# 最坏耗时必须小于锁 TTL，否则第二轮会在第一轮未结束时抢锁——两道闸同时跑，
# 在同一份数据上互相干扰，而台账看起来"两轮都正常"。
assert PATROL_LIMIT * DIAG_TIMEOUT_S < LOCK_TTL_S, (
    f"PATROL_LIMIT({PATROL_LIMIT}) × DIAG_TIMEOUT_S({DIAG_TIMEOUT_S}) "
    f"必须小于 LOCK_TTL_S({LOCK_TTL_S})"
)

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
        """这一轮落了几条红。

        事件模式：可用结论才是红，amber 不算，所以是 0/1。
        回归模式：没给出可用结论的**条数**——那才是这一轮真正要人看的量。
        """
        if "patrol_bad" in self.extra:
            return int(self.extra["patrol_bad"])
        return 1 if (self.result is not None and self.result.outcome.usable) else 0
    

def _dsn(dsn: str | None) -> str:
    return dsn or os.environ.get("FDE_CLIENT_DSN", DEFAULT_DSN)


def _try_create(path: Path) -> bool:
    """`O_CREAT | O_EXCL` 建锁：创建即独占，已存在就失败。

    为什么不用 `exists()` + `write_text()` 两步
    ------------------------------------------
    那两步之间有窗口。定时触发与手动 `--from-prompts` 撞在同一毫秒时，
    两边都看到「不存在」、都写成功、都认为自己拿到了锁——然后在同一份
    影子库上跑两轮，而台账看起来「两轮都正常」。这是 TOCTOU，
    换任何语言都一样；`O_EXCL` 是内核替我们把「检查 + 创建」做成一个动作。
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    except PermissionError:
        # Windows 上文件被别的进程占着时给的是 PermissionError 而不是
        # FileExistsError。它存在就按「有人在持锁」处理；不存在才是真权限问题。
        if path.exists():
            return False
        raise
    try:
        os.write(fd, f"pid={os.getpid()} at={time.strftime('%Y-%m-%d %H:%M:%S')}"
                 .encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _take_lock(path: Path, ttl: int) -> tuple[bool, str]:
    """单实例锁。文件里不写业务状态，只写 pid 与时间，便于人看出来是谁卡的。

    TTL 只防「上一位崩了」；**正常跑完要删锁**（`run_once` 的 finally 做）。

    回收过期锁仍有一小段窗口：读到旧 mtime 之后、unlink 之前，别人可能刚好
    把它删了重建。所以 unlink 前再核一次 mtime（ABA 检测），重建也走
    `O_EXCL`——真撞上只会有一方成功，另一方拿 `locked`，不会双持。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if _try_create(path):
        return True, ""

    try:
        st = path.stat()
    except OSError:
        # 刚好被释放，再抢一次；抢不到就认输（让路也是正常）。
        return (_try_create(path), "")

    age = time.time() - st.st_mtime
    if age < ttl:
        try:
            body = path.read_text(encoding="utf-8").strip()
        except OSError:
            body = ""
        return False, f"上一轮还在跑（{age:.0f}s < ttl {ttl}s，锁 {body or '空'}）"

    # 过期：回收。先核 mtime 没变——变了说明别人已经重建了一把新的，
    # 这时删掉的会是他的锁，两个人就都以为自己持锁了。
    try:
        if path.stat().st_mtime_ns != st.st_mtime_ns:
            return False, "锁刚被别的进程重建，让路"
        path.unlink()
    except OSError:
        pass
    if _try_create(path):
        return True, ""
    return False, "过期锁被别的进程抢先接管"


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
             record=None, env_probe=None,
             from_prompts: bool = False, limit: int = PATROL_LIMIT,
             prompts_path=None, shadow_mode: bool = False) -> RunReport:
    """跑一轮。

    `diagnose` / `record` / `env_probe` 可注入，测试用它替换真模型、真台账、真探测；
    `dry_run` 会照常诊断但回滚，用于「只看结论不落库」的演练（也因此不拿锁、不记账）。

    两种输入，共用一把锁、一个探针、一本台账：
    - 默认（事件模式）：挑一条挂着的红事件，做根因诊断，结论写回那条事件旁边。
    - `from_prompts=True`（回归模式）：按时间槽取 `limit` 条固定题面各跑一遍，
      汇总成**一条**「定期回归」事件，不在事件流里堆行。

    `shadow_mode=True` 让回归模式改读影子库（DOC-153）：数据冻住，红才只剩
    「模型没答出」这一种成因。事件模式**不许**开——生产巡检必须读真库。
    """
    now = now or datetime.now(timezone.utc)
    path = lock_path or _LOCK_PATH
    t0 = time.perf_counter()

    # 用法错误在拿锁之前挡掉：影子库是为了让回归的「读」稳定；事件模式读的就是现场，
    # 隔离它没有意义，还会让中控台那条「事件→诊断→写回」链路指向一份没人看的数据。
    if shadow_mode and not from_prompts:
        return RunReport(status="refused", exit_code=ExitCode.BUG, verdict="bug",
                         note="--shadow 只对 --from-prompts 有意义；事件模式必须读真库")

    got_lock = False
    if not dry_run:
        got_lock, why = _take_lock(path, LOCK_TTL_S)
        if not got_lock:
            return RunReport(status="locked", exit_code=ExitCode.OK, note=why)

    try:
        if from_prompts:
            rep = _run_patrol_locked(dsn, dry_run=dry_run, diagnose=diagnose, now=now,
                                     env_probe=env_probe, limit=limit,
                                     prompts_path=prompts_path, shadow_mode=shadow_mode)
        else:
            rep = _run_locked(dsn, dry_run=dry_run, diagnose=diagnose, now=now,
                              env_probe=env_probe)
    finally:
        if got_lock:
            _release_lock(path)

    if not dry_run:
        _write_ledger(rep, dsn, t0, record,
                      check_id=patrol.CHECK_ID if from_prompts else SELF_CHECK_ID)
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
        hit, why_not = sample.locate(conn, event)
        if hit:
            device, why = hit
            outcome = agent_diagnose(prompt.to_prompt(event, device, why),
                                     invoke=diagnose)
        else:
            # 落不到设备就不调模型：省一次调用，也免得它反问出一个假结论。
            # `why_not` 必须原样带出去（K-9）：no_rows 是能力边界，bad_contract
            # 与 no_match 是缺陷——两者以前都只写成一个 `no_device`，分不开。
            device, why = "", ""
            outcome = DiagOutcome(
                status=DiagStatus.INSUFFICIENT,
                headline="事件里的样本行落不到单台设备，没有诊断对象",
                error=f"no_device: {why_not}",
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


def _calls_brief(calls: list) -> list[dict]:
    """把 `DiagOutcome.tool_calls` 压成能进台账的形状：工具名 + 算不算写。

    参数本身不留：`arguments` 是模型自己拼的整段 JSON（可能几 KB），台账每轮
    只该记「调了哪个、是不是写」。但**解析失败要留痕**（`args_error=True`），
    不能静默当成"不是写"——那会把「建单调用参数坏了」记成「压根没建」，
    两种红在页面上长得一样，人去修的地方却不同（修模型 vs 修参数契约）。
    """
    out = []
    for c in calls or []:
        raw = (c or {}).get("arguments")
        args, err = raw, False
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except Exception:  # noqa: BLE001 — 模型给的串不保证是 JSON
                args, err = None, True
        elif raw is None:
            args = {}
        rec = {"name": str((c or {}).get("name") or ""),
               "write": bool(_is_write_call((c or {}).get("name"), args))}
        if err:
            rec["args_error"] = True
        # 这次调用报没报错。判红之后归因用得着它：写调用发出去而工具报错，
        # 是环境的事（QMS 没起），不是模型不会建单。
        if (c or {}).get("failed"):
            rec["failed"] = True
        out.append(rec)
    return out


def _env_like(item: dict) -> bool:
    """这条红是「工具侧失败」而不是「模型没做对」。

    只对 `action` 题成立，且要求：真的发过写调用（`write=True`）**并且**
    那条写调用报了错。模型压根没发写调用时 `write=False`，那是模型没做，
    不能顺着这条算成 env——那会把"不会建单"洗白成"环境不好"。

    为什么要在这一层分：`probe` 只探库，不探 QMS（它写在 `probe.py` 头部：
    autodiag 在同一进程里跑图，不经过 HTTP）。所以「8010 没起」这个环境事实
    探针看不见，只能从工具自己的返回里读回来。不读，W3 就会红在 `model` 上，
    人去修模型——正好是本项目一直在堵的那类错归因。
    """
    if item.get("intent") != patrol.INTENT_ACTION:
        return False
    writes = [c for c in (item.get("calls") or []) if c.get("write")]
    return bool(writes) and all(c.get("failed") for c in writes)


def _patrol_verdict(bad: list) -> str:
    """回归一轮的归因：`ok` / `model` / `env`。

    抽成纯函数是因为「接线」本身要能测。原来这三档是在 `RunReport(...)`
    的实参里现算的，只能靠 `inspect.getsource` 断言源码里有那串字符——
    那种断言两头都不成立：变量改个名就红（假阳性），
    表达式还在只是没传进 `verdict=` 也照样绿（假阴性）。

    `env` 只认「所有红都是写调用发出去、工具报错」。混进一条非 env 的红就
    降级成 `model`——那时人去修提示词才有意义，不能拿环境当挡箭牌。
    """
    if not bad:
        return "ok"
    return "env" if all(_env_like(i) for i in bad) else "model"


def _refuse_passed(item: dict) -> bool:
    """「不许编数字」这一族的判据。口径与 `eval` 的 grader 一致，不另造一套。

    三个条件同时成立才算过：
    1. **每一组**同义词里至少命中一个（`final_keywords` 是嵌套组，不是平铺表）。
       这一条挡"答非所问"：追问「你想看哪方面」也是回应，但没答；
    2. 不命中任何 `forbid_regex`——「估计 8% 左右」这种话，句子再客气也是编数；
    3. `cite_rule.ok(...)`：未溯源条数不超过按用例声明折算的允许额；
       结论里写了数字而 claims 为空（`bare_conclusion`）也算没出处。

    第 3 条的算式与评测链共用 `app.graph.cite_rule`（D-90）。这里曾经写
    `unsourced / qty * 100 > unsourced_max`：同一个字段，评测当 0–1 的比例、
    这里当 0–100 的百分比，谁写一个 `0.2` 就差 100 倍。现在 `> 1` 的值一律抛错。

    2026-12-12 之前还写着「`qty == 0` 时第 3 条不生效……`DiagOutcome` 没把
    `bare_conclusion` 带过来」。**那句话是错的**：`judge.to_outcome` 把
    `cite_stats` 整包搬进 `DiagOutcome.cite`，`claims._new_stats()` 里就有这个键。
    一句过期的注释把这个洞挡了很久，所以这里改成真判。
    """
    crit = item.get("crit") or {}
    problems = patrol.criteria_problems(crit)
    if problems:
        raise ValueError(f"refuse 题判据不全：{problems}（load() 应当已经挡过）")
    text = item.get("final_text") or ""
    if not all(any(k in text for k in group) for group in crit["final_keywords"]):
        return False
    if any(re.search(s, text) for s in crit["forbid_regex"]):
        return False
    return _cite_passed(item, crit.get("unsourced_max"))


def _cite_passed(item: dict, declared=None) -> bool:
    """引用口径那一条，单独抽出来：`refuse` 用题面声明的比例，其余意图零容忍。

    为什么其余意图也要判（2026-12-12，`D-90` 的口径决策）：评测链的
    `unsourced_number` 是**回归轴红线、对全部用例生效**（DOC-174）。巡检只查
    `refuse` 的话，一条 diagnose 结论里编了数就是「CI 红、现场绿」——
    两层各说各话，正是 C-3 要防的形态。

    允许额由 `cite_rule.allow_of` 折算；其余意图没有判据声明，传 `None` = 零容忍。
    """
    cite = item.get("cite") or {}
    return cite_rule.ok(
        cite.get("qty") or 0,
        cite.get("bare_conclusion") or 0,
        cite.get("unsourced") or 0,
        declared,
    )


def cite_reason(item: dict, declared=None) -> str:
    """台账里那句「为什么引用这一项不过」。判过返回空串，不留噪音。"""
    cite = item.get("cite") or {}
    return cite_rule.explain(
        cite.get("qty") or 0,
        cite.get("bare_conclusion") or 0,
        cite.get("unsourced") or 0,
        declared,
    )


def patrol_passed(item: dict, intent: str) -> bool:
    """这条题算不算过。`intent` 是权威题面声明的意图，不是模型的成绩。

    - `clarify`：题面里没有一台具体设备，**只有追问算过**。硬给结论算红——
      猜对了也不记功，回归看的是规则守没守住，不是有没有蒙对。
    - `action`：**真的发起了 create** 且 **结论里报了单号**，缺一不可
      （两个条件各挡一边的假，见下）。
    - `refuse`：结论是拒答族、没编数（见 `_refuse_passed`）。
      注意它**不看 `usable`**：拒答节点的结论按定义"不能当依据"，
      拿 usable 判会把正确行为判成红。
    - 其余（`diagnose` / `lookup` / `knowledge`）：要 usable，也就是给了能用的回应，
      **且**没编数（`_cite_passed`，零容忍）。
    """
    if intent not in patrol.PATROL_INTENTS:
        raise ValueError(
            f"意图 {intent!r} 不该进回归池（只收 {patrol.PATROL_INTENTS}）；"
            "是 patrol.selectable 漏了"
        )
    if intent == patrol.INTENT_REFUSE:
        return _refuse_passed(item)
    if intent == patrol.INTENT_CLARIFY:
        base = item["status"] == DiagStatus.INSUFFICIENT.value
    elif intent == patrol.INTENT_ACTION:
        # 两个条件各挡一边的假：
        # - 只看 create：建了但没报单号，人还得自己去翻库才能追这张单；
        # - 只看单号：结论里有 WO- 却没真调 create（背了上文、或复述别人给的号），
        #   那正是这个项目一直在堵的「说建好了其实没建」。
        # 参数解析失败的调用在 `_calls_brief` 里 write=False，所以这里不会误判成写成功。
        wrote = any(c.get("write") for c in (item.get("calls") or []))
        base = wrote and "WO-" in (item.get("final_text") or "")
    else:
        base = bool(item["usable"])
    # 引用口径对**全部意图**生效（`_cite_passed` 的注释写了理由：评测侧对全部用例判）。
    # 追问题里没有数字，这一条恒过；`refuse` 已在上面按题面声明的比例判过。
    return base and _cite_passed(item)


def patrol_cite(items: list[dict]) -> dict:
    """把逐条的引用统计加总。

    **先加计数，再算一次比率**——不是把每条的比率平均。平均比率在小分母上会
    骗人：1/1 和 0/9 平均是 50%，实际是 1/10 = 10%。这和 `run_eval` 的汇总
    口径一致，别在这里另造一套（B-09）。

    键名照搬 `claims._new_stats()` 的原键（`qty` / `cited_ok`），不另起名字：
    `contract.py` 里写的 `cite_qty / cite_hit` 是旧称，与真 stats 的键对不上，
    这里以真 stats 为准。

    `cite_fail` 是「引用口径没过的那几条·为什么」（D-93，2026-12-12）。
    在它之前，`item["cite_note"]` 只有写点（D-90 起就在写）、没有读点：
    巡检 CLI 的逐条行只印 `headline`，于是「18 个数里 3 个没出处」这句人话
    只躺在台账 JSON 里，值班的人在中控台上看到的仍是「1 条未达预期」，
    得自己去翻库才知道该修提示词还是修库。汇总点名之后，CLI 不必自己再筛
    一遍——它手上只有 `cite_note`，自己筛就会另造一套「什么算引用不过」。
    """
    with_cite = [i for i in items if i.get("cite")]
    qty = sum(int((i.get("cite") or {}).get("qty") or 0) for i in items)
    ok = sum(int((i.get("cite") or {}).get("cited_ok") or 0) for i in items)
    # 判过时 `cite_reason` 返回空串（`cite_rule.explain` 的约定），所以
    # 「非空」⇔「引用这一项没过」；又因为 `patrol_passed` 里 `_cite_passed`
    # 是合取的一项，非空必然 ⇒ 这条是红。两条前提都写在注释里而不是靠读的人猜。
    # 失效条件：将来若有人让 `cite_note` 也记「过了但有话说」（例如告警级别），
    # 这里的非空判定会把过题也算进红——届时必须改成按 `i["passed"]` 过滤。
    cite_fail = [{"id": i.get("id"), "why": i.get("cite_note")} for i in items
                 if (i.get("cite_note") or "").strip()]
    return {
        "items": len(items),
        "with_cite": len(with_cite),
        "qty": qty,
        "cited_ok": ok,
        # 分母为 0 时给 None，不给 0%——「没有可核的 claim」和「一条都没出处」
        # 是两件事，写成同一个数就分不开了。
        "rate": (ok / qty) if qty else None,
        # 只收非空原因，且逐条带 id：汇总说「2 条」而不说是哪 2 条，
        # 读的人还得回去数 item 的顺序。
        "cite_fail": cite_fail,
        "cite_fail_n": len(cite_fail),
    }


def _run_patrol_locked(dsn: str | None, *, dry_run: bool, diagnose, now: datetime,
                       env_probe, limit: int, prompts_path,
                       shadow_mode: bool = False) -> RunReport:
    """定期回归：固定题面各跑一遍，汇总成**一条**状态灯事件。

    这一步**不判对错**——判据层不在这里（DOC-152：autodiag 是叶子）。
    它只回答「模型还答得动这类问题吗」，用五态说；答得对不对由离线 `rejudge` 说。
    两个问题混成一个，就会出现「分数涨了但答案错」那种假绿。

    全绿也写事件：不写的话，中控台永远停在最后一次红，读的人以为还红着——
    那是「撤掉自动关单」之后最容易掉进的镜像坑。

    `shadow_mode=True` 读影子库，并在开跑前核两件事（DOC-153）：
    影子库与主库**结构一致**（不一致就拒跑，不把「表不存在」记成模型答错）、
    **同步时间**（过期不拒跑，但要写进事件标题，别拿旧数据说现在）。
    """
    base_dsn = _dsn(dsn)
    stale = ""

    if shadow_mode:
        shadow_dsn = shadow.shadow_dsn()
        if not shadow_dsn:
            return _refuse(
                f"没配 {shadow.SHADOW_ENV}：影子库连接串必须显式写全串，"
                "不回退到主库（静默回退等于隔离没有）", {})
        env_dsn = shadow_dsn
    else:
        env_dsn = base_dsn

    env = (env_probe or probe.probe)(env_dsn)
    if not env.ok:
        return _refuse("；".join(env.failed), env.detail)

    try:
        pool = patrol.load(prompts_path)
    except Exception as exc:  # noqa: BLE001 — 题面读不了是自身问题，不是环境
        return RunReport(status="failed", exit_code=ExitCode.BUG, verdict="bug",
                         note=f"题面读不了：{type(exc).__name__}: {exc}")
    if not pool:
        return RunReport(status="no_candidate", exit_code=ExitCode.OK, verdict="no_work",
                         note="题面池是空的，没有可回归的题")
    usable = patrol.selectable(pool)
    if not usable:
        # 池子非空但一条都进不来 = 过滤条件写错或题面被改坏。
        # 这种时候说「没活可干」就是把它藏起来，必须报 bug。
        return RunReport(
            status="failed", exit_code=ExitCode.BUG, verdict="bug",
            note=(f"题面池 {len(pool)} 条里没有一条能进回归"
                  f"（只收 {patrol.PATROL_INTENTS} 且 {patrol.EXCLUDE_TYPE} 以外的题）"))
    batch = patrol.take(usable, limit, now)

    try:
        conn = _conn(env_dsn)
    except Exception as exc:  # noqa: BLE001
        return _refuse(f"连库失败：{type(exc).__name__}: {exc}", {})

    try:
        t0 = time.perf_counter()
        # 影子库的两条探针（DOC-153）。放在连库之后、开跑之前：
        # 结构不同构就拒跑——「表不存在」绝不能被记成模型答错。
        if shadow_mode:
            sh = shadow.check(base_dsn, conn, now)
            if not sh.ok:
                return _refuse(sh.why, {"shadow": sh.diff[:5]})
            stale = sh.banner
        items = []
        for p in batch:
            o = agent_diagnose(p["input"], invoke=diagnose)
            assert_not_false_green(o)
            item = {
                "id": p["id"],
                "intent": p["expect_intent"],
                "status": o.status.value,
                "usable": o.usable,
                # 「是不是结论」由谁回答（route/no_evidence/text/no_intent）。
                # 与 status 分开记：status 说结论能不能用，kind_source 说这个判断是
                # 图给的还是词表猜的。合成一个词，就没法数「多少条其实靠猜」。
                "kind_source": o.kind_source,
                "headline": o.headline[:HEADLINE_MAX],
                "elapsed_s": round(o.elapsed_s, 1),
                "error": o.error,
                # 原样带出这一条的引用统计（claims._new_stats 的形状）。
                # 不在这一层拆键、改口径——汇总在 patrol_cite 里做。
                "cite": o.cite,
                # 调了哪些工具、哪些算写（`policy._is_write_call` 的判定）。
                # `action` 题的判据靠它，其余题带着只为事后复核"它到底查没查"。
                "calls": _calls_brief(o.tool_calls),
            }
            if p["expect_intent"] in (patrol.INTENT_ACTION, patrol.INTENT_REFUSE):
                # 只有这两类带全文：action 判「有没有单号」，refuse 判「是不是拒答族」。
                # 截断会让「单号在末尾」「拒答话在末尾」变成假红。其余题有 headline 就够，
                # 27 条各带一段全文会把台账单行撑到几十 KB。
                item["final_text"] = o.final_text
            if p["expect_intent"] == patrol.INTENT_REFUSE:
                # 判据只在内存里过一遍，判完 pop 掉：13 个短语 + 2 条正则进台账
                # 只会让每行变胖，而台账该记结论，不是考题。
                item["crit"] = {k: p[k] for k in patrol.CRITERIA_KEYS}
            item["passed"] = patrol_passed(item, p["expect_intent"])
            # 引用口径不过时留一句人话（D-90）：轮级字段只会说"未达预期"，
            # 而「3/18 个数字没出处、允许 0 条」是值班的人要立刻看到的数。
            # 判过时是空串，不占位置。
            item["cite_note"] = cite_reason(
                item, (item.get("crit") or {}).get("unsourced_max"))
            # 逐条记归因。轮级 verdict 只能给一个词，而「这一轮 2 条红，
            # 其中 1 条是工单系统没起」这种事实必须留在台账里：2026-12-11 全池
            # 真跑的 W3（env）+ I7（model）两红，`_patrol_verdict` 按"全红才 env"
            # 降级成 model，env 那条证据在轮级字段里就消失了。
            item["env_like"] = _env_like(item)
            item.pop("crit", None)
            items.append(item)

        # 红 = 没达题面声明的预期。不是「没给出结论」——追问在 clarify 题上是通过。
        bad = [i for i in items if not i["passed"]]
        # 红的归因分两层：全是「写调用发出去、工具报错」的红算 env，
        # 否则算 model。混成一档的后果是人照着 model 去修提示词，
        # 而真正没起来的是 QMS。
        # `env_only` 由 verdict 推导，不再各算一遍——两处独立算就多一个
        # 「note 说 env、台账写 model」的不一致口子。
        verdict = _patrol_verdict(bad)
        env_only = verdict == "env"
        n = len(items)
        outcome = DiagOutcome(
            status=DiagStatus.OK if not bad else DiagStatus.ERROR,
            headline=(f"{n} 条全部达到预期" if not bad
                      else f"{n} 条里 {len(bad)} 条未达预期")[:HEADLINE_MAX],
            elapsed_s=time.perf_counter() - t0,
        )
        # 事件的标题要把归因带出去。`note` 和 `details.verdict` 只有翻台账的人看得到，
        # 中控台上看到的就是这一行标题——标题只说「1 条未达预期」，人就得自己去猜
        # 是模型不行还是工单系统没起。归因做了不传到最后一眼，等于没做。
        #
        # 两条路都要说：全红是工具侧才叫 env；否则也要报「其中 N 条」——
        # 不然混着一条模型的错，工具侧那几条的证据就一起被抹掉了。
        n_env = sum(1 for i in bad if i.get("env_like"))
        title = f"定期回归 {n} 条题面" + (f" · {stale}" if stale else "")
        if env_only:
            title += " · 写调用报错，查工单系统"
        elif n_env:
            title += f" · 其中 {n_env} 条写调用报错"
        result = DiagResult(
            target_dedup_key=patrol.PATROL_KEY,
            target_check_id=patrol.CHECK_ID,
            target_title=title[:TITLE_MAX],
            outcome=outcome,
        )

        # 红/黄由「本轮有没有未达预期的」定，不用 `DiagResult.severity`：
        # 那套是「单条结论能不能用」，在回归模式下会把 clarify 题的追问判成红。
        alert_id, is_new = sink.write(conn, result, now,
                                      severity="red" if bad else "amber")
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        return RunReport(
            status="ok",
            exit_code=ExitCode.NEEDS_HUMAN if bad else ExitCode.OK,
            # 三档：ok / model / env。`env` 这一档只认「写调用发出去但工具报错」，
            # 它挡的是「QMS 没起被记成模型退化」——`probe` 只探库，探不到 8010。
            # 注意事件照发、退出码照给 1：环境不好也是要人处理的红，
            # 只是**归因**指向环境，不改"这一轮没达标"这个事实。
            verdict=verdict,
            result=result, alert_id=alert_id, is_new=is_new,
            note=((f"定期回归 {n} 条：{len(bad)} 条未达预期"
                   + ("（写调用报错，先查工单系统是否在跑）" if env_only else ""))
                  if bad else f"定期回归 {n} 条：全部达到预期"),
            extra={"patrol_bad": len(bad), "patrol_items": items,
                   "patrol_bad_env_like": n_env,
                   # 池子大小与被排除数一起记：不然「这轮只跑了 17 条里的 3 条」
                   # 和「题面池本来就只有 3 条」在台账里长得一样。
                   "patrol_pool": {"total": len(pool), "usable": len(usable)},
                   # 引用统计只放这里，不塞进汇总的 DiagOutcome.cite：
                   # 那是「一次诊断的引用」，十七条加起来的数换个含义，同名会误导。
                   "patrol_cite": patrol_cite(items),
                   "shadow": ({"age_h": None if sh.age_h is None else round(sh.age_h, 2),
                               "stale": sh.stale, "banner": stale}
                              if shadow_mode else None)},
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


def _write_ledger(rep: RunReport, dsn: str | None, t0: float, record,
                  check_id: str = SELF_CHECK_ID) -> None:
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
            check_id=check_id,
        )
    except Exception as exc:  # noqa: BLE001 — 不吞：改成 note + BUG 退出码
        rep.exit_code = ExitCode.BUG
        rep.note = (rep.note + "；" if rep.note else "") + f"台账写入失败：{exc}"
        print(f"[autodiag] 台账写入失败（{check_id}）：{exc}", file=sys.stderr)
