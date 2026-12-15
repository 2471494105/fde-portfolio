#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""闸的覆盖面与两库同判：一节都没跑过的绿，不是绿。

为什么要有这个脚本
------------------
批 B/C/D 把二十多个闸并成四个聚合入口，收益是"入口少"。但入口少了不等于
**每节都在每次 push 上被判过**：CI 里跑的是其中几个散装薄壳，聚合入口一次
都没进去过。结果是 CI 连续十几轮全绿，而同一批闸在本机一次跑出 7 个红——
不是代码变坏了，是**没有任何东西会告诉你"这节最近一次跑是什么时候、在哪台
机器上"**。

更硬的一层：`ref_integrity` / `defect_fields` / `station_contract` /
`freshness` / `alarm_ack` 五节的主体是 `fde_client`（真客户库）。CI 的
runner 上只有 `fde_rag`，`restore_db.py` 又明确拒绝把 dump 还原到
`fde_client`。所以这五节在 CI 上不是"没跑"，是**结构性地跑不了**。
"跑不了"和"跑了且绿"如果都显示成绿，这套闸就退化成一堆装饰品。

四件事（第 4 件 2026-12-03 补）
------------------------------
1. 按 `eval/gate_env_matrix.json` 逐节判断**这台机器**能不能跑它；
2. 能跑的跑，收集退出码；跑不了的记 `skipped` + 缺哪个依赖；
3. `--parity` 拿两份报告（本地 / CI）比：结论不同必须命中登记表
   `eval/env_parity_registered.json`，否则红——差异被看见，而不是被平均掉。
4. **分清守门员与观测员。** 三十节里混了两类东西，之前按同一把尺子计分：

   - 守门员（默认）：判「我们自己的系统对不对」。红 = 自证体系坏了，必须修。
   - 观测员（`kind: "observer"`）：判「客户数据里有哪些问题」。红 = **产品产出**，
     由 `app/ds/issues.py` 翻成客户问题单报给车间。它红了才对，绿了反而可疑。

   这不是分法上的洁癖：`defect_fields` / `alarm_ack` 在 `issues.py` 的 CATALOG 里
   都是 `scope: "client"` 的问题单，`ref_integrity` 那 1 行孤儿还是
   `verify_ref_integrity.py` R1 的正向根因证据。把它们的红「修成绿」，等于让
   客户问题单凭空消失。

   所以观测员按「预期能不能看到」计分，不看红绿：
     red  + expect=red → observed        绿（看到了该看到的）
     ok   + expect=red → observed-empty  红（该看到的没看到：数据被改了，还是观测器瞎了？）
     unrun / refused                    原样红（观测器自己跑挂，没有任何借口）
   判据本体的退出码一个字不改，`issues.py` 照旧读到 `fail`。

判定口径（沿用仓库既有的 0/1/2/3，不新增编码）
---------------------------------------------
  0 通过 / 1 判定失败 / 2 本节没跑出结论 / 3 本节明确拒判 / None 本环境跑不了

退出码
------
  0 全部通过（"本环境跑不了"按矩阵算设计内，不算违规）
  1 有节红
  2 有节未测成
  3 有节在本机也跑不了 —— 那意味着它**从来没被这台机器跑过**，比红更难发现
    （CI 缺 `fde_client` 是设计；本地也缺，就是这条闸没有主人）

用法
----
    python -X utf8 scripts/check_gate_coverage.py                       # 跑满，出人看的表
    python -X utf8 scripts/check_gate_coverage.py --emit out/ci.json     # 机器可读，供 --parity
    python -X utf8 scripts/check_gate_coverage.py --only schema.alarm_ack
    python -X utf8 scripts/check_gate_coverage.py --parity out/ci.json   # 本地 vs CI 同判
    python -X utf8 scripts/check_gate_coverage.py --summary $GITHUB_STEP_SUMMARY
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "eval" / "gate_env_matrix.json"
REGISTRY = ROOT / "eval" / "env_parity_registered.json"
# 观测员身份登记：这一节"该红哪几条"。只有退出码时，观测员分不清
# 「老脏行还在」和「又多了几条新脏行」——两者都记 observed，等于给新脏行发执照。
EXPECT = ROOT / "eval" / "observer_expect.json"

DEFAULT_DSN = admin(db="fde_rag")
# 单节上限：最慢的是 criteria_mutants（13 个变异体在副本上跑）与 schema 的
# station_contract（362 行违约要逐行取样）。180 s 是这两者实测上界的 3 倍左右；
# 超过它说明这一节卡在连库重试或死循环上，继续等只会把整轮拖死。
SECTION_TIMEOUT = 180

