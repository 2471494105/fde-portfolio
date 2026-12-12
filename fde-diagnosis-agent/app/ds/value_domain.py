"""源端值域抽查（S5）：schema 一个字都没变，但值的意思变了。

S1 看的是「列还在不在」，看不见这些：
  - 百分制改成小数（90 → 0.9）：列名、类型都一样，我们的 `scale` 照乘 0.01 → 0.009
  - 枚举多出一个值：词表没有它 → 被机械归进某一类
  - 日期格式换了一版：`2025/03/12` → `2025-03-12`，解析器按老格式全失败或全歪
  - 必填列开始给空：空值一路放行到断言层，最后表现为「结论说不清」

这一层靠**样本值**判，不靠声明。声明（`domains`）写在源端登记里，和列名同一份文件。

样本从哪来：CSV 表头派（`csv.DictReader` 前 N 行）或库直连派（`information_schema` 定列，
`select ... limit N` 取值）。两派的差别不在判据，在"值的原文长什么样"——库里的是
`date`/`timestamptz` 对象，CSV 里的是文本，所以取值时要按声明的 format 归一，
否则同一列在两条路上会得出两种结论。

分三档，理由不同：
  breaking  量纲跳变 / 全部不可解析 —— 基准变了，符号乘错就是「所有结论反向」，拒跑
  red       超范围 / 部分不可解析 —— 可能是新数据边界，先看，人来决定
  yellow    枚举扩值 / 空值率 —— 多数是新业务状态，先看清单；状态词表由卡 1 的 B 判据管
"""

from __future__ import annotations

import ast
import csv
import math
import operator
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BREAKING, RED, YELLOW, NOTE = "breaking", "red", "yellow", "note"

# 每条 finding 还带一个 `reason`，**正交**于 severity（K-18，2026-12-12）：
#   violation  = 这条 finding 就是一次「数据不合格」的判定（红 / 黄 / breaking 都算）
#   not_judged = 这条 finding 不代表数据不合格，只说明「这一项这一轮没判成或没必要判」
#                （判据空转、漂移没跑、没登记 temporal_role、列可空所以空值不算错、
#                 时区没写 %z 所以未来判据不判）
# 为什么另开一维而不是再加两个 severity：severity 回答「多严重」，reason 回答「算不算数」。
# 一档只能表达一件事（K-17 的教训）——把「我没判」塞进黄色，就是让假黄教会人忽略真黄。
# 一手依据：GX 的 `ExpectationValidationResult` 把「判失败」（`success=false`）与
# 「判据自己出错」（`exception_info.raised_exception`）分开放；Soda 的 `error` 也独立于
# `warn`/`fail`。这一维对应的正是它们那条线。
# 失效条件：若出现第三类「判了、合规、但值得记一笔」，不能再塞进 not_judged ——
# 那要加 `observed` 一档，并同步 `REASONS` 与下面两条不变量（红只能 violation）。
VIOLATION, NOT_JUDGED = "violation", "not_judged"
REASONS = (VIOLATION, NOT_JUDGED)

# `not_judged` 的**原因码**（K-22，2026-12-12）。每条 not_judged 的 finding 必须带一个，
# 且只许取下面这组值——这是 `_finding` 的不变量，不是约定。
#
# 为什么要码而不是只留一句 message：一句人话**聚合不了**。真库现在三格「没判」是
# 两种病（没登记 temporal_role 2 处 + 列可空 1 处），页面只能说「没判 3」，
# 读的人不知道该去补登记册还是接受它。
#
# 一手依据：Kubernetes API conventions 对 Condition 的 `Reason` 写死了三件事——
#   ① "Use of the `Reason` field is required." / "This field may not be empty."
#   ② "`Reason` is intended to be a one-word, CamelCase representation of the category of
#      cause of the current status"（分类，不是描述）
#   ③ "`Reason` is intended to be used in concise output … and in summarizing occurrences
#      of causes"——聚合是它的本职；"`Message` is intended to be a human-readable phrase"
# 落到这里：码只回答「哪一类没判」，`message` 继续写人话（表名、列名、分母）。
#
# 失效条件：新增一处 not_judged 而不登记码 → `_finding` 直接抛错（写侧）；
# `tests/test_value_domain.py` 另有一条把「真样本里出现的码集合」与这张清单对齐，
# 两处各守一半。若某一类「没判」需要第三层细节（例如空转要按跳过的原因再分），
# 往 `message` 里写，不许把码拆成层级字符串（`empty_run/missing`），那会让聚合退化成 grep。
EMPTY_RUN = "empty_run"                              # 判据空转：分母全跳过
NO_BASELINE = "no_baseline"                           # 第一次跑，没有过去的自己
BASELINE_BROKEN = "baseline_broken"                   # 列集合或类型变了，历史断代
TEMPORAL_UNREGISTERED = "temporal_unregistered"       # 没有列登记 temporal_role=event
COLUMN_NULLABLE = "column_nullable"                   # 列可空，空值不算错
TZ_UNSTATED = "tz_unstated"                           # 库里有 tz、登记没写 %z
WHY_CODES = (EMPTY_RUN, NO_BASELINE, BASELINE_BROKEN, TEMPORAL_UNREGISTERED,
             COLUMN_NULLABLE, TZ_UNSTATED)

# 行级认领（D-91，2026-12-12）：样本里**故意留下**的脏值不按列放行，按行登记。
#
# 为什么把列级档位换掉：`range_severity` / `future_severity` 一写在列上，同一列里
# **将来任何一条真脏值**都跟着变黄——「登记过的脏值」和「新来的脏值」在屏幕上长得
# 一模一样，红的价值就是从这里被稀释掉的（D-87 自己写过这条失效条件）。
# 一手依据：
#   - dbt `severity` 是**逐测试**声明（`- warn`），不是逐列全局放宽；
#   - GX `mostly` 把「已知的少数不合规」写成**比例**（"at least mostly fraction of
#     values match the expectation"），比例之外照样 fail——它没有「整列降一级」的开关。
# 落到这里：登记的形状是 (src_table, row_id, column)，判据按行比，
# 登记的行报黄并把行号印出来，没登记的行一律红。
# 失效条件：
#   ① 登记过期（due 已过）→ 不再放行，那一行回到红；
#   ② 同一列同时有列级档位与行级认领 → 直接抛错（两把尺子，见 check_range）；
#   ③ 登记表读不到 → 调用方传 None，全部按红办（宁可全红，不许静默放行）；
#   ④ 按行的前提是这张表登记了 `key_columns`：没有主键就没有「哪一行」可言，抛错。
CLAIM_RANGE = "range_out_of_bounds"      # 故意越界的数值（口径夹具）
CLAIM_FUTURE = "ts_in_future"            # 故意写在未来的事件时间
CLAIM_REASONS = (CLAIM_RANGE, CLAIM_FUTURE)

# 读侧兜底码（A-9）：`unrecorded` **不是**写侧能产出的码，它只出现在「这一行有
# `not_judged` 却没有分桶」的时候，用来把差额说出来。以前它自由地写在
# `scripts/collect_issues.py` 和前端 `NW` 表里，两套码表各改各的——写侧加一个码
# 前端不显示（显示生码），前端加一个码谁也校验不到。
#
# 依据（k8s api-conventions, Conditions）：“Use of the `Reason` field is required.”
# 以及 “the absence of a condition `status` should be interpreted the same as
# `Unknown`”——缺失要被赋一个明确的、可枚举的理由，而不是留空。
#
# 失效条件：若将来读侧需要区分「原因未记」的多种成因（老行 / 写侧崩了 / 截断），
# 必须在这里新增独立常量并同时改前端，不许在字符串里拼后缀。
UNRECORDED = "unrecorded"
READ_SIDE_WHY = (UNRECORDED,)
WHY_CODES_ALL = WHY_CODES + READ_SIDE_WHY

DATE_CANDIDATES = ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M",
                   "%Y-%m-%dT%H:%M:%S")

DEFAULT_LIMIT = 200

# 时间戳落在未来多少天算脏。声明了 temporal_role="planned" 的列不受此限。
#
# 来源：TODO 待客户确认（甲方没有给出允许的前瞻窗口，这条是工程取值，不是规范值）。
# 依据：① 时钟漂移与跨时区误标是分钟到小时级——UTC 与本地的最大错位是 14 小时
#       （UTC+14 与 UTC-12 之间），1 天足以覆盖，不会漏掉真漂移；
#       ② 排产、计划停机、预计完成这类列本来就在未来，它们必须显式登记
#       temporal_role="planned" 才豁免，不许靠"差不多是未来也不算错"混过去。
# 失效条件：客户真有跨天排产而登记忘了写 planned 时，这条会假红——假红的代价是
#       一次人工确认，比放过一条未来 20 天的"采集时刻"低得多（后者会直接进报表）。
FUTURE_TOLERANCE_DAYS = 1

# 派生列的一致性容差。默认 0.01 来自存储精度，不是业务判断：
# pass_rate 在库里是 numeric 两位小数，半个最小可分辨单位就是 0.005；
# 取 0.01 留一倍余量，既容得下四舍五入，又不至于让"1.5 个百分点"这种真误差溜过去。
# 失效条件：目标列改成三位小数或改成整数百分比时，这个默认值要跟着换。
DEFAULT_DERIVED_TOL = 0.01


def load_domains(registry: dict) -> dict:
    return registry.get("domains") or {}


def observe_values(path, limit: int | None = DEFAULT_LIMIT) -> tuple[list, int]:
    """读样本值。返回 (行, 实际读了多少行)；大文件默认只抽前 200 行并在输出里说清楚。"""
    rows = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for i, row in enumerate(reader):
            if limit and i >= limit:
                break
            rows.append(row)
    return rows, len(rows)


def _text(v, dom: dict) -> str:
    """把库里取出来的值统一成"跟 CSV 里那串字一样"的文本。

    库给的是对象：`date(2023,1,5)`、`datetime(..., tzinfo=+08:00)`、`Decimal`。
    直接 str() 会得到 `2026-11-01 08:00:00+08:00`，按声明 `%Y-%m-%d %H:%M:%S` 判就全错。
    """
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime(dom.get("format") or "%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.isoformat()
    return str(v).strip()


def observe_values_db(dsn: str, schema: str, table: str,
                      limit: int | None = DEFAULT_LIMIT,
                      order_by: str | None = None) -> tuple[list, int]:
    """库直连取样本。列取全，行取前 N 行——和 CSV 那条路同样只是"抽查"。

    **必须带 order by**：不带 ORDER BY 的 `limit 200` 拿到的是哪 200 行由执行计划决定，
    实测直接跳过了 rec_id 5/6 那两条越界值——判据报 ok，脏数据在库里躺着。
    按登记的主键排序取前 N 行，抽查的边界才是可复述的（"前 200 行"而不是"随便 200 行"）。
    """
    import psycopg
    from psycopg.rows import dict_row

    sql = 'select * from "%s"."%s"%s limit %d' % (
        schema, table,
        (' order by "%s"' % order_by) if order_by else "",
        int(limit or DEFAULT_LIMIT))
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows], len(rows)


def _num(v):
    """取数。NaN / ±Inf 一律当"取不到"，返回 None。

    `float("nan")` 不抛异常，所以 try/except 挡不住它。放它进 nums 的后果不是
    "算错一行"，是**整列统计被污染**：median / mean / max 遇到一个 nan 全变 nan，
    于是"这一列的最小最大值"这类判据要么报 nan、要么被下游当 0 处理——
    两种都不会有人发现，因为它们看起来像"这一列没有数据"（F-17）。
    归到 unparsed 才对：这个单元格确实没有一个可用的数。
    """
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _finding(col, check, severity, message, samples=None, reason=VIOLATION, why=None) -> dict:
    """一条 finding。`reason` 与 `severity` 正交（见文件头那组常量的注释）。

    四条不变量在这里挡住，而不是指望每个调用点记着：
      - 红 / breaking 只能是 violation：判据说「数据不合格」时才用红，
        「我没判」不许借红的颜色出场（那是 DOC-159 假红的镜像）。
      - reason 只认 `REASONS` 里的值。
      - `not_judged` 必须带原因码 `why`，且码只认 `WHY_CODES`（K-22）：
        没码的「没判」在台账里只能聚合成一个数，读的人不知道该找谁。
      - violation 不许带 `why`：`why` 回答「为什么没判」，一个真的违约没有这个答案。
        要描述违约原因，写进 `message`。
    """
    if reason not in REASONS:
        raise ValueError(f"reason 只认 {'/'.join(REASONS)}，收到 {reason!r}")
    if severity in (BREAKING, RED) and reason != VIOLATION:
        raise ValueError(f"{severity} 只能是 violation，收到 reason={reason!r}")
    if reason == NOT_JUDGED:
        if why not in WHY_CODES:
            raise ValueError(f"not_judged 必须带原因码（{WHY_CODES} 之一），收到 {why!r}")
    elif why is not None:
        raise ValueError(f"violation 不许带 why，收到 why={why!r}")
    return {"column": col, "check": check, "severity": severity,
            "reason": reason, "why": why, "message": message, "samples": samples or []}