VERDICT = {0: "ok", 1: "red", 2: "unrun", 3: "refused"}

# 观测员的 expect 只认一个值："red" —— 它必须能看到东西。为什么不认 "any"：
# 观测员看不到任何问题，就等于「这批已知脏行消失了」或者「观测器瞎了」，
# 两件事都必须有人看一眼。给它 "any" 的余地，就是给"静默"发一张执照——
# 而静默正是这个项目反复踩的那个坑（DOC-40 未来时间、DOC-60 判据沉默）。
# 若将来真出现「客户把数据修好了」的正当场景，让红转绿的动作应该是**改登记
# 或删登记**，而不是放宽判据。
OBSERVER_EXPECT = ("red",)

# 十一桶。守门员三桶，观测员六桶（含"无主红"与两档登记型），"没跑"两桶。
# 分桶的理由只有一条：把不同的东西放一个桶里，就会把坏消息读成好消息。
#
# `orphan`（无主红，2026-12-12）是从 `observed` 里拆出来的：观测员红了、
# 红条目与登记完全对得上，但登记里的 `consumer` 是 null——**这条红有人出错、
# 没人接单**。原来它和"有出口的红"同记 `observed`，于是页面上「观察 5」看不出
# 有 3 条其实没人管（ref_integrity / device_station / time_alignment）。
#
# 一手依据：pytest 的 xfail 要求「预期失败」必须带 reason，且 `strict=True`
# 时意外通过要判红（`docs.pytest.org/en/stable/how-to/skipping.html`）；
# Prometheus Alertmanager 的顶层 route 必须匹配全部告警并把它 dispatch 到
# receiver（`prometheus.io/docs/alerting/latest/configuration/`）——告警可以有
# 分级，不能没有落点。两句话合起来就是这里的规矩：**预期红必须写清谁接、到哪天**。
#
# 失效条件：① 若将来出现「客户侧确实没人接、但业务上也不需要接」的红，
# 正确动作是把它从 observer 降级成登记型（写清为什么不判），而不是给它开 orphan；
# ② orphan 不计入退出码，所以「无主」必须靠这行计数被看见——若哪天 CI 只看
# exit code 不看输出，这一档就白拆了。
BUCKETS = ("ok", "observed", "orphan", "registered", "registered_stale",
           "observed_empty", "red", "unrun", "refused", "skipped", "by_design")

# 登记型（2026-12-12）。它是上一条注释①的执行体：**红是已知外部事实、本仓库没有
# 任何动作能让它变绿**的那一类，从观测员降级下来，写清"为什么不判"，不进退出码。
# 与 orphan 的区别只有一条，但很硬：orphan 是"有人出错、没人接单"的欠债，
# 到期必须重新签字；登记型是"这条红本来就不是我们的活"，它要的是**复查日**而不是认领人。
#
# 一手依据：pytest「You can specify the motive of an expected failure with the `reason`
# parameter」与「The simplest way to skip a test function is to mark it with the `skip`
# decorator which may be passed an optional `reason`」（`docs.pytest.org/en/stable/how-to/skipping.html`）
# ——"不判"必须写理由，且理由要随结论一起出现，不能只存在配置里；dbt 的
# `severity: warn` 是"降档不等于消失"：「By default, a test with `severity: warn` will only ever
# return a warning, and not cause errors. However, you can promote warnings to errors using:
# `--warn-error`」（`docs.getdbt.com/reference/resource-configs/severity`）。
#
# 失效条件：① 一旦登记型也能让退出码变绿而没人复查，它就退化成"静默的执照"——
# 所以 `review_by` 过期必须按 observer-invalid 判红，不许续命；② 登记型与
# `consumer`/`due` 并存说明两份说法在打架，同样判红，不许"两套都留着"。
REGISTERED_FIELDS = ("why", "owner", "review_by")