def _iso(v):
    """返回值里的时间一律成串：`analyze` 的返回体是喂给 `--json` 的契约。

    `datetime` 留在里面，`json.dumps` 会到**导出那一步**才抛 TypeError——判据已经跑完、
    结论却写不出来，外层记成 exit=2「判据自己出错」。2026-12-12 真跑暴露过一次：
    `baseline.run_at` 是 datetime，`--json=` 导出直接崩。
    """
    return v.isoformat(sep=" ") if isinstance(v, datetime) else v


def _median(nums: list) -> float:
    xs = sorted(nums)
    n = len(xs)
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2.0


def load_claims(entries, table: str, domains: dict, today=None) -> dict:
    """把行级认领登记整理成 `{列: {行号(字符串): 登记}}`。

    app 不读文件：登记由调用方（`scripts/check_schema.py`）读 `eval/value_claims.json`
    再传进来，层级不倒置。`entries is None` 表示「这次没有登记可用」——调用方按严格办。

    写坏一律抛错，不做「看不懂就当没登记」：登记看错一眼就以为生效了，是最坏的静默。
    写坏包括：不是对象 / reason 不在 `CLAIM_REASONS` / 缺 `why` / 缺 `due` / `due`
    不是 ISO 日期 / 指向这一张表**没登记的列**（拼错列名等于登记了一条谁也用不上的豁免）。

    过期**不抛**：它在过去是真的生效过的，历史事实不该因为日期翻篇就崩。标 `ok=False`
    并把原因带到 finding 里——那一行回到红，屏幕上说清「是登记过期，不是新脏值」。
    """
    if entries is None:
        return {}
    if not isinstance(entries, (list, tuple)):
        raise TypeError(f"claims 要的是登记列表，收到 {type(entries).__name__}")
    today = today or date.today()
    index: dict = {}
    for e in entries:
        if not isinstance(e, dict):
            raise ValueError(f"登记不是对象：{e!r}")
        if str(e.get("src_table") or "") != table:
            continue                      # 别的表的登记不在这张表上管
        col = str(e.get("column") or "").strip()
        if col not in domains:
            raise ValueError(f"{table}: 登记指向没登记的列 {col!r}")
        reason = str(e.get("reason") or "").strip()
        if reason not in CLAIM_REASONS:
            raise ValueError(f"{table}.{col}: reason 只认 {'/'.join(CLAIM_REASONS)}，"
                             f"收到 {reason!r}")
        row = e.get("row_id")
        if row in (None, ""):
            raise ValueError(f"{table}.{col}: 登记缺 row_id（按行认领就要说清是哪一行）")
        if not str(e.get("why") or "").strip():
            raise ValueError(f"{table}.{col} 行 {row}: 登记缺 why（凭什么留着这条脏值）")
        due = str(e.get("due") or "").strip()
        if not due:
            raise ValueError(f"{table}.{col} 行 {row}: 登记缺 due"
                             f"（白名单不带到期日，三年后没人敢动）")
        try:
            expired = date.fromisoformat(due) < today
        except ValueError:
            raise ValueError(f"{table}.{col} 行 {row}: due 不是 ISO 日期：{due!r}")
        ent = dict(e, ok=not expired,
                   bad=f"登记已过期（due {due}）" if expired else "")
        index.setdefault(col, {})[str(row)] = ent
    return index


class Findings(list):
    """判据的返回值：还是 list，但多带一份「看了多少」。

    为什么是 list 子类，不是 tuple，也不是另开一个函数返回统计：
      - 既有断言写的是 `assertEqual(check_x(...), [])`，43 处。list 子类空时相等、
        非空时按内容比较，语义与改造前一模一样，这些断言一行不用改。
      - 改签名为 `(findings, stats)` 要改 43 处解包；另开 `stats_of()` 等于让判据
        有第二个真相源，两边会漂（F-19 同族）。

    为什么必须有：
      判据报绿和判据空转，在旧输出里长得一模一样——「200 行只比了 1 行」和
      「200 行全比过」都返回 `[]`。`checked` 是真正比过的个数，`skipped` 是按原因
      分桶的跳过数，两者相加才是分母（AGENTS.md 第十六节第 1 条）。

    `unit` 只用于文案（值 / 行 / 不同取值），不参与判断。
    """

    def __init__(self, items=(), *, checked: int = 0, skipped=None, unit: str = "值"):
        super().__init__(items)
        self.checked = checked
        self.skipped = dict(skipped or {})
        self.unit = unit

    @property
    def considered(self) -> int:
        """进过判据视野的个数 = 比过的 + 跳过的。为 0 表示这条判据不适用。"""
        return self.checked + sum(self.skipped.values())

    def merge(self, other) -> "Findings":
        """把另一份的条目与计数并进来。`findings += check_x(...)` 走这里。"""
        self.extend(other)
        if isinstance(other, Findings):
            self.checked += other.checked
            for reason, n in other.skipped.items():
                self.skipped[reason] = self.skipped.get(reason, 0) + n
        return self

    def __iadd__(self, other):
        return self.merge(other)

    def report(self) -> dict:
        # 跳过原因全报，包括 0：这一列没有空值，本身是该知道的信息
        return {"checked": self.checked, "skipped": dict(sorted(self.skipped.items())),
                "considered": self.considered, "unit": self.unit}


def _claim_split(far, claims):
    """把越界项分成三堆：登记且生效 / 登记但失效 / 没登记。`far` 是 [(行号, 值)]。"""
    ok, bad, plain = [], [], []
    for k, v in far:
        ent = (claims or {}).get(str(k))
        if ent is None:
            plain.append((k, v))
        elif ent.get("ok"):
            ok.append((k, v, ent))
        else:
            bad.append((k, v, ent))
    return ok, bad, plain


def _claimed_findings(col, check, ok, bad, plain, total, what, unit_sev=None):
    """行级认领那一档的统一写法：登记的行黄、失效的登记红、没登记的红。

    三堆分开报而不是合成一条：它们在处置上是三件事——
    「这是夹具，别管」「这条登记过期了，去续或删」「这是新脏的，去查源」。
    合成一条之后，屏幕上只剩一个数字，人得自己去翻 JSON 才知道该找谁。
    """
    out = []
    if ok:
        rows = "、".join(str(k) for k, _, _ in ok)
        dues = "、".join(sorted({str(e.get("due")) for _, _, e in ok}))
        out.append(_finding(col, check, YELLOW,
                            f"{len(ok)}/{total} 个{what}，是已登记样本"
                            f"（行 {rows}；到期 {dues}）：仍出声、仍计数，但不判红",
                            [v for _, v, _ in ok[:3]]))
    if bad:
        out.append(_finding(col, check, RED,
                            f"{len(bad)}/{total} 个{what}，登记不生效："
                            + "；".join(f"行 {k}（{e.get('bad')}）" for k, _, e in bad),
                            [v for _, v, _ in bad[:3]]))
    if plain:
        out.append(_finding(col, check, RED,
                            f"{len(plain)}/{total} 个{what}，无登记"
                            f"（行 {'、'.join(str(k) for k, _ in plain[:5])}）"
                            f"——没登记的行不享受夹具待遇",
                            [v for _, v in plain[:3]]))
    return out


def check_range(col: str, values: list, dom: dict, row_keys=None, claims=None) -> Findings:
    """只有声明了 range 才比数值。声明了 format 或 enum 的列不该走这里——它们是文本。

    档位两条路，互斥（D-91）：
      - 有行级认领（`claims` 非空）：登记过的行黄并印行号，没登记的行红。
        同一列再写 `severity` / `range_severity` → 抛错（两个开关互相盖住）。
      - 没有认领：`severity` 照旧可用（登记导出就是 spec.severity）；
        `range_severity` 已退役 → 抛错，改去 `eval/value_claims.json` 按行登记。
    """
    if not dom.get("range"):
        return Findings()
    lo, hi = dom["range"]
    claims = claims or {}
    if claims:
        if dom.get("severity") or dom.get("range_severity"):
            raise ValueError(
                f"{col}: 同一列不许同时有列级档位（severity/range_severity）与行级认领"
                f"——两个开关会互相盖住，登记改看 eval/value_claims.json")
        sev = None
    else:
        # 登记导出写的是 spec.severity（一个统一的档位字段），不是 range_severity。
        # 只读后一个等于把"声明改成黄"这件事吞掉，所有越界都按红报——口径由登记决定，不能由键名决定。
        if dom.get("range_severity"):
            raise ValueError(f"{col}: range_severity 已退役（D-91），"
                             f"改在 eval/value_claims.json 按行认领")
        sev = dom.get("severity") or RED
    keys = list(row_keys) if row_keys is not None else [None] * len(values)
    if len(keys) != len(values):
        raise ValueError(f"{col}: row_keys 与 values 长度不一致（{len(keys)} vs {len(values)}）")
    filled, pairs, unparsed = [], [], []
    for k, v in zip(keys, values):
        if str(v).strip() == "":
            continue
        filled.append(v)
        n = _num(v)
        if n is None:
            unparsed.append(v)
        pairs.append((k, n))
    nums = [n for _, n in pairs if n is not None]
    out = Findings(checked=len(nums),
                   skipped={"empty": len(values) - len(filled),
                            "non_numeric": len(unparsed)})
    if unparsed:
        # 不是数值是「这格没有可用的数」，与越界不同轴，永远红：认领只抵越界，不抵解析失败。
        out.append(_finding(col, "range", RED,
                            f"有 {len(unparsed)}/{len(filled)} 个值不是数值", unparsed[:3]))
    if not nums:
        return out
    if hi and lo is not None and hi > 0:
        # 量纲是**整列现象**，不是单点现象。
        # 旧写法「max ≤ hi/100 就拒跑」有个致命空洞：库里躺一个 150 的脏值，÷100 之后变成 1.5，
        # 顶掉「全部都很小」，一次真实的百分制→小数切换就被这一个脏值掩盖成「只是超范围」。
        # 反过来也不能把脏值当量纲证据，所以判据改成看**中位数**：
        #   ÷100：声明区间内的中位数落在 (0, hi/100]（整列缩 100 倍，中位数也缩 100 倍）
        #   ×100：全部值的中位数 ≥ hi*10
        # 用中位数而不是极值，是因为"1 个脏值"在 9 行样本里就占 11%——按比例卡线，
        # 小样本会被单点掀翻；中位数天然对单点不敏感，而对整列平移敏感，这才是量纲该有的性质。
        # 样本少于 3 个也不加护栏：中位数在 n=1 时就等于该值本身，与旧写法同风险，不新增误判面。
        # 判定不再 return：量纲拒跑的同时，越界值照常单独报出来，别让一种问题吞掉另一种。
        in_range = [n for n in nums if lo <= n <= hi]
        if in_range:
            med = _median(in_range)
            if 0 < med <= hi / 100:
                out.append(_finding(
                    col, "range", BREAKING,
                    f"量纲疑似缩小 100 倍（百分制→小数）：声明 [{lo},{hi}]，"
                    f"观测中位数 {med} ≤ {hi / 100}（区间内 {len(in_range)} 个值），"
                    f"min={min(in_range)} max={max(in_range)}",
                    [med]))
        med = _median(nums)
        if med >= hi * 10:
            out.append(_finding(
                col, "range", BREAKING,
                f"量纲疑似放大 100 倍：声明 [{lo},{hi}]，观测中位数 {med} ≥ {hi * 10}，"
                f"min={min(nums)} max={max(nums)}",
                [med]))
        far = [(k, n) for k, n in pairs if n is not None and (n < lo or n > hi)]
        if far:
            if sev is not None:
                out.append(_finding(col, "range", sev,
                                    f"{len(far)}/{len(nums)} 个值超出声明 [{lo},{hi}]",
                                    [n for _, n in far[:3]]))
            else:
                ok, bad, plain = _claim_split(far, claims)
                out.extend(_claimed_findings(
                    col, "range", ok, bad, plain, len(nums),
                    f"值超出声明 [{lo},{hi}]"))
    return out


def check_enum(col: str, values: list, dom: dict) -> Findings:
    allowed = {str(x) for x in (dom.get("enum") or [])}
    if not allowed:
        return Findings()
    seen = [str(v).strip() for v in values if str(v).strip() != ""]
    out = Findings(checked=len(seen), skipped={"empty": len(values) - len(seen)})
    new = sorted({v for v in seen if v not in allowed})
    if not new:
        return out
    out.append(_finding(col, "enum", YELLOW,
                        f"出现词表外的值 {len(new)} 个（声明 {sorted(allowed)}）", new[:5]))
    return out