# 分桶不是「有人逐节跑过」：这几节默认每跑一次就往 `gov_check_run` 写一行，
# 于是跑一轮分桶等于在台账里留 8 条像真跑过的记录（2026-12-04 实测 2803 → 2811）。
# 这里替它们带上 `--no-record`。
#
# 名单来源：`scripts/check_schema.py` 里既调 `runlog.record`、又认 `--no-record` 的节，
# 用 AST 核过一遍（RUNNERS 里 15 节，命中这 8 个）。**不能图省事给全部 15 节都传**：
# 2026-12-04 逐节实测，`device_station` 与 `device_projection` 收到这个参数会走 else
# 判「未知参数」退 2，分桶于是把它记成「没测成」——自己造的故障，看起来却像数据出事。
# （同一次实测里 seed_coverage / data_contract / source_values / db_floor / facts
# 收到它是 0：它们不解析这个参数、也不写台账，传了纯属噪声，所以同样不进名单。）
#
# 失效条件：给某节新加 `--no-record` 或去掉它、或让某节开始写台账时，这里必须跟着改。
# 漂了不会静默——`tests/test_gate_coverage.py` 用 AST 把这份名单与源码对账。
RECORDING_SECTIONS = frozenset({
    "source_schema", "ref_integrity", "defect_fields", "station_contract",
    "status_policy", "freshness", "alarm_ack", "time_alignment",
})


# ---------------------------------------------------------------- 读与判

def load_matrix(path: Path = MATRIX) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def sections_of(matrix: dict) -> list[tuple[str, str, dict]]:
    """展平成 [(gate, section, spec)]，顺序即矩阵里的顺序。"""
    out = []
    for gate, body in matrix["gates"].items():
        for name, spec in body["sections"].items():
            out.append((gate, name, spec))
    return out


def _swap_db(dsn: str, db: str) -> str:
    u = urlsplit(dsn)
    return f"postgresql://{u.username}:{u.password}@{u.hostname}:{u.port or 5432}/{db}"


def probe(dep: str) -> tuple[bool, str]:
    """能不能满足这一条依赖。返回 (ok, 缺什么)。"""
    kind, _, target = dep.partition(":")
    if kind == "pg":
        base = os.environ.get("FDE_CLIENT_DSN") if target == "fde_client" else None
        dsn = base or _swap_db(os.environ.get("FDE_PG_DSN") or DEFAULT_DSN, target)
        try:
            import psycopg
        except Exception as exc:  # noqa: BLE001 - 依赖没装，是环境问题不是判定
            return False, f"pg:{target}（psycopg 不可用：{type(exc).__name__}）"
        try:
            with psycopg.connect(dsn, connect_timeout=3):
                return True, ""
        except Exception:  # noqa: BLE001 - 连不上就是连不上，不区分原因
            return False, f"pg:{target}"
    if kind == "stg":
        # 中间层的一级表（`stg.devices`）。为什么不并进 `pg:fde_rag`：库连着不等于
        # 中间层建过——CI 从 `data/schema.sql` 起库，只有 public，`stg` 是新起的 schema，
        # 不灌就是「表不存在」。把它算成「库活着就能跑」，这一节会去连、拿不到表、
        # 退 2 记成「未测成」，看起来像判据坏了。缺件要单独说得出来。
        #
        # 只判「表在不在」，**不判空不空**：表在但没行，是中间层被清空——
        # 那是数据事故，该让判据自己判红（每一台都「没有出处」），
        # 在这里拦成「跑不了」等于替它把红说成没跑。
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target or ""):
            return False, f"stg:{target}（不是合法表名）"
        dsn = os.environ.get("FDE_PG_DSN") or DEFAULT_DSN
        try:
            import psycopg
        except Exception as exc:  # noqa: BLE001 - 依赖没装，是环境问题不是判定
            return False, f"stg:{target}（psycopg 不可用：{type(exc).__name__}）"
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn, conn.cursor() as cur:
                cur.execute("select to_regclass(%s)", (f"stg.{target}",))
                if cur.fetchone()[0] is None:
                    return False, f"stg:{target}（表不存在）"
            return True, ""
        except Exception:  # noqa: BLE001 - 连不上或查不了都归「没有这一层」
            return False, f"stg:{target}"
    if kind == "http":
        host, _, port = target.rpartition(":")
        host = host or "127.0.0.1"
        try:
            socket.create_connection((host, int(port or target)), timeout=2).close()
            return True, ""
        except (OSError, ValueError):
            return False, f"http:{target}"
    return False, f"未知依赖类型：{dep}"