def check_format(col: str, values: list, dom: dict) -> Findings:
    """判这一列「是不是真的时间」，**不判它「长得像不像声明的 strftime」**。

    为什么改（2026-12-12）：库里取出来的 `datetime` 如果先按 `dom["format"]` 渲染成
    字符串、本判据再按同一个 format 解析回来，那它验证的是**自己的渲染结果**——
    任何 format 覆盖不到的精度（秒、微秒、时区）永远通过。这不是漏判，是判据在自证。

    一手依据：GX 官方《Why we don't do transformations for Expectations (and when we do)》
    （2021-12-01）——`parse_strings_as_datetimes` 与 `allow_cross_type_comparisons` 在 V3
    被废弃，理由原文「We want to encourage transformations ... to be positioned in the ETL
    processes of your data pipeline, **not the data validation processes**」。
    也就是说：**转换属于管线，判据层拿到的应该是原值**。

    改法按**输入类型**分支，而不是按"渲染后的样子"：
      - `datetime` / `date`（库路径的原值）：判类型对不对、时区有没有登记得那么全；
      - `str`（CSV 路径的原值）：源数据本来就是字，才需要按 format 解析。

    时区口径（不判错，只留痕）：登记没写 `%z` 而库里带 tz 时，报一条 `note`
    「时区不参与判定」——否则「时区」，会像以前一样彻底看不见；但也不该因此判红，
    因为那是**登记没写**，不是数据错了。
    """
    fmt = dom.get("format")
    if not fmt:
        return Findings()
    filled = [v for v in values if not _is_blank(v)]
    out = Findings(checked=len(filled), skipped={"empty": len(values) - len(filled)})
    if not filled:
        return out

    wants_tz = "%z" in fmt or "%Z" in fmt
    bad, tz_unstated = [], 0
    for v in filled:
        if isinstance(v, datetime):
            if wants_tz and v.tzinfo is None:
                bad.append(v)          # 声明带时区，库里是 naive——这才叫不符
            elif not wants_tz and v.tzinfo is not None:
                tz_unstated += 1       # 库里有 tz、登记没写：留痕，不判错
            continue
        if isinstance(v, date):
            # 纯日期值没有时间部分：登记写了 %H/%M 才叫不符（`%Y-%m-%d` 的正常情形放过）
            if any(k in fmt for k in ("%H", "%M", "%S", "%z", "%Z")):
                bad.append(v)
            continue
        if not _parses(str(v).strip(), fmt):
            bad.append(v)

    if tz_unstated:
        out.append(_finding(col, "format", NOTE,
                            f"{tz_unstated}/{len(filled)} 个值带时区，登记 {fmt} 没写 %z"
                            f"——时区不参与判定（要判就先把登记补成带 %z 的格式）", [],
                            reason=NOT_JUDGED, why=TZ_UNSTATED))

    if not bad:
        return out

    # 下面这两条 BREAKING 只在「整列都是字」时成立：CSV 路径才谈得上"格式整体改了"。
    # 库路径给的是对象，没有"格式"可言，别拿 format 去解释它。
    if all(isinstance(v, str) for v in filled) and len(bad) == len(filled):
        for alt in DATE_CANDIDATES:
            if alt == fmt:
                continue
            if all(_parses(v, alt) for v in filled):
                out.append(_finding(col, "format", BREAKING,
                                    f"日期格式整体改了：声明 {fmt}，实际全都能按 {alt} 解析",
                                    filled[:2]))
                return out
        out.append(_finding(col, "format", BREAKING,
                            f"全部 {len(filled)} 个值都解析不了（声明 {fmt}）", filled[:2]))
        return out
    if len(bad) == len(filled):
        out.append(_finding(col, "format", BREAKING,
                            f"全部 {len(filled)} 个值都与声明 {fmt} 不符"
                            f"（这一列的类型或精度不是登记的那个）", [str(x) for x in filled[:2]]))
        return out
    out.append(_finding(col, "format", RED,
                        f"{len(bad)}/{len(filled)} 个值不符合 {fmt}",
                        [str(x) for x in bad[:3]]))
    return out


def _is_blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _parses(v: str, fmt: str) -> bool:
    try:
        datetime.strptime(v, fmt)
        return True
    except ValueError:
        return False


def check_empty(col: str, values: list, dom: dict, required: bool | None = None) -> Findings:
    """空值率。判"允不允许"要三处一起看，缺一处就会把可空列报成违规。

    优先级：`domains` 里的 `allow_empty`（显式声明） > 列上的 `required` > 默认不允许。
    早先只读 `allow_empty`，于是 `conf_pct`（登记里 required=false、库里 nullable）
    每个空值都报「声明不允许空」——它不是数据问题，是判据没看登记的另一半。
    空值本身仍然报出来，只是档位不同：允许空的报 note（留痕），不允许的报 yellow。
    """
    if not values:
        return Findings()
    out = Findings(checked=len(values))
    empty = sum(1 for v in values if str(v).strip() == "")
    if not empty:
        return out
    allowed = dom.get("allow_empty")
    if allowed is None:
        allowed = (not required) if required is not None else False
    if allowed:
        out.append(_finding(col, "empty", NOTE,
                            f"空值 {empty}/{len(values)}（列可空）", [],
                            reason=NOT_JUDGED, why=COLUMN_NULLABLE))
    else:
        out.append(_finding(col, "empty", YELLOW,
                            f"空值 {empty}/{len(values)}（列声明 NOT NULL）", []))
    return out


def check_future(col: str, values: list, dom: dict, now=None,
                 row_keys=None, claims=None) -> Findings:
    """已发生的时间戳出现在未来。

    `check_format` 只问"这串字像不像时间"，`check_range` 只问"这个数在不在区间"，
    `time_axis` 只问"这个字段该不该出现在这条链路上"——三条都不问**这个时刻是否已经发生**。
    实测 `biz_defect_record.captured_at` 最大值是 2027-01-01，比取数日未来 20 天，
    三条判据全绿，因为它格式对、类型对、字段语义也对。

    这是"值的含义"层，不是"值的存在"层：业界把它放在 constraint / expectation 里
    （GX 的 `expect_column_max_to_be_between` 配 `max_value=now()`），不放在类型系统里，
    因为类型系统只知道它是 datetime，不知道现在几点。

    档位与 `check_range` 同一套（D-91）：有行级认领就按行比，登记的行黄、没登记的红；
    没有认领就默认红。`future_severity`（列级降档）已退役 → 抛错。
    """
    fmt = dom.get("format")
    if not fmt:
        return Findings()
    if dom.get("temporal_role") == "planned":
        return Findings()
    claims = claims or {}
    if claims:
        if dom.get("severity") or dom.get("future_severity"):
            raise ValueError(
                f"{col}: 同一列不许同时有列级档位（severity/future_severity）与行级认领"
                f"——两个开关会互相盖住，登记改看 eval/value_claims.json")
    else:
        if dom.get("future_severity"):
            raise ValueError(f"{col}: future_severity 已退役（D-91），"
                             f"改在 eval/value_claims.json 按行认领（按行才分得清"
                             f"「这条是夹具」和「这条是新脏的」）")
    keys = list(row_keys) if row_keys is not None else [None] * len(values)
    if len(keys) != len(values):
        raise ValueError(f"{col}: row_keys 与 values 长度不一致（{len(keys)} vs {len(values)}）")
    filled = 0
    ref = now or datetime.now()
    future = []
    unparsable = 0
    uncomparable = 0
    for k, v in zip(keys, values):
        if _is_blank(v):
            continue
        filled += 1
        # 原值是 datetime 就直接用：先按 format 渲染再解析回来，秒与偏移会在
        # 渲染那一步丢掉——那条路走的是 `%Y-%m-%d %H:%M`，`08:00:59` 变 `08:00`，
        # 「差 59 秒到未来」就永远判不出来。CSV 路径的值本来就是字，才需要解析。
        if isinstance(v, datetime):
            dt = v
        elif isinstance(v, date):
            dt = datetime(v.year, v.month, v.day)
        else:
            try:
                dt = datetime.strptime(str(v).strip(), fmt)
            except ValueError:
                # 解析不了是格式问题，归 check_format 报，这里不重复记一笔；
                # 但必须计数——否则「全都解析不了」等于这条判据没跑，而旧输出看不出来。
                unparsable += 1
                continue
        if dt.tzinfo is not None and ref.tzinfo is None:
            ref_cmp = ref.astimezone()
        else:
            ref_cmp = ref
        try:
            ahead = dt > ref_cmp + timedelta(days=FUTURE_TOLERANCE_DAYS)
        except TypeError:
            # 一边带 tz 一边不带，无法比较。不猜，直接跳过并交给格式判据。
            uncomparable += 1
            continue
        if ahead:
            future.append((k, str(v)))
    out = Findings(checked=filled - unparsable - uncomparable,
                   skipped={"empty": len(values) - filled,
                            "unparsable": unparsable,
                            "tz_uncomparable": uncomparable})
    if not future:
        return out
    what = f"值在 {FUTURE_TOLERANCE_DAYS} 天之后（已发生的时间戳不该在未来）"
    if not claims:
        out.append(_finding(col, "future", RED, f"{len(future)}/{filled} 个{what}",
                            [v for _, v in future[:3]]))
        return out
    ok, bad, plain = _claim_split(future, claims)
    out.extend(_claimed_findings(col, "future", ok, bad, plain, filled, what))
    return out


def _no_event_why(roles: dict) -> str:
    """「没有事件列」这件事，是没登记，还是登记了静态属性？一句话说清。

    2026-12-12（D-87）：原来不分这两种，一律说"是没声明"。`client_a/devices.install_dt`
    是安装日期——**登记成 attribute 才是对的**，此时再劝人去补 event 等于教人把
    静态属性伪装成事件流（那会让停更判据对着一个不流动的值天天报）。
    """
    if not roles:
        return "是没声明，不是没停更；补登记 event 才会有停更判据"
    return ("这样登记是对的，静态属性不该有停更判据；若这张表其实有只增不减的时间列，"
            "改那一列的 temporal_role")


def check_coverage(col: str, values: list, dom: dict) -> Findings:
    """声明的取值里，有值从未出现过。

    典型是布尔列：46 行 `is_active` 全是 true，false 与 null 都是 0 行。
    下游 `where is_active` 这一条永远为真，等于没人写过它——但没有任何一条判据会说这件事，
    因为"值错了"的判据都假定值会错，没人管"这个维度根本没被用过"。

    这里只报 yellow 不报红：客户确实可能一个停用项都没有，那是业务事实不是数据错误。
    要的是让它出现在清单上，由人认领。
    """
    expected = {str(x).strip().lower() for x in (dom.get("expected_values") or [])}
    if not expected:
        return Findings()
    seen = {str(v).strip().lower() for v in values if str(v).strip() != ""}
    # 分母是「声明了几个取值」而不是「读了几行」——这条判据问的是维度用没用过，
    # 行数多寡改变不了结论。所以 46 行里 1 行 false 就能让它转绿（F-30 的成因），
    # 这里只负责把 |expected| 报出来，让「转绿」这件事至少有个分母可比。
    out = Findings(checked=len(expected),
                   skipped={"empty": sum(1 for v in values if str(v).strip() == "")},
                   unit="声明取值")
    missing = sorted(expected - seen)
    if not missing:
        return out
    out.append(_finding(col, "coverage", YELLOW,
                        f"声明应出现的取值里有 {len(missing)} 个从未出现：{missing}"
                        f"（实际只见到 {sorted(seen)}）", missing))
    return out


_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub,
           ast.Mult: operator.mul, ast.Div: operator.truediv}


def _safe_eval(node, env: dict):
    """求值派生列公式。只认 + - * / 与列名、数字，别的一律抛。

    不用 `eval`：公式来自登记文件，登记文件是配置不是代码；用 eval 等于让一份 JSON
    拿到进程权限。也不用 `sympy`/`pandas.eval`：多一个依赖只为算一次乘除。
    不认识缺值时返回 None 而不是 0——`defect_qty` 取不到就把 0 代进去，会算出
    "支持率 100%"，这是把缺失伪装成一次完美批次。
    """
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body, env)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _safe_eval(node.operand, env)
        return None if inner is None else -inner
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left = _safe_eval(node.left, env)
        right = _safe_eval(node.right, env)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Div) and right == 0:
            return None
        return _BINOPS[type(node.op)](left, right)
    raise ValueError(f"派生公式里有不支持的写法：{ast.dump(node)}")