def run_section(script: str, name: str, want_json: bool = False) -> tuple[int, dict | None]:
    """跑一节，返回 (退出码, 该节的 --json 负载)。子进程崩了按 2（没跑出结论），不按 1。

    `want_json` 只给观测员节：退出码只回答「红了没有」，回答不了「红的是不是同一批」。
    负载读不到就退回 None，由调用方按「没有身份证据」判严，不在这里放行。
    """
    payload = None
    with tempfile.TemporaryDirectory(prefix="fde_obs_") as work:
        args = [sys.executable, "-X", "utf8", script, "--only", name]
        # 见 RECORDING_SECTIONS 的注释：分桶的跑动不该被记成「有人跑过这一节」。
        if name in RECORDING_SECTIONS:
            args.append("--no-record")
        jp = None
        if want_json:
            jp = Path(work) / "section.json"
            args.append(f"--json={jp}")
        try:
            cp = subprocess.run(args, cwd=str(ROOT), capture_output=True,
                                timeout=SECTION_TIMEOUT)
        except subprocess.TimeoutExpired:
            return 2, None
        except Exception:  # noqa: BLE001 - 起不来也是没跑成
            return 2, None
        if jp is not None and jp.is_file():
            try:
                payload = json.loads(jp.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - 坏 JSON 等于没给证据
                payload = None
    return cp.returncode, payload


def verdict(code) -> str | None:
    return None if code is None else VERDICT.get(int(code), f"code{code}")


def is_observer(spec: dict) -> bool:
    """这一节判的是客户数据，不是我们自己的系统。"""
    return spec.get("kind") == "observer"


def _nat(s: str) -> list:
    """自然排序键：`alarm:12` 排在 `alarm:102` 前面。给人读的 diff 不该按字典序。"""
    parts = re.split(r"([0-9]+)", str(s))
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts]


def red_ids_of(payload: dict | None) -> list[str] | None:
    """从一节的 --json 负载里取「红了哪几条」。取不到返回 None，交给调用方判严。

    三节的字段名不一样（`defect_fields`/`alarm_ack` 用 `red_ids`，`ref_integrity`
    历史上叫 `ids`）。这里只按名找，不做语义猜测：找不到就是没有证据。
    """
    if not isinstance(payload, dict):
        return None
    ids = payload.get("red_ids")
    if ids is None:
        ids = payload.get("ids")
    if ids is None:
        return None
    if isinstance(ids, str):
        return [ids]
    return sorted((str(i) for i in ids), key=_nat)