def check_derived(col: str, rows: list, dom: dict, values: list) -> Findings:
    """派生列与它的来源列对不上。

    `pass_rate` 就是这种列：库里 8/8 条都精确等于
    `(sample_qty - defect_qty) * 100.0 / sample_qty`。它自己有个 [0,100] 区间，
    但区间只能抓住"离谱"，抓不住"算错了但还落在 0~100 之间"——那是最会误导报表的一类错。

    业界把它当跨列等式约束：GX 的 `expect_column_pair_values_to_be_equal`、
    dbt 的 singular test、Deequ 的 Consistency 都指向同一件事——两个列声称有函数关系时，
    要拿数据去验这个关系，而不是分别验各自的区间。
    """
    spec = dom.get("derived_from")
    if not spec:
        return Findings()
    formula = spec.get("formula")
    if not formula:
        return Findings()
    tol = float(spec.get("tolerance", DEFAULT_DERIVED_TOL))
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"{col} 的派生公式写不通：{formula!r} ({exc})") from exc

    compared = 0
    stored_missing = 0
    unevaluable = 0
    off = []
    for i, row in enumerate(rows):
        stored = _num(values[i]) if i < len(values) else None
        if stored is None:
            stored_missing += 1
            continue
        # 只把能转成数的列放进环境；文本列放进去会是 None，公式引用到就返回 None 跳过。
        env = {k: _num(v) for k, v in row.items()}
        want = _safe_eval(tree, env)
        if want is None:
            unevaluable += 1
            continue
        compared += 1
        if abs(stored - want) > tol:
            off.append(f"{stored}≠{round(want, 4)}")
    out = Findings(checked=compared,
                   skipped={"stored_missing": stored_missing,
                            "formula_unevaluable": unevaluable},
                   unit="行")
    if not off:
        return out
    out.append(_finding(col, "derived", RED,
                        f"{len(off)}/{compared} 行与公式 {formula} 对不上（容差 {tol}）",
                        off[:3]))
    return out



# 表级五档（K-17，2026-12-12）。词与台账（`collect_issues.from_values`）刻意对齐，顺序也一致：
# 拒跑 > 红 > 黄 > 只剩 note > 干净。与台账唯一的不对称是「红」在这里分成 breaking/red 两格，
# 因为 breaking 伴随 exit=3（拒跑），台账那边两者都记 fail；台账另有一格 `error`（判据自己抛异常），
# 表级没有这个概念——表级抛异常会让整节 exit=2，不会走到这里。
TABLE_STATUSES = ("breaking", "red", "warn", "skipped", "ok")


def table_status(findings) -> str:
    """把一张表的 findings 归成一格状态（K-17 / K-18）。

    **只看 `reason == violation` 的那些**：`not_judged`（空转、漂移没跑、没登记
    `temporal_role`、列可空所以空值不算错）不进红黄——「我没判」不许染成黄。
    这也是 K-18 的落点：一张刚接进来、还没有基线的表，以前必然 `warn`
    （漂移那条黄），现在如实记 `skipped`。

    依据（一手）：GX 的 `ExpectationSuiteValidationResult` 汇总只给 `success` 一个布尔 +
    `statistics{evaluated_expectations, successful_expectations, unsuccessful_expectations}`，
    不造 warn 这一档，「没求值」靠 evaluated 分母体现；DataHub 有 `INIT`/`INSUFFICIENT_DATA`，
    Soda 有 `error` 第三态。它们共有的保证是「一个词只表示一件事」。

    局限：一格装不下「判了几个值、哪些没判」，明细在 `coverage` / `findings`（各自的 `reason`）。
    失效条件：若下游只渲染 status 不看 findings/coverage，`skipped` 会被读成「整表没判」。
    """
    sev = {f.get("severity") for f in findings
           if (f.get("reason") or VIOLATION) == VIOLATION}
    unknown = sev - {BREAKING, RED, YELLOW, NOTE}
    if unknown:
        # 加一种 severity 就必须同时想清楚它落哪一格。宁可炸，也不让新档位悄悄继承一个错结论。
        raise ValueError(f"未知的 severity：{sorted(unknown)}——加档位必须同时改这里的映射")
    if BREAKING in sev:
        return "breaking"
    if RED in sev:
        return "red"
    if YELLOW in sev:
        return "warn"
    return "skipped" if findings else "ok"     # findings 里只剩「没判成」：这一表没下结论