def load_expect(path: Path = EXPECT) -> dict:
    """读观测员身份登记。坏掉/缺失一律返回 {}——空登记 = 每节都缺证据 = 全红。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 读不到只能是更严
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def id_diff(registered, actual) -> tuple[list[str], list[str]]:
    """返回 (多出来的, 少掉的)。两组都当字符串集合比。"""
    reg = {str(i) for i in registered}
    act = {str(i) for i in actual}
    return (sorted(act - reg, key=_nat), sorted(reg - act, key=_nat))


def observe_verdict(v: str | None, spec: dict, entry: dict | None = None,
                    ids: list[str] | None = None,
                    today: dt.date | None = None) -> tuple[str, str]:
    """守门员口径的结论 → 观测员口径的结论。返回 (verdict, why)。纯函数，好测。

    只有 red / ok 两种结论对观测员另算：
      red → observed        看到了该看到的，这才叫观测器在工作
      ok  → observed_empty  该看到的一个也没看到，必须有人确认是谁变了
    unrun / refused / skipped / by_design 原样传回：它们不是"观测到了什么"，
    不能借观测员的名义被放行。

    red 还要过身份这一关（M1）：登记过的编号集合必须与本轮实际红的集合**完全相等**。
      多出来一条  → 观测器看到了新问题，那是**新工单**，不许混进 observed
      少掉一条    → 老问题修好了，或者观测器不判了；两种都要人看一眼
      没有登记/没有负载 → 拿不到证据，判 observer-invalid

    expect 缺失或取值非法 → observer-invalid（红）。读不到的配置只能更严，
    不能更松——和 `judge_quarantine` 那条是同一条规矩。
    """
    exp = (spec.get("observer") or {}).get("expect")
    if exp not in OBSERVER_EXPECT:
        return ("observer-invalid",
                f"observer 未登记 expect，或取值不在 {OBSERVER_EXPECT} 里：{exp!r}")
    if v not in ("red", "ok"):
        return v, ""
    if v == "ok":
        if is_registered(entry):
            # 登记型当初的判词是"这条红本来就不是我们的活"。它变绿了，说明这个前提
            # 可能已经不成立（客户把数据修好了，或者判据换了）。这不是好事也不是坏事，
            # 是**一份过期的登记**：必须有人去撤登记或改回观测员，所以单列一档、不进退出码。
            return ("registered_stale",
                    "登记型却在绿：外部事实可能已经变了（数据修好了，或判据换了）；"
                    "去 eval/observer_expect.json 撤掉登记，或把它改回观测员再判")
        return ("observed_empty",
                "预期要看到的问题一个都没看到：数据被改了，还是观测器瞎了？")
    if entry is None:
        return ("observer-invalid",
                "这一节没有身份登记：只知道它红了，不知道红的是不是登记的那几条")
    if ids is None:
        return ("observer-invalid",
                "红了，但这一节的 --json 里没有编号：观测员说不出红的是哪几条")
    extra, missing = id_diff(entry.get("ids") or [], ids)
    if extra or missing:
        bits = []
        if extra:
            bits.append(f"多出来 {len(extra)} 条（{', '.join(extra[:5])}{'…' if len(extra) > 5 else ''}）")
        if missing:
            bits.append(f"少掉 {len(missing)} 条（{', '.join(missing[:5])}{'…' if len(missing) > 5 else ''}）")
        return ("observer-invalid", "红条目与登记不一致：" + "；".join(bits))
    return _consumer_verdict(entry, today)


def is_registered(entry: dict | None) -> bool:
    """这一条红是不是已经降级成登记型（"不判，但要复查"）。"""
    return bool(isinstance(entry, dict) and entry.get("registered"))


def registered_problems(entry: dict, today: dt.date | None = None) -> list[str]:
    """登记型自身写坏了哪几处。返回空列表才算一份合格的登记。

    只在"已经决定登记型"时调用：`consumer`/`due` 与登记型并存说明这条红同时被
    两套说法管着（一套说有人接、一套说没人接），必须先删掉一套再谈降级。
    """
    reg = entry.get("registered") or {}
    problems = []
    if entry.get("consumer"):
        problems.append("既写了 consumer 又写登记型：一条红只能有一套说法")
    if entry.get("due"):
        problems.append("既写了 due 又写登记型：登记型要的是 review_by，两个期限等于两个尺子")
    for field in REGISTERED_FIELDS:
        if not str(reg.get(field) or "").strip():
            problems.append(f"登记型缺 {field}")
    raw = str(reg.get("review_by") or "").strip()
    if raw:
        try:
            due = dt.date.fromisoformat(raw)
        except ValueError:
            problems.append(f"review_by 不是 ISO 日期（{raw!r}）：读不懂的复查日等于没有复查日")
        else:
            ref = today or dt.date.today()
            if due < ref:
                problems.append(f"登记型已到复查日（review_by {due.isoformat()}，"
                                f"今天 {ref.isoformat()}）：重看一遍，撤登记或改判据，不许续命")
    return problems


def registered_verdict(entry: dict, today: dt.date | None = None) -> tuple[str, str]:
    """登记型的红怎么记。返回 (verdict, why)；红条目本身已由调用方对齐过。

    它记 `registered`：**看到了、也记下来了，但这条红不是待办**。为什么必须单列一桶
    而不是直接 `observed`：`observed` 的含义是"有人接的红"，把登记型混进去，
    页面上就再也分不出"三条有人接"和"三条永远没人接也不需要接"——那正是
    orphan 当初被拆出来的同一个理由。
    """
    reg = entry.get("registered") or {}
    problems = registered_problems(entry, today)
    if problems:
        return ("observer-invalid", "；".join(problems))
    return ("registered",
            f"登记型（不判，红是已知外部事实）：{reg['why'].strip()}；"
            f"认这条的是 {reg['owner'].strip()}；"
            f"复查 by {str(reg['review_by']).strip()}")


def _consumer_verdict(entry: dict, today: dt.date | None = None) -> tuple[str, str]:
    """红对了、条目也对上了，接下来只问一件事：**这条红谁接、接到哪天**。

    四种结局，缺一样都不许当"观察到了"：
      有 consumer           → observed（有人接的红）
      没 consumer、有登记型  → registered（不是待办，是已知事实；要复查日）
      没 consumer、有 due    → orphan（无主红：红是产出，但没人接单）
      没 consumer、没 due    → observer-invalid（没人接又不写到期日 = 永久挂账）
      没 consumer、due 已过  → observer-invalid（认领到期，必须重新认领或改登记）

    `due` 到期判红而不是判 orphan：到期是"这条豁免必须重新签字"的闹钟，
    与 `env_parity_registered.json` 的 expires 同一条规矩（同一族词汇，不新造）。
    """
    # 登记型先受检：consumer 与 registered 并存时若先判 consumer，等于让"有人接"
    # 静默盖过"已降级"，两份说法从此只有一份在生效——必须判异，不许挑一个信。
    if is_registered(entry):
        return registered_verdict(entry, today)
    if entry.get("consumer"):
        return "observed", ""
    due_raw = entry.get("due")
    if not due_raw:
        return ("observer-invalid",
                "无主红没有到期日：consumer 是 null，就必须写 due——"
                "否则这条红会永久挂在页面上，没人知道该找谁")
    try:
        due = dt.date.fromisoformat(str(due_raw))
    except ValueError:
        return ("observer-invalid",
                f"无主红的 due 不是 ISO 日期（{due_raw!r}）：读不懂的到期日等于没有到期日")
    ref = today or dt.date.today()
    if due < ref:
        return ("observer-invalid",
                f"无主红已到期（due {due.isoformat()}，今天 {ref.isoformat()}）："
                f"重新认领、改登记，或者把它降级成登记型——不许续命")
    return ("orphan",
            f"红是对的（条目与登记一致），但没人接单：consumer 是 null，"
            f"认领到期 {due.isoformat()}")


def summarize(report: dict) -> dict:
    """逐节结论汇总成桶。

    未知结论落进它自己的桶（setdefault），不许丢、不许折算成绿：没见过的
    退出码已经由 verdict() 承担了一次这个职责，这里不能把它洗掉。
    """
    buckets = {k: [] for k in BUCKETS}
    for key, item in report["sections"].items():
        buckets.setdefault(item["verdict"], []).append(key)
    return buckets


# ---------------------------------------------------------------- 两库同判

def compare_reports(a: dict, b: dict, registry: dict, today: dt.date | None = None) -> dict:
    """两份报告的差异，分成"已登记"和"没人认领"两堆。

    只比 verdict，不比 code 的细节：0 与 0 之间没有语义差别。
    任一侧 skipped 的节不参与比较——那台机器压根没跑它，比了也没信息。
    """
    today = today or dt.date.today()
    live = {}
    for e in registry.get("entries", []):
        try:
            expires = dt.date.fromisoformat(e["expires"])
        except Exception:  # noqa: BLE001 - 登记表写坏了就当没登记
            continue
        if expires >= today:
            live[(e["section"], tuple(sorted(e["verdicts"].items())))] = e

    la, lb = a["env"]["label"], b["env"]["label"]
    same, registered, unregistered, skipped = [], [], [], []
    for key in sorted(set(a["sections"]) | set(b["sections"])):
        ia, ib = a["sections"].get(key), b["sections"].get(key)
        if ia is None or ib is None:
            unregistered.append({"section": key, "why": "只有一侧有这一节——另一侧根本没跑"})
            continue
        # 观测员的 verdict 是换算过的（red → observed），直接比会把「两边都看到了
        # 同一个问题」读成差异。比 raw_verdict —— 判据本体的原结论。
        va = ia.get("raw_verdict") or ia["verdict"]
        vb = ib.get("raw_verdict") or ib["verdict"]
        if va in ("skipped", "by_design") or vb in ("skipped", "by_design"):
            skipped.append(key)
            continue
        if va == vb:
            same.append(key)
            continue
        sig = (key, tuple(sorted({la: va, lb: vb}.items())))
        if sig in live:
            registered.append({"section": key, "verdicts": {la: va, lb: vb},
                               "reason": live[sig]["reason"], "expires": live[sig]["expires"]})
        else:
            unregistered.append({"section": key, "verdicts": {la: va, lb: vb},
                                 "why": "结论不同且登记表里没有这一条"})
    return {"same": same, "registered": registered, "unregistered": unregistered,
            "skipped": skipped}


# ---------------------------------------------------------------- 主流程

def build_report(matrix: dict, only: str | None, is_ci: bool) -> dict:
    cache: dict[str, tuple[bool, str]] = {}
    expect = load_expect()
    out = {}
    for gate, name, spec in sections_of(matrix):
        key = f"{gate}.{name}"
        if only and only != key:
            continue
        if spec.get("skip_unless") and spec["skip_unless"] not in sys.argv:
            out[key] = {"verdict": "by_design", "code": None,
                        "why": f"只在 {spec['skip_unless']} 下才成立"}
            continue
        missing = []
        for dep in spec.get("requires", []):
            if dep not in cache:
                cache[dep] = probe(dep)
            ok, why = cache[dep]
            if not ok:
                missing.append(why)
        if missing:
            out[key] = {"verdict": "skipped", "code": None,
                        "why": "本环境跑不了：" + "、".join(missing)}
            continue
        obs = is_observer(spec)
        raw, payload = run_section(matrix["gates"][gate]["script"], name, want_json=obs)
        # 门与门之间的退出码不一定同义（check_docs 用 2 表示红）。不翻译就会
        # 把红读成"没跑成"，也就是把坏消息降级成没消息。
        cmap = {int(k): v for k, v in matrix["gates"][gate].get("code_map", {}).items()}
        code = cmap.get(raw, raw)
        v = verdict(code)
        if obs:
            # raw_verdict 留着原结论：--parity 比的是"两套环境看到的同一件事"，
            # 不是"两套环境各自怎么记分"。换算过的结论拿去比会凭空造出差异。
            ov, why = observe_verdict(v, spec, expect.get(name), red_ids_of(payload))
            out[key] = {"verdict": ov, "raw_verdict": v, "code": code, "why": why,
                        "ids": red_ids_of(payload) if v == "red" else None}
        else:
            out[key] = {"verdict": v, "code": code, "why": ""}
    return {
        "gate": "coverage",
        "env": {"label": "ci" if is_ci else "local",
                "db": urlsplit(os.environ.get("FDE_PG_DSN") or DEFAULT_DSN).path.lstrip("/"),
                "python": f"{sys.version_info.major}.{sys.version_info.minor}"},
        "generated_at": dt.datetime.now().replace(microsecond=0).isoformat(),
        "sections": out,
    }


def render(report: dict) -> str:
    s = summarize(report)
    lines = [f"环境：{report['env']['label']}（库 {report['env']['db']}，py {report['env']['python']}）",
             f"{len(report['sections'])} 节：绿 {len(s['ok'])} / 观察 {len(s['observed'])} / "
             f"登记 {len(s['registered'])} / 无主 {len(s['orphan'])} / 红 {len(s['red'])} / "
             f"空观测 {len(s['observed_empty'])} / "
             f"未测成 {len(s['unrun'])} / 拒判 {len(s['refused'])} / "
             f"跑不了 {len(s['skipped'])} / 按设计不跑 {len(s['by_design'])}"]
    marks = {"ok": "  ok  ", "observed": " 观察 ", "orphan": " 无主 ",
             "registered": " 登记 ", "registered_stale": " 登记空",
             "observed_empty": " 空观测",
             "red": " RED  ", "unrun": "  ??  ", "refused": " 拒跑 ",
             "skipped": " 跑不了", "by_design": " 设计内", "observer-invalid": " 登记异"}
    if s.get("orphan"):
        # 与「登记异」分开一行：那条是登记写坏了，这条是登记写得对、但没人接。
        lines.insert(1, f"无主 {len(s['orphan'])} 节（红是它的产出，但 consumer 是 null，"
                        f"到期日见 eval/observer_expect.json）")
    if s.get("observer-invalid"):
        # 单列一档：它是"登记与事实对不上"，不是"判据红了"，混进 RED 会误导人去查判据。
        lines.insert(1, f"登记异 {len(s['observer-invalid'])} 节（红条目与 "
                        f"eval/observer_expect.json 对不上，逐条见下）")
    if s.get("registered"):
        # 单列一行，和「无主」分开：无主是欠债（到期要有人接），登记型是已知事实
        # （到期只要重看一眼）。混成一行，页面上又会分不出「三条欠债」和「三条不欠」。
        lines.insert(1, f"登记 {len(s['registered'])} 节（红是已知外部事实、本仓库修不了，"
                        f"所以不判；为什么不判与复查日见 eval/observer_expect.json）")
    if s.get("registered_stale"):
        lines.insert(1, f"登记空 {len(s['registered_stale'])} 节（登记型却绿了：外部事实可能已变，"
                        f"去撤登记或改回观测员）")
    for key, item in report["sections"].items():
        mark = marks.get(item["verdict"], " ???  ")
        extra = f"  {item['why']}" if item.get("why") else ""
        lines.append(f"[{mark}] {key}{extra}")
    return "\n".join(lines)


def render_summary(report: dict) -> str:
    """给 GitHub Step Summary 用的表：绿的分母必须写在 PR 页面上，不在日志里。"""
    s = summarize(report)
    rows = ["| 节 | 结论 | 说明 |", "|---|---|---|"]
    for key, item in report["sections"].items():
        rows.append(f"| `{key}` | {item['verdict']} | {item.get('why') or ''} |")
    head = (f"**闸覆盖（{report['env']['label']} / 库 {report['env']['db']}）**："
            f"{len(report['sections'])} 节 = 绿 {len(s['ok'])} + 观察 {len(s['observed'])} + "
            f"登记 {len(s['registered'])} + 无主 {len(s['orphan'])} + 红 {len(s['red'])} + "
            f"空观测 {len(s['observed_empty'])} + "
            f"未测成 {len(s['unrun'])} + 拒判 {len(s['refused'])} + "
            f"本环境跑不了 {len(s['skipped'])} + 按设计不跑 {len(s['by_design'])}"
            + (f" + 登记空 {len(s['registered_stale'])}" if s.get("registered_stale") else ""))
    return head + "\n\n" + "\n".join(rows) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="闸的覆盖面与两库同判")
    ap.add_argument("--only", help="只跑一节，写成 <gate>.<section>")
    ap.add_argument("--emit", help="把机器可读报告写到这个路径")
    ap.add_argument("--parity", help="与另一份报告比结论（通常是下载下来的 CI 报告）")
    ap.add_argument("--summary", help="把 markdown 表追加到这个文件（GITHUB_STEP_SUMMARY）")
    argv = sys.argv[1:] if argv is None else argv
    args = ap.parse_args(argv)

    is_ci = os.environ.get("CI", "").lower() in ("1", "true", "yes")
    if args.parity:
        a = json.loads(Path(args.parity).read_text(encoding="utf-8"))
        b = build_report(load_matrix(), args.only, is_ci)
        reg = json.loads(REGISTRY.read_text(encoding="utf-8")) if REGISTRY.is_file() else {"entries": []}
        diff = compare_reports(b, a, reg)
        print(f"同判：一致 {len(diff['same'])} 节 / 已登记差异 {len(diff['registered'])} 节 / "
              f"没人认领 {len(diff['unregistered'])} 节 / 一侧跑不了 {len(diff['skipped'])} 节")
        for e in diff["registered"]:
            print(f"  [登记] {e['section']} {e['verdicts']} 理由：{e['reason']}（到期 {e['expires']}）")
        for e in diff["unregistered"]:
            print(f"  [红  ] {e['section']} {e.get('verdicts') or e['why']}")
        if args.emit:
            Path(args.emit).write_text(json.dumps(diff, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8", newline="\n")
        return 1 if diff["unregistered"] else 0

    report = build_report(load_matrix(), args.only, is_ci)
    text = render(report)
    print(text)
    if args.emit:
        p = Path(args.emit)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8", newline="\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(render_summary(report))

    s = summarize(report)
    # observer-invalid 是"登记写坏了"，和红线同等级：读不到的配置只能更严。
    red = s["red"] + s.get("observer-invalid", []) + s["observed_empty"]
    if red:
        print("!! 有违反：" + ", ".join(red))
        if s["observed_empty"]:
            print("   （空观测：这几节本该看到问题，却什么都没看到。先查数据是不是被改了，"
                  "再查观测器还在不在。）")
        return 1
    if s["unrun"]:
        print("!! 未测成（不是绿，也不是红）：" + ", ".join(s["unrun"]))
        return 2
    if s["skipped"] and not is_ci:
        # CI 缺 fde_client 是设计；本地也缺，说明这节从没在这台机器上跑过。
        print("!! 本机也跑不了（谁都没有看守）：")
        for key in s["skipped"]:
            print(f"   - {key}：{report['sections'][key]['why']}")
        return 3
    print("跑得到的节全部通过。跑不了的在上面逐条列了原因。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=300 是 Bazel 的 medium→moderate 档。实测 67.3 s，已经超过 small 的 60 s，
# 所以它进 R1 合并门，不进提交前的快批。失效条件：库变大后逐节覆盖会线性变慢，
# 超过 300 s 就该挪到 R2（真库契约），而不是调上限。
GATE = {
    "label": "逐节覆盖",
    "judges": "gate:section_coverage",
    "ring": 1,
    "deps": "db-optional",
    "severity": "block",
    "owner": "data/mapping/",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_gate_coverage.ParityTest.test_unregistered_diff_is_red",
}