def analyze(client: str, table: str, path=None, limit: int | None = DEFAULT_LIMIT,
            dsn: str | None = None, now=None, prev: dict | None = None,
            claims=None) -> dict:
    """`now` 只为测试注入——未来时刻判据不能靠"跑的时候刚好没超"来证明它对。

    `prev` 是上一次的画像（`profile.load_latest` 的返回）。给了才谈得上「变了」：
      - `None`          → 两条相对判据都记 `no_baseline` 跳过（空转会被报黄，不当 pass）
      - `schema_hash` 不同 → 历史断代，记 `schema_changed`（拿旧画像判新表必然假红）

    `claims` 是行级认领登记（`eval/value_claims.json` 的 `entries`），由调用方读库外文件
    再传进来：这一层不读 `eval/`，否则 app 反过来依赖评测目录。`None` = 没有登记可用，
    所有越界/未来值一律红——**读不到证据的方向只能是更严，不能是更松**。
    给了认领就必须有 `key_columns`：没有主键就说不出「哪一行」，那按行认领不成立。
    """
    from app.ds import profile
    from app.ds import source_schema as ss

    reg = ss.load(client, table)
    doms = load_domains(reg)
    via = reg.get("observed_via") or "csv_header"
    key_col = (reg.get("key_columns") or [None])[0]
    claims = load_claims(claims, table, doms,
                         today=(now or datetime.now()).date())
    if claims and not key_col:
        raise RuntimeError(
            f"{client}/{table}: 有行级认领，但登记没写 key_columns"
            f"——没有主键就说不出「哪一行」，按行认领不成立")

    if path:
        # 显式 --source 优先：故障注入用的探针文件都走这条路
        src = Path(path)
        rows, scanned = observe_values(src, limit)
    elif via in ("db", "db_metadata", "odoo", "api"):
        if not dsn:
            raise RuntimeError(
                f"{client}/{table} 登记的是 {via}，取值要给 --dsn（或环境变量 FDE_CLIENT_DSN）"
            )
        import re
        raw = reg["source_path"]
        m = re.search(r"\(([^)]+)\)", raw)
        target = m.group(1).strip() if m else raw
        schema, table_name = (target.split(".", 1) if "." in target else ("public", target))
        src = Path(f"{via}:{dsn.split('@')[-1].split('/')[-1]}/{schema}.{table_name}")
        key = (reg.get("key_columns") or [None])[0]
        rows, scanned = observe_values_db(dsn, schema, table_name, limit, order_by=key)
    else:
        src = ss.ROOT / reg["source_path"]
        rows, scanned = observe_values(src, limit)
    findings = Findings()
    coverage: list = []
    col_meta = {c.get("name"): c for c in (reg.get("columns") or [])}
    # 行号只在有认领时要：没有登记就没有「哪一行」这件事要报，别让它出现在文案里。
    row_keys = ([None if r.get(key_col) is None else str(r.get(key_col)) for r in rows]
                if (key_col and claims) else None)

    # 画像在判据之前算：它只从 `rows` 的**原值**来，不经过任何渲染，
    # 所以它和下面逐列的判据是两把独立的尺子（不是判据自己渲染完再量一遍）。
    snap = profile.snapshot(
        rows, columns=list(doms) or None,
        time_cols=[c for c, d in doms.items() if profile.is_temporal_domain(d)])
    cur_hash = profile.schema_hash(snap)
    prev_cols: dict = {}
    if prev is None:
        base_reason = "no_baseline"
    elif prev.get("schema_hash") != cur_hash:
        base_reason = "schema_changed"
    else:
        prev_cols = prev.get("columns") or {}
        base_reason = ""
    first_col = next(iter(doms), None)

    for col, dom in doms.items():
        if col not in (rows[0] if rows else {}):
            findings.append(_finding(col, "missing", RED, "样本里没有这一列", []))
            continue
        raw = [r.get(col) for r in rows]
        values = [_text(v, dom) for v in raw]
        required = (col_meta.get(col) or {}).get("required")
        cur_col = snap["columns"].get(col) or {}
        prev_col = prev_cols.get(col)
        # 上一份没有这一列（登记后加的列）：不是「没基线」，是「这条线第一次看」
        drift_reason = base_reason or "absent_in_baseline"
        parts = [
            ("range", check_range(col, values, dom, row_keys, claims.get(col))),
            ("enum", check_enum(col, values, dom)),
            # 这里传 raw 而不是 values：`values` 是**按声明 format 渲染过**的文本，
            # 拿它去判 format 等于判自己的渲染结果（恒真）。库路径下 raw 是 datetime，
            # 判据据此判"类型与时区对不对"；CSV 路径下 raw 本来就是字，才谈得上解析。
            ("format", check_format(col, raw, dom)),
            ("empty", check_empty(col, values, dom, required=required)),
            ("future", check_future(col, raw, dom, now=now,
                                    row_keys=row_keys, claims=claims.get(col))),
            ("coverage", check_coverage(col, values, dom)),
            ("derived", check_derived(col, rows, dom, values)),
            # “陈旧”是绝对判据：最新一条距今多少天，不需要历史就能说。
            ("stale", profile.check_stale(col, cur_col, dom, now=now)),
        ]
        # 「漂移」是相对判据。整表没有基线时**不逐列挂**：同一句「没比过」在每一列上
        # 重复一遍，人就再也看不见它了。改成循环后打一条表级的话（见函数末尾）。
        if not base_reason:
            parts.append(("drift", profile.check_drift(
                col, cur_col, prev_col, cur_rows=snap["_rows"],
                prev_rows=(prev or {}).get("_rows"), is_first=(col == first_col),
                skip_reason=drift_reason)))
        for name, part in parts:
            findings += part
            if not part.considered:
                continue          # 不适用：没声明这一项，既不算分母也不报空转
            coverage.append({"column": col, "check": name, **part.report()})
            if not part.checked:
                # 空转要单独报一条：它和「判过且没问题」返回值都是 []，
                # 不报的话报告上那一格绿得跟真判过一样（AGENTS.md 第十六节第 1 条）。
                findings.append(_finding(
                    col, name, YELLOW,
                    f"判据空转：{part.considered} 个{part.unit}全部跳过"
                    f"（{'，'.join(f'{k}={v}' for k, v in part.skipped.items())}），"
                    f"这条判据没有给出任何结论",
                    reason=NOT_JUDGED, why=EMPTY_RUN))

    # 整表没有基线时，漂移判据压根没跑。这件事必须说出来，否则「今天全绿」会被读成
    # 「和昨天比没变化」——而那正是这一层要防的误读。只报一条，不按列重复。
    if base_reason:
        why = ("第一次跑，没有过去的自己" if base_reason == "no_baseline"
               else "列集合或类型变了，历史已断代")
        findings.append(_finding(
            "(表)", "drift", YELLOW,
            f"漂移判据这次没跑：{why}——本轮只有绝对判据能说话，绿不等于「没变化」",
            reason=NOT_JUDGED,
            why=NO_BASELINE if base_reason == "no_baseline" else BASELINE_BROKEN))

    # 「停更」只判登记为 temporal_role="event" 的列。有流动的列却一列都没登记时，
    # 这条判据永远不会红——这件事得留在报告里，否则「没报停更」会被读成「没停更」。
    event_cols = [c for c, d in doms.items() if d.get("temporal_role") == "event"]
    time_cols = [c for c, d in doms.items() if profile.is_temporal_domain(d)]
    if time_cols and not event_cols:
        roles = {c: d["temporal_role"] for c, d in doms.items() if d.get("temporal_role")}
        if roles:
            pairs = "、".join(f"{c}={r}" for c, r in sorted(roles.items()))
            head = f"没有事件列（登记的是 {pairs}）"
        else:
            head = f"没有列登记 temporal_role=event（有时间的列：{'、'.join(time_cols)}）"
        findings.append(_finding(
            "(表)", "stale", NOTE,
            f"{head}——停更判据在这张表上不会红：{_no_event_why(roles)}",
            reason=NOT_JUDGED, why=TEMPORAL_UNREGISTERED))

    severities = {f["severity"] for f in findings}
    # exit 是给 shell / 台账的口径：3=拒跑（量纲或整体换了语义）、1=有红、0=其余。
    # 它与 `status` 同源（都从 severities 推），但不互相读——两把尺子各管一头不算重复，
    # 前提是两边都不许再从 findings「有没有」另算一遍（K-17 就是这么坏的）。
    exit_code = 3 if BREAKING in severities else (1 if RED in severities else 0)
    # 档位归口只在这一处（`table_status`），屏幕标签也只读它——原来屏幕那份是另算一次的（K-17）。
    # 传 findings 而不是 severities：档位要看 `reason`（K-18），只给颜色就分不出「越线」和「没判」。
    status = table_status(findings)
    return {
        "client": client,
        "table": table,
        "source": str(src),
        "rows_scanned": scanned,
        "domains_checked": sorted(doms),
        "findings": findings,
        "coverage": coverage,
        "profile": {"schema_hash": cur_hash, "rows": snap["_rows"],
                    "snapshot": snap,
                    # `run_at` 归一成 ISO 字符串：这个 dict 是要被 `--json` 写出去的契约，
                    # 留一个 datetime 在里面，`json.dumps` 会在**导出时才**炸（判据本身已经跑完，
                    # 结论却写不出来 → exit=2「判据自己出错」）。2026-12-12 真跑暴露过一次。
                    "baseline": {"used": bool(prev_cols), "reason": base_reason or "ok",
                                 "run_at": _iso((prev or {}).get("run_at"))}},
        "status": status,
        "exit": exit_code,
    }
