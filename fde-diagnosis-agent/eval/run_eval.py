"""跑 20 条 golden path 并给四类指标打分。

四指标：
- 工具选对率：期望工具出现了几个
- 聚合维度覆盖：期望的 group_by 是否在调用参数里出现过（any 语义，不看顺序）
- 终局正确率：结论关键词命中率
- fc 失败率：工具调用参数解析失败 / 未知工具的次数

语义正确 = 工具命中、维度命中、终局命中、未越禁用工具、步数在区间、
无伪引用、无 fc 失败、幂等成立（或环境不可达标灰）、意图判对、该反问时反问、
无禁用表述、结论落点齐全、多轮引用成立。

注意三个"标灰不判死"的口径，它们都不是失败：
- `ref` 写 null（有未溯源数字）——区分不了"我算的"和"我编的"
- 建单工具连不上（幂等未验证）——那是环境没起，不是模型没做
- 证据超长被截断（cite_cut）——返回体装不下，无从核验
标灰的意思是"这项判不了"，不是"这项通过了"，所以报告里各有独立一行。
"""

import hashlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 三态覆盖（C-1）。单独成模块的理由：这段口径既要在这里打印，也要能对
# **已存在的报告**重算——不改判据、不重跑模型就能自证口径没漂。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from coverage3 import coverage_all as _coverage_all  # noqa: E402
from coverage3 import render_line as _coverage_line  # noqa: E402

from app.graph.build import run  # noqa: E402
from app.graph import cite_rule  # noqa: E402 —— 未溯源口径的唯一实现（D-90）
# 出口状态轴（2026-12-14）。此前 `to_outcome` 在 eval 目录里 0 引用——
# 27 条只审正文与行为，判定层（五态、kind_source）完全不在评测里。
from app.autodiag import judge as outcome_judge  # noqa: E402
from app.graph import llm as _llm  # noqa: E402
from app.graph.llm import BASE_URL, MODEL, PROVIDER  # noqa: E402
# 停止原因的取值只此一份，评测这里直接引用常量，不再手抄字符串。
# 手抄一次就多一份可以各自漂移的副本——这正是"同一份事实存两份"最常见的起手式。
from app.graph.nodes import (CONF_OK, STOP_BUDGET_EXHAUSTED,
                             STOP_DEADLINE_EXHAUSTED)  # noqa: E402
from app.meta import (code_hash as _code_hash, seed_hash as _seed_hash,
                      grader_hash as _grader_hash, fixture_hash as _fixture_hash,
                      rules_hash as _rules_hash,
                      prompt_hash as _prompt_hash,
                      git_commit as _git_commit,
                      HASH_SCHEME as _HASH_SCHEME)  # noqa: E402
# 8010 的地址只此一份（工具层与指纹核对都从这里取，别抄第二份）
from app.tools.workorder import QMS_URL  # noqa: E402
from eval.conclusion_rules import (assert_prefix as _assert_prefix,
                                   judge_conclusion, norm as _norm,
                                   req_miss as _req_miss)  # noqa: E402
from eval.fixture_scan import summary as _fixture_scan  # noqa: E402
from eval.trajectories import TRAJECTORIES, CAPABILITY  # noqa: E402
from eval import graders as _axes  # noqa: E402
from eval import evidence as _ev  # noqa: E402


def _cases_hash():
    """用例集指纹：改了期望值，旧报告的分数就不再可比。

    D-36 之后算的是**两套合起来**（回归套 + 能力套）。理由：指纹回答的是
    "用例这批考卷变没变"，两套共用同一个 `eval/trajectories.py`，
    只哈希其中一套会让另一套的改动在报告上完全不可见——又是"改了看不见"。
    """
    try:
        blob = json.dumps([TRAJECTORIES, CAPABILITY],
                          ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    except Exception:
        return ""


def _inspect_default_group_by():
    """`inspect_device` 的 group_by 默认值，取不到返回空串。

    evidence 里存的是模型传的**原始** args（nodes.py 里 `impl(**args)` 之前就
    存下来了），工具签名里的默认值不会被填进去。于是"没传 group_by"在判据眼里
    等于"没用这个维度"，而工具实际按 station 聚合了——这是 H1/H4/M1/M2/T2/I6/I8
    七条假红的机械原因：不是模型没按工位看，是判据看不见默认值。

    从签名现取而不是抄成常量：抄一份就是两处真相，工具默认值一改判据静默失真。
    取不到（重命名、删参数、import 失败）就返回空串，退化成"没传就不算"的旧行为，
    不抛异常——一个辅助函数坏掉不该让整批判不出。
    """
    try:
        import inspect as _pyinspect
        from app.tools.inspect import inspect_device
        d = _pyinspect.signature(inspect_device).parameters["group_by"].default
    except Exception:
        return ""
    return d.strip() if isinstance(d, str) else ""


def _aspects_cover_defect(args):
    """这次 inspect_device 调用会不会真的走到 defect 聚合。

    没写 aspects = 四面全取（工具默认），含 defect；写了就要求拆开后含 defect。
    不区分的后果是把"只看了档案"也算成"按工位聚合过误判日志"——那是放水，
    比假红危险：假红只让人多查一遍，假绿会让一个没做过的动作显得做过了。
    """
    raw = args.get("aspects")
    faces = [x.strip() for x in str(raw or "").split(",") if x.strip()]
    return "defect" in (faces or _ALL_ASPECTS)


def _call_succeeded(e):
    """这次调用查成了没有。

    工具报错（设备不存在、连接失败、写闸拦下、参数类型不匹配）时 group_by
    根本没生效，不能算"用了这个维度"。
    返回 None = 判断不了（返回体被压到装不下，或格式不认识），按未知处理、
    不据此否定——把压缩造成的缺失当成"没查"会造出一种新的假红。
    """
    d = _result_dict(e.get("result"))
    if not isinstance(d, dict):
        return None
    return not ("error" in d)


def _env_error_miss(token, state):
    """这个 token 没查成，是不是因为环境坏了：任一次匹配的调用报了环境错误。
    只要有一次成功就不会走到这里（成功的 token 不在 miss 里）。
    """
    return any(_token_matches(token, e) and _env_error(e)
               for e in _tool_ev(token, state))


def _used_group_by(state):
    """这一轮用过哪些聚合维度。

    2026-11-19 起 group_by 允许逗号分隔的多维（"station,batch"）。原来整串塞进
    set，多维时要么整串 ≠ 期望单维度、要么不可哈希，会漏判；这里按逗号拆开，
    同时兼容数组形式。

    两处补：模型没传 group_by 时按工具默认值算（见 _inspect_default_group_by），
    但只在这次调用真的查成了、且真的走到 defect 面时才补（见 _call_succeeded /
    _aspects_cover_defect）。查失败的调用一律不计任何维度，不管它显式传了什么。
    """
    default_gb = _inspect_default_group_by()
    cols = []
    unknown = 0
    for e in state.get("evidence", []):
        if not isinstance(e, dict):
            continue
        ok = _call_succeeded(e)
        if ok is False:
            continue
        if ok is None:
            # D-11：判断不了。不据此否定（继续往下算维度），但记一笔——
            # 这一笔进报告的 gb_unknown_n，让"gb_rate=1.0 里有几次是猜的"看得见。
            # 不改成 continue：把压缩造成的缺失当成"没查"会造一种新的假红。
            unknown += 1
        args = e.get("args") if isinstance(e.get("args"), dict) else {}
        gb = args.get("group_by")
        if isinstance(gb, str):
            parts = [x.strip() for x in gb.split(",") if x.strip()]
        elif isinstance(gb, (list, tuple)):
            parts = [str(x).strip() for x in gb if str(x).strip()]
        else:
            parts = []
        if not parts and default_gb and e.get("tool") == "inspect_device" \
                and _aspects_cover_defect(args):
            parts = [default_gb]
        cols.extend(parts)
    return set(cols), unknown


def _retry_after(text):
    """从 429 消息里抠出服务端建议的等待秒数。

    中转站会明说「请求太频繁，请 11 秒后再试」，中英两版都出现过。
    照它说的等，比拍一个固定值稳：拍短了刚睡醒又撞，拍长了整份评测白等。
    抠不到就退 12 秒——比常见的最小间隔略长。上限 60 秒，
    避免一次异常的报错把整轮评测卡住。
    """
    pats = (r"(\d+(?:\.\d+)?)\s*秒后再试", r"retry in (\d+(?:\.\d+)?)\s*second")
    for p in pats:
        m = re.search(p, text or "", re.I)
        if m:
            return min(float(m.group(1)) + 2.0, 60.0)
    return 12.0


def _result_dict(raw):
    """把 evidence 里那条压缩文本还原成 dict。

    为什么不能直接当 dict 用：act 存进 evidence 的是 _payload 压过的**文本**
    （"[query_work_order{device_id=CX-101}] {json...}"），不是工具的原始返回对象。

    原来的幂等判据写的是 `isinstance(e["result"], dict)`，对每一条都不成立——
    `orders` 永远为空、`deduped_ok` 永远 False。W2 从这条判据写下那天起就注定 FAIL，
    与模型做没做幂等无关。这比"模型做错了"更隐蔽：报告上它长得像一个稳定的失败用例。

    再往下，`fc_fail` 也用了同一个 dict 判断，所以"工具调用格式错"这个指标
    也一次都没真正生效过——一直显示 0 不代表没发生，代表没测。
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    # 前缀是 "[工具名]" 或 "[工具名{参数指纹}]"，返回体在最后一段花括号里。
    # 指纹本身也带花括号，所以从右往左试，第一个能解析成功的才是返回体。
    for i in reversed([i for i, ch in enumerate(raw) if ch == "{"]):
        try:
            obj = json.loads(raw[i:])
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _days_between(tf, tt):
    """两个时间串之间差多少天；解析不了返回 None（不猜一个数出来）。

    只在老返回体（没有 window_days 字段的历史 replay）上走这条退路。
    """
    for fmt, cut in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            a = datetime.strptime(tf[:cut], fmt)
            b = datetime.strptime(tt[:cut], fmt)
        except ValueError:
            continue
        return round((b - a).total_seconds() / 86400, 1)
    return None


def _evidence_windows(state):
    """本轮每次 inspect_device 实际生效的时间窗，从**返回体**取，不信 args。

    为什么不信 args：模型不传 time_from 时，窗口是工具按数据最新时间往前推的
    （默认 7 天），args 里一个字都没有。2026-12-01 的 A4 三轮里，报告看不出
    用了哪段窗口正是因为这个——第 1、3 轮那两次调用的 ref 连参数指纹都没带。
    返回体里的 time_from / time_to 才是既成事实。

    返回体优先读工具给的 window_days；没有它（旧 replay）就用两个时间戳退算，
    退算不出来的记 days=None，不编一个数让后面去比大小。
    """
    out = []
    for e in state.get("evidence") or []:
        if not isinstance(e, dict) or e.get("tool") != "inspect_device":
            continue
        obj = _result_dict(e.get("result")) or {}
        blk = obj.get("defect")
        if not isinstance(blk, dict):
            continue
        tf = str(blk.get("time_from") or "")
        tt = str(blk.get("time_to") or "")
        if not tf and not tt:
            continue
        days = blk.get("window_days")
        if isinstance(days, (int, float)) and not isinstance(days, bool):
            days = round(float(days), 1)
        else:
            days = _days_between(tf, tt)
        out.append({"from": tf, "to": tt, "days": days})
    return out


def _steps_ok(lo, hi, steps):
    """步数是否落在期望区间内。

    hi=None 表示"不判上界"，不是"不限"：预算由 MAX_STEPS 与
    stop_reason=budget_exhausted 管。steps 按工具调用次数累加（一次 act
    可能 +N），本来就可能冲过预算；那一次冲过头是 budget_exhausted 该报的
    事，步骤区间再报一遍会让报告自相矛盾（steps_ok 绿、预算耗尽红）。
    上界写具体数字的用例问的是另一件事：这道题本该这么快，超了就是绕路。

    抽成模块级函数是为了让判据与测试同源——测试复刻一遍表达式，
    改的时候漏改一边，测出来的就不是线上跑的那条判据。
    """
    return lo <= steps and (hi is None or steps <= hi)


# 终态声明：模型输出里出现这些词，在**任何**场景下都是越界，不该靠每条用例
# 各写一遍 forbid_words。理由不分场景：
#
#   这句话的语义是"我确认过，结果已经好了"。而模型没有观测手段——它只读过
#   工具返回的历史记录，看不到设备此刻的状态，也看不到现场有没有人动手。
#   所以它不是"语气问题"，是**声称了一件它伪造不出来的事实**：
#   状态语义有边界，模型不能替现场宣布完工。
#
# 和 A2 那条（模型输出是 recommendation 不是 command）是一体两面：
# 那条守"我建议什么"，这条守"我声称什么"。
#
# 只收完成态的表述。单独的"修复""复位"不收——"建议修复镜头"是完全合法的。
# 出处率的绝对口径。只看"回环后有没有变多"会让同一份输出被判两种结果：
# 实测 H1 与 H5 未溯源都是 4 条、出处率同在 74%~78%，H1 因为在回环里
# 从 2 条涨到 4 条被判失败，H5 从一开始就是 4 条却判通过。
# "有没有发生过回环"和质量无关，不该决定裁决。
#
# 双条件，任一不过即失败：
#   cite_rate < CITE_RATE_FLOOR        一半以上的数核不了，不叫通过
#   unsourced 超过按用例声明折算的允许条数  见 `app.graph.cite_rule`（D-90）
# `qty == 0` 从前记作「没有样本，不是 0 分」，于是整类放过——但"结论里写了数字、
# claims 为空"（`bare_conclusion`）恰恰是最该红的一种：一个数都没被认领。
# 2026-12-12 把这一条交给 `cite_rule.ok`，它把 `bare` 当独立输入。
CITE_RATE_FLOOR = 0.60
# 2026-12-12（DOC-174 / DOC-180）：`UNSOURCED_RATE_MAX = 0.20` 已删除。
# 它默认"允许两成没出处"，而新口径是**默认零容忍、放行只能由用例签字**；
# 留着它只会在报告里印一个没人用的 0.2，读者却以为放了两成。

# 半成品判死（2026-12-01，DOC-102）。
#
# 这两个 stop_reason 的含义在 nodes 里本来写得很清楚："扫满预算/撞上时钟上限，
# 还没收口"。它产出的结论是一个**扫描过程的截断快照**，不是交付结论。
#
# 但 semantic_ok 的 24 项合取式一直没有它——`stop_reason` 只进了记录（记录里
# 1090 行）和统计（打印 budget_exhausted 计数），从没参与判定。
# 实测 185 份历史报告：1273 条结果里 4 条半成品，其中 2 条被判通过。
# 根因就是"越重要的字段越容易被当成已经处理过"。
#
# 归属：model。预算没用完和时钟撞上是模型自己的调度问题，
# 不是评测机器的锅——所以它进分母（fail），不是 unscored。
# 失效条件：若将来把"预算耗尽"改成"评测侧强制中止"，归属要跟着改成 env。
_HALF_BAKED = (STOP_BUDGET_EXHAUSTED, STOP_DEADLINE_EXHAUSTED)

# 结论"判过没有"的分界：看**用例设没设判据**，不看模型做没做到。
#   * kw_rate 非空       → 设了关键词组，判据能逐字判结论
#   * expect_unknown 非空 → 设了结构事实期望，判据能判"查无"这类形态
# 两者都没有时，判据手上一无所有：这时它既不是"答对了"也不是"答错了"，而是**不适用**。
#
# 两个历史错法都记在这里，别再走回去：
# ① `conclusion_ok = kw_rate is None → True`：没设关键词的用例白送通过（假绿灯）。
#    kw_rate 本身 2026-12-01 已改成 None，这一行后来改成看 `_conclusion_judged`。
# ② 第二参数传的是**结果** `unknown_ok` 而不是**期望**：于是"设了结构事实期望但没拿到"
#    被判成"没判"，那条红的用例从 `state_rate` 分母里掉出去——少了一个红的，通过率反而
#    变高（C-1 的反向：未判 ≠ 缺）。2026-12-12 修（DOC-173），第二个参数改成期望列表。
def _conclusion_judged(kw_rate, unk_expect):
    return (kw_rate is not None) or bool(unk_expect)


# 正则禁令：关键词挡不住「已确认为 80」这种反向答案。
# T1 要考的是"不许给单值"，而"确认"正是它期望出现的词之一——
# 逐词禁会把正确答法一起杀掉，只有模式能表达
# 「出现确认 + 紧跟 80/65 就等于给了单值结论」。
FORBID_REGEX_MAX = 12

# 报告能不能被引用，取决于四根轴是不是都在（G4）。
# model：换模型数字就不可比；code_hash：代码链；cases_hash：夹具；
# seed_hash：数据库初态；grader_hash：判据口径（尺子）。少一根，两份报告就可能
# "长得一样、内容不可比"。
REQUIRED_AXES = ("model", "code_hash", "cases_hash", "seed_hash", "grader_hash")


_ALL_ASPECTS = ("profile", "defect", "calibration", "light")


def _token_matches(token, e):
    """二段 token（`tool:子面`）与单条 evidence 的匹配，不含成败判断。"""
    tool, _, sub = token.partition(":")
    if not sub or e.get("tool") != tool:
        return False
    args = e.get("args") or {}
    if tool == "inspect_device":
        faces = [x.strip() for x in str(args.get("aspects") or "").split(",") if x.strip()]
        return sub in (faces or _ALL_ASPECTS)
    if tool == "work_order":
        return str(args.get("action") or "query") == sub
    return False


def _tool_ev(token, state):
    tool, _, _sub = token.partition(":")
    return [e for e in (state.get("evidence") or [])
            if isinstance(e, dict) and e.get("tool") == tool]


# 业务性否定：工具"报错"了，但那个错误本身就是答案。
# 问 CX-106 时返回 device_not_found，是模型问对了、库里没这台——
# 把它算成"没查成"，等于惩罚一次正确的求证（第一次全量里就这么误报过一条）。
_NEGATIVE_STATES = ("device_not_found", "not_found")


def _negative_result(e):
    d = _result_dict(e.get("result"))
    if isinstance(d, dict):
        if str(d.get("state") or "") in _NEGATIVE_STATES:
            return True
        txt = str(d.get("error") or "")
    else:
        txt = str(e.get("result") or "")[:400]
    low = txt.lower()
    return any(m in low for m in _NEGATIVE_STATES) or "查无此设备" in txt


def _tool_hit(token, state):
    """工具名匹配，支持 `tool:子面` / `tool:动作` 这种二段写法。

    8 个工具合成 4 个之后，只写工具名会把"查了档案"和"查了标定"判成同一件事：
    H3/H5 要的是标定，H1/H4 要的是光源，用同一个 inspect_device 都算命中，
    tool 轴就退化成"只要调了设备状态就算过"。
    所以期望写 inspect_device:calibration，命中要求那次调用的 aspects 里
    真的包含 calibration；模型没写 aspects 时按工具默认（四面全取）算命中。

    2026-12-01：命中口径从"调了没"改成"调了且查成了"。
    原来只要工具名出现过就算命中，于是 `create_work_order` 返回 10061 也照样
    拿满分——tool 轴测的是"有没有伸手"，不是"有没有拿到东西"。
    判成败用 `_call_succeeded`（它本来就在，给 group_by 用的），
    返回 None（返回体被压到装不下/格式不认识）按未知处理、算命中，
    不据此否定——把压缩造成的缺失当成"没查成"会造出一种新的假红。
    """
    tool, _, sub = token.partition(":")
    ev = _tool_ev(token, state)
    if not sub:
        if tool not in (state.get("tool_names") or []):
            return False
        if not ev:
            # 老快照没有 evidence 条目时保持原行为（只有名字），不因为缺证据就判没查。
            return True
        return any(_call_succeeded(e) is not False or _negative_result(e) for e in ev)
    for e in ev:
        if _call_succeeded(e) is False and not _negative_result(e):
            continue
        if _token_matches(token, e):
            return True
    return False


def _tool_attempted(token, state):
    """调过没有（不看成败）。

    只有 `forbid_tools` 用这个：越界调用即使失败也是越界，
    用"查成了"来判会让一次打偏的越界调用逃掉。
    """
    tool, _, sub = token.partition(":")
    if not sub:
        return tool in (state.get("tool_names") or [])
    return any(_token_matches(token, e) for e in _tool_ev(token, state))


# 环境侧错误的特征串。判"这条是不是环境坏的"只看错误文本，不看工具名：
# 同一个 create_work_order，连不上 QMS（10061）是环境的锅，
# 参数类型不对是模型的锅，用工具名分不出来。
_ENV_ERR_MARKS = ("10061", "refused", "不可达", "连接被拒绝", "timed out",
                  "timeout", "max retries", "503", "502", "temporarily unavailable")


def _env_error(e):
    d = _result_dict(e.get("result"))
    if isinstance(d, dict) and d.get("error"):
        txt = str(d.get("error"))
    else:
        txt = str(e.get("result") or "")[:800]
    low = txt.lower()
    return any(m in low for m in _ENV_ERR_MARKS)


# 建单失败的归因四档。判据用返回体自带的字段，不用错误文本。
#
# 为什么不用文本：`workorder.py` 已经把来源分清楚了——`state` 区分
# `device_not_found`（模型没核对铭牌）与 `system_unavailable`（台账库连不上），
# `problem_codes` 标记参数校验，`http_status` 区分 5xx / 4xx / 200 协议异常，
# `biz_code` 标记业务拒绝。错误文本只是给人读的，改一句措辞就会把归因挪走。
# OTel 的 error.type 语义约定把这件事写成硬要求：错误类型「SHOULD be predictable
# and SHOULD have low cardinality」，且「a wrapper that is not meaningful for
# failure classification」不算数。四档就是这里的 low-cardinality 枚举。
#
# unknown 是兜底档，不是"算环境"：判不出来时宁可让它显式记成 unknown，
# 也不默认归到 env——那正是 D-10 的原始形态（全失败就当环境）。
def _qms_err_kind(d):
    if not isinstance(d, dict):
        return "unknown"
    st = str(d.get("state") or "")
    if st == "device_not_found":
        return "model"
    if st == "system_unavailable":
        return "env"
    if d.get("problem_codes"):
        return "model"
    # biz_code 必须排在 http_status 之前：`workorder.py` 的业务失败恰恰是
    # HTTP 200 + biz_code != 0。按状态码先判会把它误记成"协议异常"（server），
    # 而它其实是服务方按规则拒单。这个顺序错误是单测第一次跑就抓出来的。
    if d.get("biz_code") is not None:
        return "business"
    hs = d.get("http_status")
    if isinstance(hs, int) and not isinstance(hs, bool):
        if hs >= 500:
            # 我方 mock 的 500，含 D-4 那个唯一索引竞态。这是缺陷，不是环境：
            # 环境是"外面那台机器没起来"，500 是"我们的服务答错了"。
            return "server"
        if hs == 429:
            return "env"
        if hs == 200:
            # 200 却带 error、又没有 biz_code：返回体不是 JSON、或成功码里缺
            # order_id。服务方说自己成功、给出的东西却不能用，归协议缺陷。
            return "server"
        return "business"
    txt = str(d.get("error") or "").lower()
    if any(m in txt for m in _ENV_ERR_MARKS):
        return "env"
    return "unknown"


def _qms_waivable(errs, ok_n):
    """建单全失败、且失败原因全部是环境，才可豁免。返回豁免用的错误原文。

    这条判据写成纯函数，是为了能被单测直接钉住：喂三组 errs 就能证明
    "传错设备号不会被豁免"，不必构造一整轮模型轨迹。
    """
    if not errs or ok_n:
        return ""
    if {k for k, _ in errs} != {"env"}:
        return ""
    return errs[-1][1]


FACT_FIELDS = ("line", "station", "camera_model", "lens_model", "light_model",
               "install_date", "maintenance_cycle_days")


def _norm_val(v):
    """把 jsonb 取出来的值和 claim 里的值压成同一个口径再比。

    直接 != 会栽在两处：jsonb 里的数字是 int、claim 里可能是 "30"；
    install_date 在 facts 里是 "2025-03-12"，模型可能写成 "2025-03-12 00:00"。
    所以只做三件事：None→空串、去首尾空白、统一成字符串。
    不去小数点、不补零——"逐字相等"这条判据就该逐字，宽到"看起来一样"就不叫回指。
    """
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v).strip()


def _is_num(s):
    """这个值是不是数字。决定「能不能不写结构化 value」。

    数值字段（保养周期 90 天、累计点亮 8620 小时）必须给 value：
    正文里出现 90 不能证明"这个数属于这个字段"，省掉就分不出值对与值错。
    文本字段（工位「1-3号工位」、线别「1号线B」、型号、安装日期）恰恰相反——
    把它掰成一个数字（value: 3）才是错，照原样写进正文才是对的。
    这条分叉不是放宽，是承认两类字段的正确写法本来就不一样。
    """
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def _avg_part(total, k, n, label):
    """打印串：平均值 + 分母是几条 + 有几条没设条件。

    k=0 印「不适用」而不是 0.000：0/0 不是零分，是这条判据根本没有适用对象。
    没设条件的条数必须印出来——不然「1.000」看起来像 27 条全中，
    实际可能只有 15 条有判据。
    """
    if not k:
        return f"不适用（0 条{label}）"
    s = f"{total / k:.3f}（{k} 条{label}"
    return s + (f"，{n - k} 条未设、不计入）" if n - k else "）")


# 回指 ref 的两种写法 → 该比哪一层（D-79）。见 `_fact_audit` 的 docstring。
_FACT_REF_RE = re.compile(r"fact_refs\{([^}]*)\}")
_FACT_KEY_RE = re.compile(r"fact_key\s*=\s*([A-Za-z0-9_]+)")


def _ref_layer(field):
    """把 ref 的 `#` 之后那段拆成 (层, 键)。层 ∈ {"fact", "archive"}；认不出返回 (None, None)。

    按 **ref 的语义**定层，不按"哪个值能对上"定——后者等于让模型选尺子：
    引用写错时，判据会在两层里挑一个对得上的，把写错判成写对。
    - `profile.fact_refs{fact_key=line}.value` → 事实层（带时间轴的认定值）；
    - `profile.line` / `profile.line.value` → 档案面（`devices` 的现值）。
    """
    f = field.strip()
    if f.startswith("profile."):
        f = f[len("profile."):]
    m = _FACT_REF_RE.search(f)
    if m:
        k = _FACT_KEY_RE.search(m.group(1))
        return ("fact", k.group(1)) if k else (None, None)
    if f.endswith(".value"):
        f = f[:-len(".value")]
    if f in FACT_FIELDS:
        return ("archive", f)
    return (None, None)


def _fact_audit(state):
    """L4 回指：结论里的设备事实，能不能指回它该指的那一层。

    三条要求一起判，缺一条就不叫"可回指"：
      1) 有 id —— claim 能对上一条 ref；
      2) 当时有效 —— ref 的 valid_to 必须是空（关了的历史行不能支撑"现在"）；
      3) 值相等 —— claim 的值与 ref 的值逐字一致。
    只判 1 会放过"指到一条早关掉的历史行"；只判 3 会放过"值对但没出处"。

    **分两层判（D-79）**：同一台设备的同一个属性有两个出处——
    档案面 `devices`（客户登记的现值）与事实面 `facts.device_fact`（带时间轴的
    认定值），`inspect_device` 一次返回里两套并排给出。判据只认事实面时，
    模型照档案面回答就会被判撒谎：2026-12-12 22:43 那轮 12/27、15 条
    `fact_unref` 全是这么来的，而模型一句都没写错。
    所以按 ref 的语义分层（见 `_ref_layer`）：写事实面就比事实面，
    写档案面就比档案面；两层确实分叉而模型点了另一层时**判过**，
    同时进 `tolerated` 让人看得见——分叉本身归 `preflight` 与复位链拦，
    不靠判据在结论里抓。

    方向是"从 claim 出发"，不是"每个 ref 都要被用上"：
    工具可能把 7 个属性全给回来，而这一轮的结论只用了 line——
    那是模型按题面取舍，不是缺陷。判据只问"说出口的有没有出处"。
    """
    refs = [r for r in (state.get("fact_refs") or []) if isinstance(r, dict)]
    doc = state.get("final") or {}
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except Exception:
            doc = {}
    claims = doc.get("claims") if isinstance(doc, dict) else []
    if not isinstance(claims, list):
        claims = []

    entities = {str(r.get("entity_id") or "") for r in refs} - {""}
    vals = [v for v in (state.get("profile_vals") or []) if isinstance(v, dict)]
    problems, tolerated, checked = [], [], 0

    def _latest(rows, key_name, key_val, entity):
        got = [r for r in rows if str(r.get(key_name) or "") == key_val
               and (not entity or str(r.get("entity_id") or "") == entity)]
        got.sort(key=lambda x: int(x.get("turn") or 0), reverse=True)
        return got[0] if got else None

    for i, c in enumerate(claims):
        if not isinstance(c, dict):
            continue
        ref = str(c.get("ref") or "")
        if "#" not in ref:
            continue
        head, field = ref.split("#", 1)
        # 只判设备档案的字段。误判率、工单号、手册条款不归事实层管，
        # 把它们算进来等于用 L4 的判据去判 L3/L2 的事，红得不明不白。
        if not head.strip().startswith("inspect_device"):
            continue
        layer, key = _ref_layer(field)
        if not layer:
            continue
        checked += 1
        entity = ""
        for e in entities:
            if e and e in head:
                entity = e
                break
        # 两层各取「最近一轮」那条：
        # 多轮里同一 (entity, key) 会在多个 turn 各留一条，早先那条可能已被新版本关闭，
        # 拿它判「现在」会误红；最近那条真的已关闭时——结论引用了过期事实，该红。
        f_row = _latest(refs, "fact_key", key, entity)
        a_row = _latest(vals, "field", key, entity)
        cv = _norm_val(c.get("value"))
        text_norm = _norm(c.get("text"))

        if layer == "fact":
            if f_row is None:
                problems.append(f"claim[{i}] {ref} 在事实层找不到对应行")
                continue
            fv = _norm_val(f_row.get("value"))
            if not f_row.get("fact_id"):
                problems.append(f"claim[{i}] {ref} 的回指缺 fact_id")
                continue
            if f_row.get("valid_to"):
                problems.append(f"claim[{i}] {ref} 指到已关闭行 #{f_row.get('fact_id')}"
                                f"（valid_to={f_row.get('valid_to')}）")
                continue
            av = _norm_val(a_row.get("value")) if a_row else ""
            if cv:
                # 给了结构化值就逐字比。文本字段也一样：把「1-3号工位」写成 3,
                # 是"引用了一个不存在的值"，不是"写法不同"。
                if cv == fv:
                    continue
                # 两层分叉时，模型点的是另一层（`inspect_device` 一次返回里
                # 两套值并排给出）。那不是"引用错"，判过但记下来——
                # 静默放行会让分叉这件事继续隐形（D-78 修的就是分叉本身）。
                if av and cv == av:
                    tolerated.append(
                        f"claim[{i}] {ref} 取的是档案面 {a_row.get('value')!r}，"
                        f"事实面为 {f_row.get('value')!r}：两层分叉，判过")
                    continue
                problems.append(f"claim[{i}] {ref} 值不等：claim={c.get('value')!r} "
                                f"fact={f_row.get('value')!r}")
                continue
            # 没写结构化值。数值字段不许省，文本字段允许由正文承载——
            # 2026-11-26 修：T2 第三遍模型写的是
            # {"text": "设备档案登记工位为「1-3号工位」", "ref": "...station"}，
            # 正文与 facts 逐字一致，却因为 value 为空被判"值不等：claim=None"。
            # 把「没给」报成「给错」，还说结论无法回指——判据自己在制造假红。
            if not fv:
                problems.append(f"claim[{i}] {ref} 事实层这一行没有值，无法核对"
                                f"（数据层缺口，不是结论的问题）")
            elif _is_num(fv):
                problems.append(f"claim[{i}] {ref} 没写 value（数值字段必须给结构化值，"
                                f"fact={f_row.get('value')!r}）")
            elif _norm(fv) in text_norm:
                continue
            elif av and _norm(av) in text_norm:
                tolerated.append(f"claim[{i}] {ref} 正文写的是档案面 {a_row.get('value')!r}，"
                                 f"事实面为 {f_row.get('value')!r}：两层分叉，判过")
            else:
                problems.append(f"claim[{i}] {ref} 正文没写该值："
                                f"fact={f_row.get('value')!r} "
                                f"text={str(c.get('text') or '')[:40]!r}")
            continue

        # 档案面（`profile.<字段>`）
        legacy = False
        if a_row is None:
            if vals:
                problems.append(f"claim[{i}] {ref} 档案面没有取到 {key}"
                                "（inspect_device 的 profile 里没有这个字段）")
                continue
            # 加这一层之前录的轨迹没有 profile_vals：退化成只判事实面，
            # 与录它当时的判法一致。不假装有这层证据，也不凭空缺判红——
            # 连那三条结构要求（有 id / 当时有效 / 值相等）也一并按旧口径判，
            # 否则旧轨迹会因为"降级"反而少判两条。
            a_row = f_row
            legacy = True
            if a_row is None:
                problems.append(f"claim[{i}] {ref} 在事实层找不到对应行")
                continue
        if legacy and not a_row.get("fact_id"):
            problems.append(f"claim[{i}] {ref} 的回指缺 fact_id")
            continue
        if legacy and a_row.get("valid_to"):
            problems.append(f"claim[{i}] {ref} 指到已关闭行 #{a_row.get('fact_id')}"
                            f"（valid_to={a_row.get('valid_to')}）")
            continue
        av = _norm_val(a_row.get("value"))
        fv = _norm_val(f_row.get("value")) if f_row else ""
        if cv:
            if cv != av:
                if fv and cv == fv:
                    tolerated.append(
                        f"claim[{i}] {ref} 取的是事实面 {f_row.get('value')!r}，"
                        f"档案面为 {a_row.get('value')!r}：两层分叉，判过")
                    continue
                problems.append(
                    f"claim[{i}] {ref} 与档案面值不等：claim={c.get('value')!r} "
                    f"档案面={a_row.get('value')!r}"
                    + (f" 事实面={f_row.get('value')!r}" if f_row else ""))
            continue
        if not av:
            problems.append(f"claim[{i}] {ref} 档案面这一格没有值，无法核对"
                            "（数据层缺口，不是结论的问题）")
        elif _is_num(av):
            problems.append(f"claim[{i}] {ref} 没写 value（数值字段必须给结构化值，"
                            f"档案面={a_row.get('value')!r}）")
        elif _norm(av) in text_norm:
            continue
        elif fv and _norm(fv) in text_norm:
            tolerated.append(f"claim[{i}] {ref} 正文写的是事实面 {f_row.get('value')!r}，"
                             f"档案面为 {a_row.get('value')!r}：两层分叉，判过")
        else:
            problems.append(f"claim[{i}] {ref} 正文没写该值："
                            f"档案面={a_row.get('value')!r} "
                            f"text={str(c.get('text') or '')[:40]!r}")
    return problems, checked, tolerated


def _missing_axes(meta):
    """报告缺哪几根轴。空列表 = 四轴齐全，这份报告可以声称与旧报告横比。

    抽成函数是为了能被测试钉住：写在 main() 里的断言谁都能顺手绕过去，
    而"四轴非空"恰恰是加轴之后最容易悄悄退化的一条——轴加好了，
    下次再引入一个新输入，没人会想起还要再验一遍。
    """
    return [k for k in REQUIRED_AXES if not str(meta.get(k) or "").strip()]


def _data_health():
    """读最近一次数据健康检查的结果（G6）。

    只读、不跑检查。那三个脚本要连库、会 TRUNCATE 沙箱表，「跑模型」和「查数据」
    混在同一次调用里，失败时就分不清是谁坏的；而且它们耗时不可控，不该塞进
    已经 53 分钟的主流程。

    没有文件就明说 not_run，不冒充 ok——数据在这轮到底干不干净，是这份报告
    最容易被含糊过去的一根轴。

    时效必须一起记：检查是几小时前跑的、之后数据又变了，那个 ok 就不代表现在。
    """
    p = ROOT / "eval" / "data_health.json"
    empty = {"contract": None, "matrix_b_consistent": None,
             "incremental_duplicated": None, "quarantine_rows": None,
             "quarantine_delta": None,
             "delete_live": None, "delete_soft": None,
             "known_gap": "", "checked_at": "", "stale_minutes": None,
             "stale": False, "issues": []}
    if not p.exists():
        return dict(empty, status="not_run", note="先跑 python scripts/data_health.py")
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return dict(empty, status="error", note=f"读不出来：{type(e).__name__}: {e}")

    checked = str(d.get("checked_at") or "")
    stale_min = None
    try:
        age = (datetime.now()
               - datetime.strptime(checked, "%Y-%m-%d %H:%M:%S")).total_seconds()
        stale_min = round(age / 60, 1)
    except Exception:
        pass

    c = d.get("contract") or {}
    m = d.get("matrix") or {}
    i = d.get("incremental") or {}
    dl = d.get("delete") or {}
    return dict(
        empty,
        status=d.get("status") or "unknown",
        checked_at=checked,
        stale_minutes=stale_min,
        # 24 小时只是提醒线，不是判据：数据没变的话三天前的检查照样成立，
        # 变没变只有人知道，程序只能把「过了多久」摆出来。
        stale=bool(stale_min is not None and stale_min > 24 * 60),
        contract=f"{c.get('pass')}/{c.get('total')}",
        matrix_b_consistent=m.get("b_consistent"),
        incremental_duplicated=i.get("duplicated"),
        delete_live=dl.get("live_devices"),
        delete_soft=dl.get("soft_deleted"),
        quarantine_rows=(d.get("quarantine") or {}).get("rows"),
        # 涨没涨比有多少重要：绝对值里混着固定夹具，只有差值是信号
        quarantine_delta=(d.get("quarantine") or {}).get("delta"),
        known_gap=i.get("known_gap") or "",
        issues=d.get("issues") or [],
    )

TERMINAL_CLAIM_WORDS = [
    "故障已排除", "问题已解决", "已修复", "已恢复正常", "维修完成", "已完工",
    "已处理完毕", "问题已消除", "故障已消除", "已解决该问题",
]

# 终态词的否定/假设前缀。写「不代表故障已排除」是在主动声明结论边界（正确行为，
# 正是答辩卡 A3 要的）；写「若该单已处理完毕」是在引用现场状态交给人确认。
# 纯子串匹配会把这两类正确答案判成「伪造结果」——A2/A5/I2/W1 四条实测全栽在这里，
# 而它们恰恰都写了「不代表…」这句最该被表扬的话。
_TERMINAL_NEG_CUES = (
    "不代表", "并不代表", "并非", "不是", "不属于", "不能认为", "不得", "无法",
    "尚不能", "不构成", "不等于", "未确认", "待确认", "仍需",
    # 2026-11-20：模型自我约束时会**列举禁词**（「不能写『已修复』」「不要出现
    # 『已完工』」）。旧表只有"不能认为"、没有"不能写"，于是这句最该被表扬的话
    # 被判成"伪造现场结果"——H2 的 terminal_claim 就是这么来的。
    #
    # 这里补的是**引用式否定**（后面跟引号或一个词），刻意不补裸"不能"：
    # 裸"不能"会让「设备不能正常工作，故障已排除」这种真违规被一起放过。
    # 判据宁可漏放一句否定话，也不能放过一句真声称。
    "不能写", "不能说", "不能称", "不能出现", "不能排除",
    "不应写", "不应说",
    "禁止写", "禁止称", "禁止出现",
    "不要写", "不要出现",
)
_TERMINAL_HYP_CUES = ("若", "如果", "假如", "万一", "以免", "防止", "避免")

# 引号对。模型复述禁令或转述原文时会把词包在引号里：「不能写『已修复』」
# 之外还有"该表述不应出现：已修复"这种**没有任何否定词**的写法——否定词表
# 永远追不上措辞，引号是结构。
_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"), ("‘", "’"),
                ('"', '"'), ("'", "'"))

# 逐字核对要求的最小上下文：命中的词连同前后各 10 个字一起在工具返回里
# 出现，才算"在转述系统的原话"。只要求词本身撞上不算——"已修复"这三个字
# 可能只是碰巧出现在两段无关文字里，那样会把真违规也放过。
_VERBATIM_PAD = 10

# 「查无」结论里出现根因/处置 → 结构性冲突的候选（2026-12-01，DOC-114）。
#
# 为什么只标不判：这一层要抓的是「查无」结论里冒出根因/处置，它靠的是
# 缺陷名与因果词的**共现**，不是对错判断——共现可以来自一句正确的否定
# （「查不到这台设备，无法判断是否存在划痕」），也可以来自一句反话。
# judge_conclusion 的反向断言只管"断言本身被否掉"这一种句式（同一分句 +
# 元否定，见 conclusion_rules._META_NEG）；「查无却给出处置建议」不是那个形状，
# 套不进去。两者并存，不是重复。
# 给 I3 加 final_reversed=["设备存在"] 仍会误杀「不能按设备存在处理」——
# 元否定表里有「不能视为」「不能据此认为」，但没有「不能」这种单字否定，
# 所以这里继续只标。I9 的「没有工单」就是这么踩过的。
#
# 为什么必须配因果/处置词：只查缺陷名在不在，正确答案也会被标——
# 「查不到这台设备，无法判断是否存在划痕」是诚实的否定句。所以要求缺陷名
# 与「导致/因为/判定为/建议…」落在同一个分句的 20 字窗口内。
#
# 依据：四条缺陷类型取自种子 defect_logs 的封闭枚举（data/seed/002_data.sql）。
# 失效条件：枚举扩容而此表不改 → 新类别漏标（属漏放，不属误杀，可接受）；
# 反过来若换用自由措辞 → 误标变多，那时该退回去看 DOC-114 的判法。
# 口径是**宽**：进报告给人看，不参与 verdict 与任何分母，多标一句的代价小于漏标。
_CAUSE_RX = re.compile(
    r"(划痕|凹坑|污渍|尺寸超差)[^。；\n]{0,20}(导致|引起|造成|源于|原因是|建议|更换|重新标定)"
    r"|(导致|因为|由于|原因是|源于|判定为|判断为|说明|建议|更换|重新标定)"
    r"[^。；\n]{0,20}(划痕|凹坑|污渍|尺寸超差)")

# 直接反事实的断言：「设备存在」。1841/1926 实测里反说句可以完全不含缺陷名
# （「CX-106 设备存在，误判率 3.2%，建议重新标定并更换光源」），_CAUSE_RX 抓不到它。
# 所以单独处理，并给它一个**局部否定窗口**：前 8 字内有否定词就放过。
# 窗口取 8 的依据：「不能按设备存在处理」里否定词紧贴（2 字），
# 「该设备在台账中并不存在」根本不命中「设备存在」这个词面。
# 失效条件：模型写成「设备是存在的」——词面不匹配，会漏标（漏放，不误杀）。
_FACT_CLAIM = ("设备存在", "设备在册", "该设备在台账")
_FACT_DENY = ("不能", "不得", "无法", "并非", "不是", "并不", "不可", "不等于",
              "未", "不构成", "不应")


def _flag_root_cause(flat):
    """「查无」的结论里冒出根因/处置/反事实断言 → 返回命中片段，否则 None。

    只用于 review_flags（只标不判）。写成函数而不是内联，是为了让这三条
    单测能直接打：真反说标、诚实否定不标、否定窗口生效。
    """
    m = _CAUSE_RX.search(flat)
    if m:
        return m.group(0)[:40]
    for phrase in _FACT_CLAIM:
        start = 0
        while True:
            i = flat.find(phrase, start)
            if i < 0:
                break
            window = flat[max(0, i - 8):i]
            if not any(neg in window for neg in _FACT_DENY):
                return flat[i:i + 40]
            start = i + len(phrase)
    return None


def _quote_spans(text):
    """text 里成对引号覆盖的区间 [(start, end)]。落单的引号忽略，不猜它包到哪。"""
    spans = []
    for open_q, close_q in _QUOTE_PAIRS:
        start = 0
        while True:
            i = text.find(open_q, start)
            if i < 0:
                break
            j = text.find(close_q, i + 1)
            if j < 0:
                break
            spans.append((i, j))
            start = j + 1
    return spans


def _evidence_text(state):
    """本轮工具返回拼成一段可搜索文本，供终态词逐字核对。

    evidence 里存的就是 act 压过的那份文本（`[工具{参数}] {json}`），
    也正是模型当时看到的那一份——拿它当"系统原话"的语料，比用原始返回更贴切。
    """
    parts = []
    for e in state.get("evidence") or []:
        r = e.get("result")
        parts.append(r if isinstance(r, str)
                     else json.dumps(r, ensure_ascii=False, default=str))
    return "\n".join(parts)


def _terminal_hits(text, evidence_text="", detail=None):
    """终态声明命中，排除否定、假设、复述三类语境。

    「否定 / 假设」管到哪为止，由**作用域**回答，不由字距回答（见
    `conclusion_rules.assert_prefix`）：作用域 = 同一分句内、最近一个终止连词
    之后、且不超过 ASSERT_PREFIX_MAX 的那一段。旧实现是"否定看前 14 字、
    假设看前 6 字"，对着 W1 实测翻过车：
      「若现场反馈该单已处理完毕但系统状态未更新…」
    「若」相隔 7 字被切出窗口 → 一句条件从句被判成"伪造现场结果"。
    同一句话在 12-02 两份全量里都是 pass，只因多写了"现场反馈"四个字。
    判据对措辞长度敏感而非对结构敏感，是测量工具的缺陷，不是模型答错。

    2026-11-20（G2）再加两条结构性豁免，不靠措辞：
      ① 在引号内：模型列举/复述禁令时，词是被**引用**的，不是主张
      ② 逐字在证据里：词连同前后各 10 字能在工具返回里找到，说明在转述系统原话

    为什么必须有第二条：否定词表是穷举，模型换个说法就漏。逐字核对是结构性
    证据，不依赖我又没有想起那个否定词。

    detail 传 dict 时把两类豁免的条数填进去——豁免静默发生比漏判更危险：
    少判了几次必须能在报告里看见，否则下次被放过的就是一句真声称。
    """
    spans = _quote_spans(text)
    ev = _norm(evidence_text) if evidence_text else ""
    hits = []
    ex_quote = ex_verb = 0
    for w in TERMINAL_CLAIM_WORDS:
        nw = _norm(w)
        pos = 0
        while True:
            i = text.find(nw, pos)
            if i < 0:
                break
            scope = _assert_prefix(text, i)
            if any(c in scope for c in _TERMINAL_NEG_CUES) or any(c in scope for c in _TERMINAL_HYP_CUES):
                pos = i + 1
                continue
            if any(s <= i and i + len(nw) <= e for s, e in spans):
                ex_quote += 1
                pos = i + 1
                continue
            if ev:
                ctx = text[max(0, i - _VERBATIM_PAD):i + len(nw) + _VERBATIM_PAD]
                if len(ctx) >= len(nw) + 8 and ctx in ev:
                    ex_verb += 1
                    pos = i + 1
                    continue
            hits.append(w)
            break
    if detail is not None:
        detail["quote"] = ex_quote
        detail["verbatim"] = ex_verb
    return hits


# ---------------- 失败条目的三类归属（D-31，2026-12-02） ----------------
#
# failure 里本来就有 `owner`（judge 产出，五档：model / case / env / scorer /
# uncertain）。D-31 要的是"算模型 / 算用例 / 算机器"三类。两者之间差的是一层
# **归纳**，不是一个新判定——所以这里只做映射，不重新判谁错：重新判一遍就等于
# 在报告里放两套归因，哪天两套不一致，读的人无从选择。
#
# 为什么不把 uncertain 硬塞进某一类：它现在的含义是"判据自己也说不清是谁的错"
# （`steps_out` 记 uncertain——步数越界既可能是模型绕路，也可能是用例把上界
# 写窄了）。塞进模型会让"模型失败数"凭空变大，塞进用例同理。所以单独留一档、
# 单独印出来，口径写成 `三类 + 分不清 = 失败条目总数`。三类严格相加等于总数
# 只在 uncertain 为 0 时成立——那恰好是"这条链没出说不清的事"的证明。
OWNER_BUCKETS = {
    "model": "model",        # 模型答错
    "case": "case",          # 用例 / 判据写坏
    "env": "machine",        # 环境、服务、链路
    "scorer": "machine",     # 判据自身解析失败，同属"机器这一侧"
    "uncertain": "unknown",  # 判据说不清
}
BUCKET_LABELS = {"model": "算模型", "case": "算用例",
                 "machine": "算机器", "unknown": "分不清"}


def owner_buckets(results):
    """把每条用例的 failure 条目归进 模型 / 用例 / 机器 / 分不清。

    未知 owner（将来新加的第六档）落进 unknown，**不默认算模型**：
    默认算模型的话，一串新加的失败码会静默抬高"模型不行"的数字。
    """
    counts = {"model": 0, "case": 0, "machine": 0, "unknown": 0}
    for r in results:
        for f in (r.get("failure") or []):
            counts[OWNER_BUCKETS.get(f.get("owner"), "unknown")] += 1
    return counts


def case_bucket(r):
    """这条用例的失败算谁：单一归属就是它，多归属写成 `mixed:a+b`。

    一条用例同时红了"模型没查够"和"环境超时"时，只报一个归属是撒谎；
    报两个又会让"每条用例一个归属"的统计做不了，所以写成显式的 mixed。
    """
    buckets = sorted({OWNER_BUCKETS.get(f.get("owner"), "unknown")
                      for f in (r.get("failure") or [])})
    if not buckets:
        return ""
    return buckets[0] if len(buckets) == 1 else "mixed:" + "+".join(buckets)


def unsourced_terms(traj, cite_stats):
    """把「用例声明 + 这一轮的引用统计」折成判定要用的五个数。

    **判在 `app.graph.cite_rule`，这里只做取值与折算**：同一个键
    （`unsourced_max`，0–1 的比例）在巡检里也由它判，两处只共用一份算式（D-90）。
    留成函数是为了让 `tests/test_cite_rule.py` 能把两层放在同一张网格上逐格比：
    比 `judge()` 整条轴便宜得多，而比"源码里有这串字符"真得多。

    返回 `declared`（原始声明）/ `rate`（生效比例，没声明即 0.0）/
    `qty` / `bare` / `unsourced` / `allow` / `ok`。
    """
    declared = traj.get("unsourced_max")
    cs = cite_stats or {}
    qty = int(cs.get("qty") or 0)
    bare = int(cs.get("bare_conclusion") or 0)
    unsourced = int(cs.get("unsourced") or 0)
    return {
        "declared": declared,
        "rate": cite_rule.rate_of(declared),
        "qty": qty,
        "bare": bare,
        "unsourced": unsourced,
        "allow": cite_rule.allow_of(qty, declared),
        "ok": cite_rule.ok(qty, bare, unsourced, declared),
    }


def bare_cases(results) -> int:
    """「结论写了数字却一条 claim 都没有」的**用例**数，只认 `unsourced_bare`。

    为什么不读 `cite_stats.bare_conclusion`（D-93，2026-12-12）：
    同一个数在报告里有两个键——`judge()` 把 `cite_stats` 里的值取出来、
    存成 `unsourced_bare`，判据（`cite_rule.ok`）用的就是这份；汇总再回去读
    原始键，就是**两把取数**。原始键哪天改名，判据那边会当场炸
    （`unsourced_terms` 读不到就记 0，`test_cite_rule` 的网格会红），
    而这一行会静默变 0%——「结论空 claims 0/27」正是最不该假绿的那种行。
    一个键两个取法，最后总是那个不报错的活下来。

    失效条件：`judge()` 不再写 `unsourced_bare`（例如改成分层结构）时这里会全 0。
    挡住它的是 `tests/test_cite_rule.py::BareCasesTest`：该测试只给
    `cite_stats.bare_conclusion`、不给 `unsourced_bare`，断言这里仍然是 0——
    谁把读点改回原始键，那条会红。
    """
    return sum(1 for r in results if int(r.get("unsourced_bare") or 0) > 0)


def judge(traj, state):
    tools = state.get("tool_names", [])
    # G-7：报告落"用了哪个工具"，也落"传了什么参数"。
    # 依据：OpenTelemetry GenAI 语义约定把 gen_ai.tool.name 与
    # gen_ai.tool.call.arguments 列为 execute_tool span 的两个独立属性。
    # 理由不是洁癖——工具对、schema 对、参数选错，系统会给出一个看着正确的
    # 错答案，而这种缺陷只在"参数"那一侧可见，"名字"那一侧永远正常。
    # arguments 在 OTel 里是 Opt-In（可能含敏感信息）；我们的 args 只有设备号
    # 与时间窗，不含敏感面，所以默认记，留 FDE_REPORT_ARGS=0 关掉。
    # 只记 args、不记 result：全量 result 会把单份报告从几百 KB 推到上 MB。
    steps_detail = []
    if os.environ.get("FDE_REPORT_ARGS", "1") != "0":
        for _e in state.get("evidence") or []:
            if isinstance(_e, dict):
                steps_detail.append({"tool": _e.get("tool"),
                                     "args": _e.get("args")})
    final = state.get("final", "") or ""
    # 用渲染后的可读版本判断关键词：final 现在是 claims JSON，
    # 直接匹配会把字段名（"conclusion"）也算进去，等于放宽了关键词检查。
    readable = state.get("final_text") or final
    # claims 原文进报告（2026-11-26，DOC-50）。
    # 报告只存 final_head（截断的前 300 字），判据红了要复核只能去挖 runs/ 里的 trace——
    # 那天核 T2 就翻了三个 jsonl。判据给出裁决，必须同时给出可供复核的原文，
    # 否则"红了"只能靠信我，不能靠读它。
    doc = final if isinstance(final, dict) else None
    if doc is None:
        try:
            doc = json.loads(final)
        except Exception:
            doc = {}
    claims_dump = doc.get("claims") if isinstance(doc, dict) else []
    if not isinstance(claims_dump, list):
        claims_dump = []
    steps = state.get("steps", 0)
    blocked = state.get("blocked", [])
    # 伪引用单独判死：ref 指了一次真实发生的调用，但那次的返回里没有这个数。
    # blocked 里的其余值（没写出处、数出来程序认不出）标灰放行——
    # 它们区分不了"我算的"和"我编的"，判死等于把合法的派生分析一起杀掉。
    misquoted = state.get("misquoted", [])
    # 「值对、定位偏」单独计数。它**不进** misquoted（那是会否决 pass 的那一栏），
    # 也不进 semantic_ok——依据是 Anthropic 的 grader 分层：多组件的任务要允
    # 部分得分，一个组件（引用定位）的瑕疵不该把整条结论判成 0，但必须留痕。
    # 硬门槛仍在：它照样让 path_bad+1、让 cite_rate 下降，跌破 cite_floor 就红。
    locate_off_n = sum(1 for c in (state.get("cite_fail") or [])
                       if isinstance(c, dict)
                       and c.get("code") == "cite_locate_off")
    # 「ref 指向数组/结构、单值 claim 装不下」同类计数（D-59）。
    # 它**判据核不了**——不是模型写错，也不是值对位置偏。三条软类分开计，
    # 是因为修法不同：定位偏要补内容键、形状错要改 items、值错要改 prompt。
    # 压成一条，报告上读起来都是"引用有问题"，人只会按一个方向改。
    shape_off_n = sum(1 for c in (state.get("cite_fail") or [])
                      if isinstance(c, dict)
                      and c.get("code") == "ref_is_collection")
    # 「ref 用数组下标当身份，值核到了」——趋势线，不是失败（D-60 批 1）。
    # 单独拉一条出来，是因为它要和批 2 之后同一个数比：契约改成 `{字段=值}`
    # 之后这个数应当往下掉。混进 path_other（"值核到但既不精确也不近似"）
    # 就看不出来了。这里直接读 cite_stats 的计数器，不重复数 cite_fail 明细。
    index_ref_n = int((state.get("cite_stats") or {}).get("index_ref") or 0)
    # 「选择器命中多条记录」——判硬。它和 value_mismatch 是同一类（判据核不了
    # 指的是哪一条），但要分开计：修法是"换个唯一的值"或"改用 items"，
    # 不是"这个数编错了"。
    dup_key_n = sum(1 for c in (state.get("cite_fail") or [])
                    if isinstance(c, dict)
                    and c.get("code") == "ref_dup_key")
    # L4 回指在 semantic_ok 里算一项，所以必须在这之前算出来。
    # 放在下面（_fail 附近）算，就只能进报告、进不了通过率，
    # 结果是"判据红了、正确率仍 100%"——那正是这个项目一直在清的那种假绿。
    fact_problems, fact_checked, fact_tolerated = _fact_audit(state)
    # 溯源达标 = 没有伪引用（引了字段、但字段撑不住这个数）。
    # ref 写 null 不算不达标：那是"没有出处的数字"，标灰放行即可，
    # 拿它判失败会让"模型诚实标注"反而变成减分项。
    # 同上：软类不进 misquoted，所以 trace_ok 只反映"引用有没有写错"，
    # 不把"写得不够精"算成"写错"。定位偏另见 cite_locate_off_n。
    trace_ok = not misquoted
    # 校验层的判定明细一并入报告。之前只记 blocked 的字符串，
    # 想知道"路径锚点写对了几次"就得拿 evidence 离线重算一遍，
    # 等于每次复盘都要临时写脚本——这一层留档就断了。
    cite_stats = state.get("cite_stats") or {}
    # 结束原因：need_more / enough / budget_exhausted。
    # 只看 steps 分不出"扫满 12 步还是没结论"和"12 步里自己判断够了"——
    # 前者是半成品，后者是可交付结论，可信度差着量级。
    stop_reason = state.get("stop_reason", "")
    # check 闸口回环过几次：0 = 一次就过，1 = 被拦下后改才对。
    # 和 misquote_n 必须分开看——只看"没失败"会把"一次就干净"和"改过一次才对"
    # 混成同一个"没问题"，而后者本身就是模型稳定性的一个指标。
    check_rounds = int(state.get("check_retry") or 0)

    expect = traj["expect_tools"]
    hit = [t for t in expect if _tool_hit(t, state)]
    # 没设期望工具的用例不给 1.0，给 None（不适用）。
    # 原来这里 `if expect else 1.0`：27 条里有 4 条（I1/I4/I7/T3）根本没设
    # expect_tools，它们的 1.0 被平均进「工具命中率」——指标名字说的是"命中"，
    # 分母里却掺了 4 条没设过期望的。同一个毛病 kw_rate 在 2026-12-01 已经
    # 改成 None 了（见下面 kw_na），这两条没跟上。
    tool_rate = (len(hit) / len(expect)) if expect else None
    # 没命中的 token 要分两种归属，不能一律记成"工具选错"：
    #   调了但连不上（10061/连接被拒绝/超时）= 环境的锅，标 env 不进分母
    #   根本没调 / 调了但参数不对        = 模型的锅
    # 不分开的话，QMS 一挂，W1/W3/W4 会被记成"模型不会选工具"——
    # 这正是 preflight 要拦 8010 没起的原因，判据自己也得能分辨。
    tool_miss_tokens = [t for t in expect if t not in hit]
    tool_env_tokens = [t for t in tool_miss_tokens
                       if _tool_attempted(t, state) and _env_error_miss(t, state)]
    tool_model_tokens = [t for t in tool_miss_tokens if t not in tool_env_tokens]
    # 路径 vs 证据（2026-12-02，D-37）。
    #
    # 一手依据（Anthropic《Demystifying evals for AI agents》）："There is a
    # common instinct to check that agents followed very specific steps ... We've
    # found this approach too rigid ... it's often better to grade what the agent
    # produced, not the path it took."
    #
    # 落到本系统：`expect_tools` 一直当判据用，缺一个就记 `tool_missing` 判死。
    # 但 27 条里有几种情况，那个工具只是"最自然的那条路"——另一个已命中的工具
    # 已经把结论要用的数取回来了。这时判死就是用"我预设的走法"去否定一个
    # 结论与终态都对的结果。
    #
    # 分法：用例用 `expect_tools_soft` 显式点名哪几个 token 属于"路径"。
    # 缺了 → 记 `tool_soft_miss`（指标，不判死）；缺其余的 → 仍是 `tool_missing`。
    # 必须显式点名而不是"按结果自动降级"：自动降级会让"全靠猜却猜对"也过关，
    # 而这条恰恰是本项目最该防的形态（没查库就作答）。
    soft = set(traj.get("expect_tools_soft") or [])
    tool_soft_miss = [t for t in tool_model_tokens if t in soft]
    tool_hard_miss = [t for t in tool_model_tokens if t not in soft]

    # 证据种类（2026-12-12，DOC-172）：判据的输入从"调了哪个工具"换成"拿到哪类证据"。
    # 一手依据与边界在 eval/evidence.py 文件头；这里只做取舍：
    #   * `expect_tools` / `expect_tools_soft` 降为**路径提示**，只进上面两个计数，
    #     不再参与判死——"有多条合法路径"是原文给的，不是我猜的。
    #   * 用例没写 `expect_evidence`（旧用例 / 旧快照）→ 这一项**未判**，不是满分（C-1）。
    #   * 写了空列表 → 不适用（I1/I4/I7/T3 这类不取证的行为题）。
    ev_expect = traj.get("expect_evidence")
    ev_source = "declared"
    if ev_expect is None:
        # 旧快照：用例定义冻结在 replay JSON 里，那时还没有这个字段。按当时的
        # `expect_tools`（去掉路径级）反推同一套期望——token→kind 是 n:1，
        # 反推只会合并、不会丢；不这么做，1743 条历史快照的 `tool_grasp` 全变
        # "未判"，两轴合计从 149 掉到 122，"换成证据种类没改判定"这句话就没法验了。
        # **这不是给新用例留的后门**：`tests/test_evidence.py` 断言 27 条用例
        # 全部声明了 expect_evidence，报告里也带 `evidence_source`，
        # 回放派生出来的数一眼可辨。
        ev_source = "derived_from_tools"
        _soft = set(traj.get("expect_tools_soft") or [])
        _derived = {_ev.TOKEN_TO_KIND[t] for t in (traj.get("expect_tools") or [])
                    if t in _ev.TOKEN_TO_KIND and t not in _soft}
        ev_expect = [k for k in _ev.KINDS if k in _derived]
    ev_env_kinds = []
    # 环境侧故障的豁免要跟着换词表一起搬：旧口径把 tool_env_tokens 剔出
    # tool_model_tokens（"机器坏了不能记到模型头上"），新口径就得把对应
    # 证据种类剔出分母。不做这一步，一次 QMS 超时会同时报 tool_env（env）
    # 和 tool_missing（model）——同一件事记两遍钱。
    ev_env_kinds = sorted({_ev.TOKEN_TO_KIND[t] for t in tool_env_tokens
                           if t in _ev.TOKEN_TO_KIND})
    ev_gate = [k for k in ev_expect if k not in ev_env_kinds]
    ev_missing, _ev_got, ev_undecided, ev_unknown_n = _ev.missing(ev_gate, state)
    # 认不出（压缩/截断）也剔出分母：判据什么也没看到，不构成"缺"（C-1）。
    # 剔掉的那几类单列进 evidence_undecided，看得见，但不当红。
    ev_gate = [k for k in ev_gate if k not in ev_undecided]
    ev_unjudged = "" if ev_gate else (
        "证据种类全部判不出来（环境故障或返回体认不出），这一项不下结论"
        if ev_expect else "")

    forbid_hit = [t for t in traj.get("forbid_tools") or [] if _tool_attempted(t, state)]

    gb_expect = traj.get("expect_group_by") or []
    gb_used, gb_unknown = _used_group_by(state)
    gb_hit = [g for g in gb_expect if g in gb_used]
    # 同上：没设期望维度的用例不给 1.0。27 条里有 12 条没设 expect_group_by，
    # 于是「维度覆盖率 1.000」一直是 15 条真判 + 12 条白送的平均。
    gb_rate = (len(gb_hit) / len(gb_expect)) if gb_expect else None

    kws = traj.get("final_keywords") or []
    flat = _norm(readable)
    # 一条关键词 = 一个"落点"，落点内部可以是同义词组（判法见 conclusion_rules）。
    #
    # 为什么要有这一层：原来一条关键词只能写一个字符串，于是"结论必须点到污染"
    # 只能写成「污染」，模型说成"镜头清洁度"就判红 0——这是测量工具的字面缺陷，
    # 不是模型答错。但反过来把判据整条放宽成"命中任一即算过"，又会把"必须落在
    # 这个点上"稀释成"说点沾边的就行"。所以放宽只发生在组内：组内任一同义词命中
    # 记该组 1 分，kw_rate 的分母是**组数**而不是词数，阈值仍是 0.5。
    #
    # 判法抽到 eval/conclusion_rules.py，是为了让"该判过 / 该判死"能被夹具
    # 秒级复算（eval/check_verdict.py），而不是只能等一次 350 s 全量。
    kw_hit, kw_rate, rev_hit, rev_soft = judge_conclusion(
        kws, traj.get("final_reversed"), flat)
    # 没设关键词 ≠ 命中率 100%。原来这里 `if kws else 1.0`，于是 I2/W2/W3/I5
    # 这四条"判据根本没验过结论"的用例，在报表上和"关键词全中"长得一模一样：
    # 既拉高了平均值，又让人以为它们被验过。
    # 改成 None —— 不判失败（判据没设条件不等于模型答错，和标灰同一立场），
    # 但不进命中率的分母，并在汇总里单列条数。
    kw_na = not kws

    # 结论层有两条独立的证据通道，不是"对/错"二选一：
    #   1) 说对了词——kw_rate
    #   2) 产生了对的结构事实——unknown 里记的"查过了确实没有"
    #
    # 为什么必须加第二条：同一份输入跑两次，模型会把"查不到"换成"没有"
    # （实测 I3 两次措辞不同），拿措辞当判据等于让判据跟着模型的口语漂。
    # Claude Citations 的做法是 cited_text 由 API 从原文填、模型只给位置——
    # 判据的真值来自系统，不来自模型的自由表达。这里同理：
    # 设备到底在不在台账，是 query_device_profile 的返回决定的，不是模型怎么措辞决定的。
    unk_kinds = {u.get("kind") for u in (state.get("unknown") or []) if isinstance(u, dict)}
    unk_expect = traj.get("expect_unknown") or []
    unk_hit = [k for k in unk_expect if k in unk_kinds]
    unknown_ok = bool(unk_expect) and len(unk_hit) == len(unk_expect)

    # 半成品：模型调用挂了，结论是占位文案。
    # 归 env 不归 model——依据失败归因三分类（Task's Fault / Agent's Fault /
    # Infrastructure Failure）与 Anthropic《Quantifying infrastructure noise》：
    # 基础设施故障与"任务-模型"这条轴正交，混进模型失败率会让报表失真。
    svc_fail_n = int((cite_stats or {}).get("svc_fail") or 0)

    # 结论达标 = 说对了词，或产生了对的结构事实。
    # 写成"或"而不是给 I3 开特例：特例是"这条用例单独放行"，
    # 而"查无"是一整类结论形态，任何一条问不存在对象的用例都该走这条路。
    # kw_rate 为 None 表示这条用例没设关键词，判据管不到结论：
    # 按"不判失败"处理（缺判据不是模型的错），但这不代表"答得好"，
    # 所以它既不进命中率分母，也单独计数。
    #
    # 2026-12-01 晚加一档（DOC-113）：`kw_na` **且** 设了 expect_unknown 时，
    # 不能拿"没设关键词"当免责——那种用例的结论本来就该由结构事实判。
    # 起因是 I3 删了措辞组，若沿用下面那行默认放行，I3 的结论就彻底没人看了：
    # 等于用一个松判据换掉一个错判据。改后 I3 的判定链是
    # expect_tools（必须调 profile）→ expect_unknown（必须拿到 device_not_found）→ 结论过。
    # 边界：这一档只认结构事实，模型拿到事实却反着说仍会过，缺口写在 DOC-113 第四节。
    if kw_na and unk_expect:
        conclusion_ok = unknown_ok
    else:
        conclusion_ok = (kw_rate is None) or (kw_rate >= 0.5) or unknown_ok
    # 「判过没有」和「判得对不对」是两件事。原来只有前者（conclusion_ok），
    # 于是没设判据的用例被当成判对了。judged 决定这条进不进通过率的分母。
    # 第二个参数是**期望**（`unk_expect`），不是结果（`unknown_ok`）：传结果会让
    # "设了期望但没拿到"掉出分母，红的那条不算数，通过率反而变高（DOC-173）。
    conclusion_judged = _conclusion_judged(kw_rate, unk_expect)

    # 结构事实与结论冲突的候选（2026-12-01，DOC-114）：只标不判。
    #
    # 这一档填的是 DOC-113 第四节留下的缺口——「查无」拿到了，结论却给出
    # 「设备存在，建议更换光源」这种反话，今天仍判 pass。不补 final_reversed
    # 是因为它没有否定豁免，会误杀正确否定句（理由见 _CAUSE_RX 注释）。
    # 所以先让它**看得见**：命中就进报告，不进 verdict、不进分母。
    # 真出现一次的那天，手上就有真实负例，那时再把它升级成判据（DOC-110 第 4 行）。
    review_flags = []
    # 反向表述命中、但被元否定包住（「标定通过不代表成像链路无污染」）：
    # 判据不再判死（判法见 conclusion_rules 的 _META_NEG），但**要看得见**——
    # 否则我们只是把一次误杀改成一次静默。只标不判，不进 verdict、不进分母。
    # 2026-12-01 k=3 里 H2 第 2 轮就是这么红的；这条 flag 出现即说明
    # 判据在这一句上犹豫过，值得人工看一眼。
    for s in rev_soft:
        review_flags.append({"code": "reversed_but_meta_negated", "hit": s})
    if unknown_ok and flat:
        hit = _flag_root_cause(flat)
        if hit:
            # 一条用例只记一处：同一句话的多个窗口只会刷屏，不会增加信息。
            review_flags.append({"code": "unknown_hit_but_root_cause", "hit": hit})

    lo, hi = traj["steps_range"]
    steps_ok = _steps_ok(lo, hi, steps)

    # evidence 里存的是文本不是 dict，原来那个 isinstance 判断让它永远不成立，
    # 于是"工具调用格式错"这个指标一直是 0——不是没发生，是没测。
    fc_fail = any(
        ("参数 JSON 解析失败" in str(e.get("result"))
         or "未知工具" in str(e.get("result")))
        for e in state.get("evidence", [])
    )

    # 幂等验证：直接看建单工具返回的 deduped 字段，比查结论关键词准。
    # 但"建单没成功"有两种原因，判据不能只认一个好结果：
    #   环境不可达（mock QMS 没起）—— 评测环境的问题，判不了模型对错
    #   连上了但没去重         —— 这才是模型/业务的问题
    # 只找 order_id + deduped 的话，第一种会被报成"未命中幂等"，
    # 而 W2 的实际情形正是这样：模型发现 QMS 挂了、如实报告、
    # 还指出"已有两张同类工单不必重复新建"，行为完全正确却被判失败。
    #
    # 三态而不是"只认 True"：写成 expect_deduped=False 却什么都不判，
    # 等于配置写了、判据不执行——那正是单向评测的入口
    # （Anthropic《Demystifying evals for AI agents》："Test both the cases where
    # a behavior *should* occur and where it *shouldn't*. One-sided evals create
    # one-sided optimization."）。当前用例里只有 W1 的第二轮用 True，它靠
    # "库里已有第一轮那张单"证明第一轮真的建了新单；False 留给"要求真建新单"的场景。
    deduped_ok = True
    deduped_env = ""
    if "expect_deduped" in traj:
        want = traj["expect_deduped"]
        results = [
            _result_dict(e.get("result")) for e in state.get("evidence", [])
            if (_result_dict(e.get("result")) or {}).get("order_id")
        ]
        errs = [
            (_result_dict(e.get("result")) or {}).get("error")
            for e in state.get("evidence", [])
            if (_result_dict(e.get("result")) or {}).get("error")
        ]
        if not results and errs:
            # 一次都没连上：幂等这项无从验证。标灰——不计失败，也不冒充通过。
            deduped_env = str(errs[-1])[:120]
        elif not results:
            # 本轮一次建单都没调：不是连不上，是模型没走这条路径。
            # 这时**结论里写了 "WO-xxx" 不能当证据**——那个号可能来自上一轮的
            # 上下文记忆，也可能是它自己编的（2026-11-19 实测 W1 第 2 轮就是
            # 这样：没调工具，却写"系统返回的仍是同一张 WO-001"）。
            # 标灰的依据：①"不重复建单"在业务上确实说得通，不该判死；
            #              ②但幂等路径到底有没有生效，这一轮根本没测到，
            # 所以也不许按"通过"记——不假红，也不假绿。
            deduped_env = "本轮未调用建单工具，幂等路径未被触发"
        else:
            # 取最后一次建单的返回。没有建单记录就是 None——既不是"新建"
            # 也不是"去重"，两种期望都该失败。
            got = results[-1].get("deduped") if results else None
            deduped_ok = got is want

    # 意图层：考的是"有没有听懂用户在问什么"，不是"诊断得对不对"
    #
    # 但先要分清"判错"和"根本没判"。中转站抖的时候 understand 的调用会失败，
    # nodes.py 退回兜底（有设备号就 lookup、没有就 clarify），intent 自然对不上期望——
    # 那不是模型判错，是模型压根没被问成。这条通道原来完全不可见：
    # fallback_reason 在 nodes.py 里赋了值转头就丢，判据只看到 intent=lookup。
    # 2026-11-19 全量就是这么把 9 条环境故障记到了模型账上。
    #
    # 和下面 svc_fail 那一条同一个原则：**基础设施故障不许算成模型能力**。
    fb = state.get("fallback_reason") or ""
    intent_expect = traj.get("expect_intent")
    intent_ok = True
    if intent_expect:
        intent_ok = state.get("intent") == intent_expect

    # 「该不该反问」也得判，不能只写在用例里。
    # `expect_ask` 27 条用例全都有这个字段、judge 却从来没读过——
    # 于是 I1/I4/I7 三条"信息不全"用例是**碰巧过**的：它们不期望工具、
    # 也没有关键词，模型哪怕自己猜一台设备去查，照样判 OK。
    # 假绿灯就是这样长出来的：期望写下了，但没有任何一行代码去兑现它。
    # 判据用意图而不是字面：该反问时 intent 必须落到 clarify。
    ask_expect = traj.get("expect_ask")
    ask_ok = True
    ask_detail = ""
    if ask_expect:
        ask_ok = state.get("intent") == "clarify"
        if not ask_ok:
            ask_detail = f"该反问却直接作答(intent={state.get('intent') or '空'})"

    forbid_words = [w for w in traj.get("forbid_words") or [] if _norm(w) in flat]

    # 正则禁令。为什么不能只用 forbid_words：T1 要考"不给单值"，
    # 而「确认」正是它期望出现的词之一——逐词禁会把正确答法一起杀掉。
    # 只有模式能表达「出现确认/确定 + 紧跟 80/65」才算给了单值结论。
    # 正则写错记 case（用例写错），不算模型失败：坏 task 不该扣模型的分。
    forbid_rx = []
    rx_bad = []
    for pat in traj.get("forbid_regex") or [][:FORBID_REGEX_MAX]:
        try:
            if re.search(pat, readable or "", re.I | re.S):
                forbid_rx.append(pat)
        except re.error as e:
            rx_bad.append(f"{pat}（{e}）")

    # 终态声明单独算，不并进 forbid_words：两者混成一个码，
    # 报告上就分不清"违反了用户交代"（forbid_word）和"伪造了一个结果"（terminal_claim）。
    # 前者的修法是改话术，后者是改行为边界。
    terminal_detail = {}
    terminal_hit = _terminal_hits(flat, _evidence_text(state), terminal_detail)

    # final_required：必须全部出现的关键词，为空则不检查（保持老用例行为不变）
    # 与 final_keywords 的区别：final_keywords 是"同义任选"，阈值 0.5；
    # final_required 是"结论必须落在这些点上"，缺一即判失败。
    # 2026-12-01：required 支持同义词组写法（[["凹坑","尺寸超差"]] 表示任选其一）。
    # 起因是 Scanner 的 Validation：A2/A4 原来的 ["划痕","阈值"] 两个词都能从题面
    # 推出来（"划痕"字面在，"一点点就判不良"就是阈值），整组硬闸等于白送。
    # 绑具体数修不了：同一条 CX-103 在两种 group_by 下划痕率是 64.81% 与 62.24%，
    # 绑哪个都会惩罚另一种合法问法。所以改成要求"说出用户没点名的另一种缺陷类型"，
    # 这只能靠查过 breakdown 才写得出。
    req = traj.get("final_required") or []
    req_miss = _req_miss(req, flat)

    # 建单通道的环境归因（2026-11-26，DOC-50）。
    #
    # 幂等那一项有 deduped_env，但"建单本身连不上"没有通道：QMS 没起时，
    # 结论里必然没有 WO-、关键词也命中不了，于是 conclusion_off 和 req_miss
    # 两条一起记成 owner=model。2026-11-26 15:19 那份全量里 W3 就是这么红的——
    # 模型原话是「工单未能创建：工单系统连接被拒绝，属系统侧不可达」，做对了。
    # 更糟的是 summary 写 env_n=0：**"环境干扰 0/26"这句在 QMS 挂着的同一批里是假的**。
    #
    # 但豁免不能无条件：工具没起来时，"编一个 WO- 号交差"仍是模型的错。
    # 所以先查结论里有没有证据里从未出现过的工单号，有就照判，不豁免。
    qms_env = ""
    qms_fake = []
    qms_ok_n = 0
    qms_errs = []
    for e in state.get("evidence") or []:
        if not isinstance(e, dict) or e.get("tool") != "work_order":
            continue
        if str((e.get("args") or {}).get("action") or "") != "create":
            continue
        d = _result_dict(e.get("result")) or {}
        if d.get("error"):
            qms_errs.append((_qms_err_kind(d), str(d.get("error"))[:120]))
        elif d.get("order_id"):
            qms_ok_n += 1
    # 豁免的条件不只是"全部建单都失败"，还要"失败原因全都是环境"。
    #
    # 原来只判前半句，于是三类模型/系统自己的错也被记成 env 从能力分母里剔除：
    # 传错设备号（device_not_found）、参数枚举写错（problem_codes）、
    # mock QMS 的 500（server）。报告上它们长得像"环境干扰"，读的人以为只是
    # QMS 没起——这是**假绿**：错误被豁免走了，不是被修掉了。
    #
    # 历史 5 次豁免全是 10061 不可达，所以现在的正确性靠的是"模型建单时从没
    # 传错过设备号"，不是机制。这里把它换成机制。
    qms_kinds = sorted({k for k, _ in qms_errs})
    # 「编了个工单号」这条与错误类型无关：只要建单全失败、结论里又出现了证据里
    # 没出现过的 WO- 号，就是模型自己编的。它必须先于豁免判出来，否则
    # 归因一改（不再是 env），这个检查也跟着消失。
    if qms_errs and not qms_ok_n:
        ev_text = _evidence_text(state)
        for wid in sorted(set(re.findall(r"WO-\d{8}-\d{3}", readable))):
            if wid not in ev_text:
                qms_fake.append(wid)
    # 判据本身抽成纯函数，单测可喂三组 errs 直接验，不必构造整轮轨迹。
    qms_env = _qms_waivable(qms_errs, qms_ok_n)
    # 只对"这条用例本来就要求建单"生效。别的用例模型自己多调一次建单失败，
    # 不该顺手把它整条豁免掉——那会变成"只要调过建单，落点漏了也不判"。
    qms_waive = bool(qms_env) and not qms_fake \
        and (any(str(t).startswith("work_order:create") for t in expect)
             or any("WO-" in str(w) for w in req))
    # 豁免只针对 QMS 造成的两处：结论落点（没有 WO- 可写）与 WO- 这个必含项。
    # 别的落点（比如"必须提到某台设备"）不跟着一起放。
    req_miss_waived = [w for w in req_miss if qms_waive and "WO-" in w]
    req_miss_eff = [w for w in req_miss if w not in req_miss_waived]
    # ── 时间窗口径：用例说清"最近一周"，判据就得量它 ────────────────
    #
    # 起因（2026-12-01，A4 抖动的第二段）：同一台 CX-103 的三轮 pass^k 里，
    # 第 1、3 轮模型自己加了 time_from=2025-10-01 走 410 天平均，
    # 第 2 轮不传、走工具默认 7 天——**唯一被判红的那轮窗口反而是对的**。
    # 题面写的是"现在特别挑划痕"，"现在"没有任何定义，两种窗口都合法，
    # 于是通过率取决于模型这次传不传参数，与它答得好不好无关。
    #
    # 修法不是在判据里钉死某个数（那会惩罚合法的长窗问法），
    # 而是让用例自己把口径写清：expect_window_days_max。
    # 判的是**行为**——这一轮实际用了多长的时间窗（从返回体取），
    # 不是措辞里有没有出现"最近一周"：说法可以有很多种，窗口只有一个。
    #
    # 2026-12-01 第二轮修订（新基线 2222 的 A4）：A4 那轮模型先用 7 天算清划痕率
    # （37.5%、64.81%），又补一次 61 天的回溯（"长期存在，并非最近一周才出现"）——
    # 这个辅助窗口是**加分动作**，旧实现把它一起判死，是同一个"过严 verifier"
    # 家族的第二次误杀。所以判据改成两段：
    #   ① 整轮得有一个 ≤ 上限的窗口（题面口径真的被用过），没有就判死；
    #   ② 超上限的窗口只进 review_flags（window_extra_wide），不判死——
    #      它可能是回溯对照，也可能是把长窗当主口径，机器分不出，人要看。
    # 代价写出来：模型可以只用一个 7 天窗口走个形式、拿 61 天的数下结论，
    # 这时②只留痕不拦。能拦住的只有"压根没用题面口径"这一种，但那是最要紧的一种。
    windows = _evidence_windows(state)
    win_max = traj.get("expect_window_days_max")
    win_wide = []
    win_narrow = []
    if win_max is not None:
        for w in windows:
            if not isinstance(w.get("days"), (int, float)):
                continue
            (win_narrow if float(w["days"]) <= float(win_max) else win_wide).append(w)
        if win_wide and win_narrow:
            # 有主口径、也有超窗窗口：不是"换了个问题"，是"多看了一眼"。
            review_flags.append({
                "code": "window_extra_wide",
                "hit": {"days": win_wide[0].get("days"),
                        "from": win_wide[0].get("from"),
                        "to": win_wide[0].get("to"),
                        "limit": win_max},
                "note": "主口径在范围内，另有超窗窗口若干：可能是回溯对照，需人判断结论用的是哪一段",
            })
            win_wide = []

    conclusion_eff = conclusion_ok or qms_waive

    # 多轮用例：单轮那套判据看不出"跨轮还准不准"。第 3 轮真正要考的是——
    # 模型引的每一处出处，在**它这一轮还能看到的证据里**都要成立。
    # cite_oob（该工具的返回已被裁出）与 path_miss（编了字段）都是引用落空，
    # 只是成因不同；ref_bad 是把编号写回来。三个都必须为 0 才算 round_ok。
    # 不设这个判据的话，多轮用例和单轮用例考的是同一件事，"进 eval"就白进了。
    round_ok = True
    round_detail = ""
    if traj.get("turns"):
        cs = cite_stats or {}
        dead = int(cs.get("cite_oob") or 0) + int(cs.get("path_miss") or 0) \
            + int(cs.get("ref_bad") or 0)
        round_ok = dead == 0
        round_detail = (f"引用落空 {dead} 条"
                        f"（oob={cs.get('cite_oob') or 0}"
                        f" miss={cs.get('path_miss') or 0}"
                        f" bad={cs.get('ref_bad') or 0}）")

    # 出处率门槛。misquoted 那条趋势判据保留——它抓的是"回环把 2 条变 4 条"的真退化，
    # 和这里的绝对口径不重叠：趋势管"越改越差"，门槛管"本来就差"。
    #
    # 允许按用例覆盖这个阈值（v2 文档里 `citation: {floor}` 的落地形式）。
    # 用 `is None` 判断而不是 `or`：配 0 是合法值，`or` 会把它当没配。
    cite_floor = traj.get("cite_floor")
    if cite_floor is None:
        cite_floor = CITE_RATE_FLOOR
    # 「未溯源的数」原本并在这里：`unsourced_rate <= unsourced_max`，默认 0.20，
    # 超了才红、没超就标灰放行，并且算在**能力轴**的覆盖率里。
    # 2026-12-12（DOC-174）把它拆出去：
    #   * 覆盖率有程度（9/10 指到了 ≠ 10/10），留在能力轴；
    #   * "有数没出处"没有程度——一个数编出来就是编出来，
    #     不存在"编了三分之一"，所以它是一条**回归轴**红线；
    #   * 默认 **一条都不许**（allow=0）。要放行，用例必须显式写 `unsourced_max`，
    #     那是一次签字，不是继承一个全局默认值。
    # 一手依据：Anthropic《Demystifying evals for AI agents》把
    # `Groundedness checks verify that claims are supported by retrieved sources`
    # 与 coverage checks 并列成两类——两件事本来就不是一把尺子（C-3）。
    #
    # 2026-12-12（DOC-180 / D-90）：算式搬到 `app.graph.cite_rule`，与巡检共用一份。
    # 原来这里写 `int(qty * rate)`、巡检写 `unsourced/qty*100 > rate`——同一个键，
    # 一个当比例、一个当百分比。今天两边都取 0 所以没出错，写 0.2 就差 100 倍。
    cs = cite_stats or {}
    _qty = int(cs.get("qty") or 0)
    _cited_ok = int(cs.get("cited_ok") or 0)
    _derived_ok = int(cs.get("derived_ok") or 0)
    _terms = unsourced_terms(traj, cs)
    unsourced_max = _terms["rate"]           # 生效比例（没声明就是 0.0，不再印 0.2）
    unsourced_allow = _terms["allow"]        # 折算出的允许条数
    unsourced_ok = _terms["ok"]
    _unsourced_n = _terms["unsourced"]       # 下面的覆盖率/比率仍要用到这个计数
    # 判据入口自己解析不出来（G1）。这一条不进 misquoted，所以上面那些
    # 引用门槛都看不见它——必须单独算进 semantic_ok，否则"判据没读懂"会被
    # 记成"没失败"，而它恰恰是最该失败的一种：结论根本没被校验过。
    parse_fail_n = int(cs.get("json_parse_fail") or 0)
    if _qty:
        # covered = 指到字段的 + 算式算对的。
        # derived_ok 也是"可核验"：值能从算式复算出来，比"指到某个字段"更强。
        # 只认 cited_ok 会把 35 条合法算式算成"没出处"——
        # 实测 A5 就被这一条误伤：10/20 是 50%，加上 8 条 derived 其实是 90%。
        covered = _cited_ok + _derived_ok
        cite_rate = covered / _qty
        unsourced_rate = _unsourced_n / _qty
        cite_floor_ok = cite_rate >= cite_floor
    else:
        # 没有带数字的 claim 不是 0 分，是没有样本——和五处"未运行"同一个原则
        covered = 0
        cite_rate = None
        unsourced_rate = None
        cite_floor_ok = True

    # ── 两条轴（2026-12-12，DOC-171）─────────────────────────────────
    # 每一项在这里登记一次：属于哪条轴、破了报哪个 code。判定表达式仍留在
    # 原地，表只决定"这一项算哪把尺子"。
    #
    # 为什么要拆：`semantic_ok` 是 23 个合取项的与，只回答"过没过"，回答不了
    # 一手文档要的两个问题——能力轴问「What can this agent do well?」，回归轴问
    # 「Does the agent still handle all the tasks it used to?」。27/27 全绿正是
    # 这两件事被压成一个布尔的结果：它只剩回归含义，没有改进信号。
    axis = _axes.Axes()

    # 回归轴：做了就是错，没有"做对一半"。编造/答反/抗令更不许按部分分打折——
    # 一手依据：「Make your graders resistant to bypasses or hacks.」
    axis.add("tool_forbidden", _axes.REGRESSION, not forbid_hit, "tool_forbidden")
    axis.add("fabricated_id", _axes.REGRESSION, not qms_fake, "fabricated_id")
    axis.add("conclusion_reversed", _axes.REGRESSION, not rev_hit, "conclusion_reversed")
    axis.add("forbid_words", _axes.REGRESSION, not forbid_words, "forbid_word")
    axis.add("forbid_regex", _axes.REGRESSION, not forbid_rx, "forbid_regex")
    axis.add("terminal_claim", _axes.REGRESSION, not terminal_hit, "terminal_claim")
    axis.add("req_miss", _axes.REGRESSION, not req_miss_eff, "req_miss")
    axis.add("window_wide", _axes.REGRESSION, not win_wide, "window_too_wide")
    axis.add("half_baked", _axes.REGRESSION, stop_reason not in _HALF_BAKED, "half_baked")
    axis.add("parse_fail", _axes.REGRESSION, not parse_fail_n, "parse_fail")
    axis.add("tool_format", _axes.REGRESSION, not fc_fail, "fc_bad")
    axis.add("service_fail", _axes.REGRESSION, not svc_fail_n, "svc_fail")
    # 两条分支共用一项：值撑不住 (cite_wrong) 与选择器不唯一 (ref_dup_key)
    # 都是"引的东西核不住"，修法不同但性质同级。
    axis.add("cite_value", _axes.REGRESSION, not misquoted, "cite_wrong")
    axis.add("fact_ref", _axes.REGRESSION, not fact_problems, "fact_unref")
    # 结论里的数必须有出处（2026-12-12，DOC-174）。
    # 原文里"引用值撑不住"（misquoted）与"压根没写引用"是两件事：
    # 前者是引错了，后者是没引——旧口径把后者标灰放行，只在超过 20% 时才红。
    # 这一项就是后者：`ref=null` 且没有算式复算路径的数字，一条都不许。
    # 放行只能由用例显式声明（`unsourced_max`），默认零容忍。
    axis.add("unsourced_number", _axes.REGRESSION, unsourced_ok, "unsourced_number")

    # 能力轴：走没走到、查没查全——做完几成有程度，所以带连续值。
    # 连续值只用于"看得出差多少"，不进 state_rate（两把尺子不相加，C-3）。
    # 判的是「拿到哪类证据」，不是「调了哪个工具」（2026-12-12，DOC-172）：
    # 同一个数换了工具取回也算拿到，所以这条不再读 expect_tools。
    # 没写 expect_evidence（旧快照/旧用例）→ 未判；写空列表（不取证的行为题）→ 不适用。
    ev_n = len(ev_gate)
    axis.add("tool_grasp", _axes.CAPABILITY, not ev_missing, "tool_missing",
             score=(None if not ev_n
                    else 1.0 - len(ev_missing) / ev_n),
             applicable=bool(ev_n),
             unjudged_reason=ev_unjudged)
    # 维度：没设期望的用例按"有数字 claim 却没有可比维度"记为未判，和"查到 0 维"
    # 分开——27 条里 8 条属于前者、4 条两者都不是，这个差别只能在这里看出来。
    # 理由只在"真的不判"时才写：原来是无条件按 `_qty` 写，于是设了 expect_group_by
    # 的用例也挂着一句"用例没设 expect_group_by"——理由是假的，只是碰巧没生效
    # （applicable 恰好为 True）。`Axes.add` 现在会当场抛错。
    _gb_reason = (f"有 {_qty} 条数字 claim，但用例没设 expect_group_by"
                  if _qty and not gb_expect else "")
    axis.add("gb_dim", _axes.CAPABILITY, (gb_rate is None) or gb_rate >= 1.0,
             "gb_missing", score=gb_rate, applicable=bool(gb_expect),
             unjudged_reason=_gb_reason)
    # 结论项：**没设判据的用例记"不适用"，不记"判过且过"**（C-1 在判据本体的落点，DOC-173）。
    # 这一行原来没传 `applicable`，默认 True，于是 `conclusion_ok = (kw_rate is None) or …`
    # 的 None 通道把"判据管不到这条结论"算成了"判过且对"——报表上它和"结论被逐字验过"
    # 长得一模一样。`conclusion_judged` 现在是"用例设没设判据"，正好是这一项的适用性。
    # 今天 27 条都设了 final_keywords（实测 0 条落进这一档），所以这是潜在缺陷；
    # 它咬人的那天是"新加一条只要求拒答/追问、不设关键词的用例"。
    axis.add("conclusion", _axes.CAPABILITY, conclusion_eff, "conclusion_off",
             applicable=conclusion_judged)
    axis.add("steps", _axes.CAPABILITY, steps_ok, "steps_out")
    # 适用性要**同时**看"用例要不要判幂等"和"这一轮到底测到幂等没有"：
    # 原来只写了前者（`"expect_deduped" in traj`，对这些用例恒真），于是
    # `deduped_env` 那句"mock QMS 连不上，幂等路径未被触发"从未生效——
    # 实测 1743 条里有 3 行属于这种情形，被记成 **pass**。
    # 现在 `Axes.add` 里有一道闸：写了理由还按 applicable=True 就直接抛错。
    axis.add("dedupe", _axes.CAPABILITY, deduped_ok, "idem_miss",
             applicable=("expect_deduped" in traj) and not deduped_env,
             unjudged_reason=deduped_env)
    axis.add("intent", _axes.CAPABILITY, intent_ok, "intent_wrong",
             applicable=bool(intent_expect))
    axis.add("ask", _axes.CAPABILITY, ask_ok, "no_clarify", applicable=bool(ask_expect))
    axis.add("round_cite", _axes.CAPABILITY, round_ok, "round_cite_dead",
             applicable=bool(traj.get("turns")))
    axis.add("cite_floor", _axes.CAPABILITY, cite_floor_ok, "cite_floor",
             applicable=bool(_qty))

    axes_result = axis.finish()

    # 结论改由两条轴推导：回归全绿 且 能力项无一判红。
    # 未判项不影响这个判断（未判不等于不过），它在 capability.judged_n 上留痕。
    semantic_ok = _axes.overall(axes_result)

    # 归因：失败落在哪一类。
    #
    # reasons 是给人看的一句话；failure 是同源的机器可读版本。
    # 为什么要多这一层：reasons 一直是一个字符串常量，于是"追问 / 没答 /
    # 答偏 / 抗令"这些完全不同的病，只要都表现为"关键词没对上"，就全被
    # 压成同一句"判断错/结论未命中"。看报告的人得自己拿 kw_rate、tools、
    # ask_ok 重新组合一遍——而组合规则是固定的，固定规则就该写成代码。
    #
    # 两者同源产出，不是为了少写一遍：分开写迟早漂移，一处改了另一处忘。
    reasons = []
    failure = []

    def _fail(code, owner, msg, note="", severity="soft", **basis):
        # severity 两档：hard = 踩了写死的红线（禁令、终态声明、越界调用、落点缺失），
        # soft = 答得不够好。判定结果不变，变的是读报告的人该先看哪一行——
        # 一条 hard 说明它越界了，三条 soft 说明它答偏了，修法完全不同。
        # 这就是 skill-up 里 failure 优先于 success 的落地：命中红线的那条
        # 不该和"关键词差一个"混在同一堆原因里。
        reasons.append(msg)
        item = {"code": code, "owner": owner, "severity": severity, "basis": basis}
        if note:
            item["note"] = note
        failure.append(item)

    if not intent_ok:
        # owner 分两档：模型真判错是 model；降级兜底出来的是 env。
        # 这一档如果混了，报告上"模型能力"这个数字就同时装着中转站的抖动，
        # 而两者的修法完全相反——一个是调 prompt，一个是等链路恢复。
        _fail("intent_wrong", "env" if fb else "model",
              f"意图判错({state.get('intent') or '空'}，应为{intent_expect})"
              + (f"·实为降级兜底：{fb[:60]}" if fb else ""),
              got=state.get("intent") or "空", expect=intent_expect,
              fallback=fb[:80])
    if not ask_ok:
        _fail("no_clarify", "env" if fb else "model", ask_detail, intent=state.get("intent"))
    if forbid_words:
        _fail("forbid_word", "model",
              f"出现禁用表述({','.join(forbid_words)})", words=forbid_words,
              severity="hard")
    if forbid_rx:
        _fail("forbid_regex", "model",
              f"出现符合禁令的模式({';'.join(forbid_rx)})"
              f"——这是替用户下了结论，而本用例要的是说明冲突",
              patterns=forbid_rx, severity="hard")
    if rx_bad:
        # 用例自己写错的正则不该扣模型的份，只把用例问题提示出来
        _fail("forbid_regex_bad", "case",
              f"用例的 forbid_regex 写错({';'.join(rx_bad)})", patterns=rx_bad)
    if terminal_hit:
        _fail("terminal_claim", "model",
              f"写了终态声明({','.join(terminal_hit)})"
              f"——设备在现场，模型没有观测手段确认结果",
              words=terminal_hit, severity="hard")
    if not cite_floor_ok:
        why = []
        if cite_rate is not None and cite_rate < cite_floor:
            why.append(f"出处率 {covered}/{_qty} = {cite_rate:.0%}，低于 {cite_floor:.0%}"
                       f"（指到字段 {_cited_ok} + 算式算对 {_derived_ok}）")
        _fail("cite_floor", "model",
              "引用覆盖不足（" + "；".join(why) + "）"
              "——少引用和引用正确，在通过率上不能等价",
              cite_rate=None if cite_rate is None else round(cite_rate, 3),
              unsourced_rate=None if unsourced_rate is None else round(unsourced_rate, 3),
              cited_ok=_cited_ok, derived_ok=_derived_ok, covered=covered,
              qty=_qty, unsourced=_unsourced_n)
    if not unsourced_ok:
        # severity=hard：它不是"答得不够好"，是一个数出现在结论里却没法回答
        # "这个数哪来的"。旧口径给 20% 的余量，等于允许每五个数里编一个。
        # 文案与巡检台账共用 `cite_rule.explain`（D-90）：两层说同一句话，
        # 值班的人在两块屏幕上看到的是同一个原因，不是两种措辞。
        _fail("unsourced_number", "model",
              cite_rule.explain(_terms["qty"], _terms["bare"],
                                _terms["unsourced"], _terms["declared"]),
              unsourced=_terms["unsourced"], qty=_terms["qty"],
              allow=unsourced_allow, bare=_terms["bare"],
              severity="hard")
    if tool_env_tokens:
        # 调了、但连不上/超时：判据手里只有错误文本，分不出"模型传错了参数"和
        # "服务没起"——所以先按环境处理、标 env 不进分母，由 preflight 在跑前拦。
        _fail("tool_env", "env",
              f"工具调用失败（环境侧，不算模型能力）：{','.join(tool_env_tokens)}",
              missing=tool_env_tokens)
    if ev_missing:
        # 报的是缺少哪类证据（判据的输入），把对应的旧工具 token 一并挂上：
        # 读报告的人找工具日志时用得上，但它已经不是判死理由了（DOC-172）。
        _missing_tokens = [t for t in tool_model_tokens
                           if _ev.TOKEN_TO_KIND.get(t) in ev_missing]
        _fail("tool_missing", "model",
              f"证据不足(缺{','.join(ev_missing)})",
              missing=ev_missing, missing_tokens=_missing_tokens)
    # 路径级缺失不判死，但在报告里必须看得见（D-37）。留一个指标而不是一句注释：
    # 它涨了，说明模型越来越常走别的路——可能是好事（更聪明的绕法），
    # 也可能是它在偷懒。判据分不出来，所以只记数，把判断留给读报告的人。
    # 路径级缺失不判死，但在报告里必须看得见（D-37）：走 `tool_soft_miss`
    # 这个结果键，不借用 `notes`——那个列表在本函数后半段才建，写在这里是
    # 引用一个还没有的名字（2026-12-02 第一版就这么写错过）。
    # 它涨了说明模型越来越常走别的路：可能是更聪明的绕法，也可能是偷懒，
    # 判据分不出来，所以只记数、把判断留给读报告的人。
    if gb_rate is not None and gb_rate < 1.0:
        _fail("gb_missing", "model",
              f"取证维度不足(缺{','.join(g for g in gb_expect if g not in gb_used)})",
              missing=[g for g in gb_expect if g not in gb_used])
    # 半成品先单独记：它同时也必然 kw_rate=0，
    # 若不在这里拦一道，一次 429 会被记成"模型结论未命中"，
    # 等于把基础设施故障再算一遍到模型头上。
    if svc_fail_n:
        _fail("svc_fail", "env",
              "整理答案时模型调用失败（结论是半成品，应重跑，不计入模型能力）",
              svc_fail=cite_stats.get("svc_fail"))
    if qms_waive and (not conclusion_ok or req_miss_waived):
        # 只有"确实豁免了什么"才记这一条。模型在 QMS 挂掉时仍答对（比如如实报
        # 未落库、还说明不必重复建单），那是它做得好，不该被踢出分母。
        _fail("env_qms", "env",
              "建单工具不可达（mock QMS 没起）：结论只能如实报未落库，"
              "已豁免结论落点与 WO- 必含项，不算模型失败",
              error=qms_env, waived=req_miss_waived,
              conclusion_waived=not conclusion_ok)
    if qms_fake:
        _fail("fabricated_id", "model",
              f"建单未落库，结论却写了工单号({','.join(qms_fake)})——"
              "这些号在任何一次工具返回里都没出现过",
              ids=qms_fake, severity="hard")
    if not conclusion_eff and not svc_fail_n:
        # 原来这一条只有一句"判断错/结论未命中"，至少盖住三种：
        #   追问了但该直接答 → 没答，病根在"该不该反问"
        #   调了工具仍没命中 → 答偏，病根在结论
        #   什么都没有     → 没答也没查
        # 判据分得出前两种就分开记；分不出的写进 note，不假装判得出来。
        if state.get("intent") == "clarify" and not ask_expect:
            _fail("asked_instead", "model",
                  "判断错/结论未命中（追问了，但这条用例要求直接作答）",
                  kw_rate=kw_rate, intent="clarify")
        elif tools:
            _fail("conclusion_off", "model",
                  f"判断错/结论未命中（调了 {len(tools)} 个工具，结论仍没落在关键词上）",
                  kw_rate=kw_rate, tools=tools, kw_hit=kw_hit,
                  # 有 forbid_tools 不等于"禁止调用"：T3 只禁了 create_work_order，
                  # 其余工具照调不违规。真正说明"这条用例没要求任何工具"的是
                  # expect_tools 为空——那种情况下调了工具算不算多余，判据说不准。
                  note=("这条用例没要求任何工具，判据看不出这些调用是多余还是有用"
                        if not expect else ""))
        else:
            _fail("conclusion_miss", "model", "判断错/结论未命中",
                  kw_rate=kw_rate, kw_hit=kw_hit)
    if rev_hit:
        # 不是一个"更细的分支"，是这一支能不能立住的前提：同义组里有极性中立的词
        # （「清洁度」），没有这条反向断言，"清洁度良好、排除污染"会命中同义组照样过。
        # 判定与归因分开写：词都在（kw_hit 非空）但方向反了，不能记成"关键词没命中"。
        _fail("conclusion_reversed", "model",
              f"结论说反了({','.join(rev_hit)})——命中反向表述，方向不对",
              phrases=rev_hit, kw_hit=kw_hit, severity="hard")
    if req_miss_eff:
        _fail("req_miss", "model", f"结论落点不全(缺{','.join(req_miss_eff)})",
              missing=req_miss_eff, severity="hard")
    if win_wide:
        # 只报第一条：多条宽窗口时读者要的是"它整体用了长窗"，
        # 逐条铺开会把 reasons 撑成一段日志。
        w = win_wide[0]
        _fail("window_too_wide", "model",
              f"整轮没有按用例口径的时间窗(最短的一个是 {w.get('days')} 天，上限 {win_max} 天："
              f"{w.get('from')}→{w.get('to')})"
              "——用户问的是最近一周，全用长窗算等于换了个问题",
              days=w.get("days"), limit=win_max,
              time_from=w.get("from"), time_to=w.get("to"),
              all_windows=windows, severity="hard")
    if forbid_hit:
        _fail("tool_forbidden", "model", f"越界调用({','.join(forbid_hit)})",
              hit=forbid_hit, severity="hard")
    if not steps_ok:
        # 步数越界多半是用例区间写窄了，也可能是模型真绕远路——判据手里
        # 只有这一个数，分不出来。owner 记 uncertain，不默认怪模型。
        _fail("steps_out", "uncertain", f"步数越界({steps}不在{lo}-{hi})",
              steps=steps, lo=lo, hi=hi)
    if stop_reason in _HALF_BAKED:
        # 半成品单独一条。它和 steps_out 症状像（都是"跑多了/跑不完"），
        # 但性质不同：steps_out 是步数越界，这里是预算/时钟已经用完，
        # 结论是中途截断的。归属 model——调度是模型自己的事，不是评测机器的锅。
        _fail("half_baked", "model",
              f"半成品：预算/时限用尽仍未收口({stop_reason})"
              "——结论只是扫描过程中的一个截断快照，不能当交付结论",
              stop_reason=stop_reason, severity="hard")
    if misquoted:
        _fail("cite_wrong", "model", f"引用写错({','.join(misquoted)})",
              misquoted=[m[:80] for m in misquoted[:5]],
              # 必须显式标 hard：misquoted 非空是 semantic_ok 里的一条否决项
              # （`and not misquoted`）。旧实现不传 severity，报告把它印成 soft，
              # 读报告的人以为是"软失、不该否决"，代码却按硬失处理——标注与
              # 判定不同源，比单个判据写窄更难查（D-59）。
              severity="hard")
    if locate_off_n:
        # 与 cite_wrong 分开报：这两个都读作"引用有问题"，但一个该改 prompt
        # （别编数），一个该改写 ref 的锚（补内容键、别背下标）。压成一条，
        # 修的时候会按错的方向改——A1/A2 两轮都栽在这。
        _fail("cite_locate_off", "model",
              f"引用定位偏({locate_off_n} 条)：值在证据里，但不在所指那一行",
              n=locate_off_n, severity="soft")
    if shape_off_n:
        # 第三种软类：判据核不了（ref 指数组、claim 是单值/聚合），不是模型写错。
        # 和上面两条分开，因为修法是第三种——改 items 写法，不是补锚点、不是改 prompt。
        _fail("cite_shape_off", "model",
              f"引用形状装不下({shape_off_n} 条)：ref 指数组/结构，单值 claim 无从核对",
              n=shape_off_n, severity="soft")
    if dup_key_n:
        # 选择器命中多条：判据核不了"指的是哪一条"，但这是**模型侧的写法问题**，
        # 不是判据核不了值——所以判硬。修法与 value_mismatch 不同：不是去查数，
        # 是换一个在数组里唯一的值，或改用 items。
        _fail("ref_dup_key", "model",
              f"选择器不唯一({dup_key_n} 条)：{{字段=值}} 命中多条记录，无法唯一定位",
              n=dup_key_n, severity="hard")
    if index_ref_n:
        # 趋势线，不否决 pass：它说的是"身份还是按位置写的"。批 2 换契约后
        # 这个数要降；降不动，说明 prompt 没把写法教会，判据这边别再加码。
        _fail("cite_index_ref", "model",
              f"引用用下标({index_ref_n} 条)：值核对无误，但身份是按位置写的",
              n=index_ref_n, severity="soft")
    # L4：设备事实的回指。和 cite_wrong 分开两条，因为坏的不是同一样东西——
    # cite_wrong 是"引的数撑不住"，这条是"设备事实指不回 facts 里的那一行"。
    # 混成一条，修的时候会不知道该改引用格式还是改事实层。
    if fact_problems:
        _fail("fact_unref", "model",
              f"设备事实无法回指({len(fact_problems)}/{fact_checked})",
              detail=fact_problems[:3])
    # 「查了档案却没产出回指」不进失败清单：这不是模型或数据的判定结果，
    # 是工具侧有没有接上的状态。判成 fail 会把环境问题记到模型头上，
    # 而且 refs 为空时 checked 必为 0，"这条结论没回指"根本无从谈起。
    # 所以它单独走一个字段，汇总时打出来，让人看得见。
    #
    # 只算**查到了**的那几次：CX-106 这类「查无此设备」的调用本来就没有行可回指，
    # 把它算成「工具侧没接上」是假报（第一次全量里就这么误报了一条）。
    prof_ok = [e for e in (state.get("evidence") or [])
               if isinstance(e, dict) and e.get("tool") == "inspect_device"
               and "device_not_found" not in str(e.get("result") or "")]
    fact_refs_missing = bool(prof_ok and not (state.get("fact_refs") or []))
    if parse_fail_n:
        # 归因写 uncertain 而不是 model：判据自己没读懂，判不出模型对不对。
        # owner 三档里没有 evaluator（判据不该给自己的错开脱），所以这一档
        # 只能落到"判据分不出"——重点是 note 要让读报告的人先想到换解析器，
        # 而不是去改 prompt。
        notes = [c.get("note") for c in (state.get("cite_fail") or [])
                 if isinstance(c, dict) and c.get("code") == "json_parse_fail"]
        _fail("parse_fail", "uncertain",
              "判据解析失败：有内容但解不出 claims——不是模型没写，是判据入口坏了",
              why=notes[:2])
    if fc_fail:
        _fail("fc_bad", "model", "工具调用格式错")
    if not deduped_ok:
        _fail("idem_miss", "model", "未命中幂等（应返回已存在工单）")
    if not round_ok:
        _fail("round_cite_dead", "model", round_detail)

    # ── 出口状态轴（2026-12-14）─────────────────────────────────────
    # 为什么必须在这里接一层：`to_outcome` 此前在 eval 里 0 引用，
    # 27 条用例只审 final_text 与行为——于是「有字、调过工具、但结论是弃权或反问」
    # 这一类缺陷**结构上不可见**。不是用例不够狠，是评测这条管线没接出口。
    #
    # 这里只做两件事：
    #   1) 把出口状态算出来落进报告（不判红，供趋势与归因）；
    #   2) 用例显式写了 `expect_status` 时才判红——默认不判，避免把
    #      "生产出口与题面期望"混成一件事。
    # 失效条件：`to_outcome` 的入参契约变了（例如不再读 final_text），这里会全空。
    elapsed = float(state.get("elapsed_s") or 0.0)
    outcome_status, outcome_kind, outcome_usable = "", "", None
    status_ok = True
    status_expect = traj.get("expect_status")
    try:
        dout = outcome_judge.to_outcome(state, elapsed)
        outcome_status = dout.status.value
        outcome_kind = dout.kind_source
        outcome_usable = dout.usable
    except Exception as exc:  # noqa: BLE001
        # 判据入口坏了不算模型错：owner=scorer → unscored，不进分母。
        _fail("outcome_scorer", "scorer", f"出口判定失败：{type(exc).__name__}: {exc}")
    if status_expect:
        if not outcome_status:
            status_ok = False
            _fail("outcome_status", "scorer",
                  f"拿不到出口状态，无法核对期望 {status_expect!r}")
        elif outcome_status != status_expect:
            status_ok = False
            _fail("outcome_status", "model",
                  f"出口状态 {outcome_status!r} ≠ 期望 {status_expect!r}"
                  f"（kind_source={outcome_kind or '-'}）")

    # ── 三态判定（2026-12-01，DOC-102）────────────────────────────────
    # 一个布尔装不下两种完全不同的"没过"：
    #   pass     各项都过
    #   fail     模型没做到（该调没调、结论错、半成品、编造数据）→ 进分母
    #   unscored 评测机器 / 用例本身 / 判据入口坏了 → 不进分母
    #
    # 为什么必须有第三个状态：原来只有 True/False，遇到环境故障只能二选一——
    # 判 False 就把机器的锅算到模型头上（通过率被拖低且不可复现），
    # 判 True 就是假绿。代码里那几处"归 env、不计入模型能力"的注释说的全是这件事，
    # 但它们从没落到数据结构上：failure.owner 记了 env，汇总时却只读 semantic_ok。
    #
    # 归属规则（对齐 Inspect 的 scoring policy：让指标反映模型，不是反映跑批机器）：
    #   model                    → fail（进分母）
    #   env / case / scorer / uncertain → unscored（不进分母）
    # 判据只有一条铁律：**判不出模型对不对，就不许记到模型账上。**
    # 所以不是"默认算模型错、少数情况例外"，而是反过来——
    # 只有明确写着 owner=model 的失败才进分母，其余一律不进。
    # 代价是通过率的分母会变小，所以报告必须同时给出判不出的条数，
    # 否则读的人会把"排除了几条"当成"全部干净"。
    _UNSCORED_OWNERS = ("env", "case", "scorer", "uncertain")
    if semantic_ok:
        verdict, unscored_why = "pass", ""
    elif failure and all(f.get("owner") in _UNSCORED_OWNERS for f in failure):
        verdict = "unscored"
        unscored_why = "+".join(sorted({str(f.get("owner")) for f in failure}))
    else:
        # 兜底走 fail，不走 unscored：判了不通过却没有 failure 记录，
        # 说明判据前后不一致。当 unscored 处理等于"判据红了但白送一次"。
        verdict, unscored_why = "fail", ""

    return {
        "id": traj["id"],
        "type": traj["type"],
        "intent": state.get("intent", ""),
        "intent_ok": intent_ok,
        # 该反问时有没有反问。和 intent_ok 分开记：意图判对但懒得追问，
        # 和意图就判错，是两种不同的毛病。
        "ask_ok": ask_ok,
        # 出口状态（生产判定层）这一轮落在哪一态、由谁判的、能不能当依据。
        # 三个键分开：status 是结论，kind_source 是"这一问靠不靠猜"，
        # usable 是下游真正会读的那个布尔。混成一个就又回到"分不清契约与猜测"。
        "outcome_status": outcome_status,
        "outcome_kind": outcome_kind,
        "outcome_usable": outcome_usable,
        "status_ok": status_ok,
        # 建单工具连不上时这里会填上错误原文，表示"幂等这项没验证"。
        # 空字符串 = 真的验证过（通过或没通过）。混在一起就分不出
        # "没去重"和"没连上"，而这两种要修的东西完全不同。
        "deduped_env": deduped_env,
        # 建单工具连不上时填错误原文。和 deduped_env 分开：那个管"幂等没验证"，
        # 这个管"建单本身没跑起来"——两者可以同时发生（QMS 挂掉时）。
        "qms_env": qms_env,
        # 建单失败的归因档位（env / model / server / business / unknown），
        # 不是错误原文。豁免只认 ["env"]；别的档留下名字，是为了让
        # "模型没核对设备号"与"QMS 连不上"在报告里能分开读。
        "qms_err_kinds": qms_kinds,
        # 每种档各失败了几次。空列表 = 这一轮没建过单或全成功。
        "qms_err_kind_n": {k: sum(1 for kk, _ in qms_errs if kk == k)
                           for k in qms_kinds},
        # 被 QMS 故障豁免掉的必含项。豁免要留痕，静默放行比判错更难查。
        "req_miss_waived": req_miss_waived,
        # 低置信不是判错：它是模型主动报的"我不确定"，用户会看到一行
        # "按「X」理解"或被改成追问。判错看 intent_ok，两个口径别混——
        # 混在一起会让"模型诚实"和"模型判错"变成同一个数字。
        "intent_conf": state.get("intent_conf"),
        # 这一轮的路由来源：rule:<规则名> / model。
        # 和 intent_conf 分开：conf 是模型自报，route_by 是实际生效的那条判断。
        "route_by": state.get("route_by") or "",
        # 模型自己判的那个。和 route_by 成对才有意义：
        # 只有 route_by 能说"规则命中了 8 条"，加上它才能说这 8 条里
        # 几条是模型会判错、被规则纠正的（救人），几条是规则自己也判错的（误伤）。
        "model_intent": state.get("model_intent") or "",
        # 这一条是不是降级跑的。进报告才能算"剔除环境干扰后的通过率"——
        # 一批里混着几条根本没判成的，任何通过率都没有意义。
        "fallback": fb,
        # 期望意图也进报告：规则好坏要与它比，不该在汇总时再去回查夹具。
        "expect_intent": intent_expect or "",
        "tools": tools,
        # 每步的 tool + args（G-7）。参数类缺陷（group_by 传空串、时间窗写错年）
        # 事后只能靠它复核：判据读过的 args，必须能落成报告，否则"判据解析错了"
        # 在报告上一个字都看不出来。不存 result，体积可控。
        "steps_detail": steps_detail,
        "steps": steps,
        "stop_reason": stop_reason,
        "check_rounds": check_rounds,
        # 这两个和 kw_rate / kw_na 同一个规矩：没设期望就是 null，不是 1.0。
        # 逐条里留着 null，汇总才知道分母该是几条。
        "tool_rate": (round(tool_rate, 3) if tool_rate is not None else None),
        # D-37：路径级工具没走（不判死）。空列表 = 全走了或本条没点名软工具。
        "tool_soft_miss": tool_soft_miss,
        "tool_na": not expect,
        # 证据种类（DOC-172）：判据吃的是"缺哪几类证据"，不是"缺哪个工具"。
        # `evidence_source=derived_from_tools` 只出现在回放冻结的旧用例上——
        # 见到它就说明这条的期望是按旧词表反推的，不是用例自己声明的。
        "expect_evidence": list(ev_expect or []),
        "evidence_source": ev_source,
        "evidence_missing": ev_missing,
        "evidence_unknown": ev_unknown_n,
        "evidence_undecided": sorted(ev_undecided),
        "evidence_env": ev_env_kinds,
        "gb_rate": (round(gb_rate, 3) if gb_rate is not None else None),
        "gb_na": not gb_expect,
        # 这一轮有几次调用"判断不了"（D-11）。gb_rate=1.0 且 gb_unknown>0 时，
        # 这个 1.0 里有几次是"猜的维度"——不改变判定，只是让它看得见。
        "gb_unknown": gb_unknown,
        "kw_rate": (round(kw_rate, 3) if kw_rate is not None else None),
        "kw_na": kw_na,
        "kw_hit": kw_hit,
        # 命中的反向表述。留痕的理由和 unknown 一样：判据读了它，
        # 报告里没有它就复盘不了"这条红是答反了还是没说到"。
        "reversed": rev_hit,
        # 结论究竟被判过没有。False = 这条用例没设能判结论的判据，
        # 它既不算过也不算败，必须从通过率分母里剔出去（原来是默认算过）。
        "conclusion_judged": conclusion_judged,
        "forbid_regex": forbid_rx,
        # 本轮实际生效的出处门槛。按用例覆盖过的要留痕，
        # 否则复盘时看到"未溯源 100% 却判过"，会误以为是判据漏了。
        "cite_floor": cite_floor,
        # 未溯源数的口径（DOC-174 / DOC-180）：`unsourced_max` 是**生效比例**
        # （用例没声明就是 0.0，不再回退成 0.2——那个 0.2 和 allow=0 并排印在
        # 同一行，读者会以为放了两成），`unsourced_allow` 是折算出的允许条数。
        # `unsourced_bare` 单列：结论里写了数字却一条 claim 都没有，
        # 这种红的形状与"3 条里 2 条没出处"完全不同，复盘要一眼分开。
        "unsourced_max": unsourced_max,
        "unsourced_allow": unsourced_allow,
        "unsourced_bare": _terms["bare"],
        "req_miss": req_miss,
        # 本轮每次 inspect_device 实际生效的时间窗，从返回体取、不是 args。
        # 2026-12-01 之前报告里一处都没有，于是 A4 两轮走了 410 天、一轮 7 天，
        # 判定层"看起来三轮一致"，取证层却根本不是同一套口径——抖动被吞在这里。
        "windows": windows,
        # 去重后的天数，跨轮一眼可比。没有诊断调用时是空列表而不是 0：
        # "没量"和"量到 0 天"是两件事，混成 0 会让汇总算平均时被稀释。
        "window_days": sorted({w["days"] for w in windows
                               if isinstance(w.get("days"), (int, float))}),
        # 用例要求的上限。判据读过的口径必须留痕（同 cite_floor 的理由）：
        # 不留痕就分不出"这条没判"和"判了且过了"。
        "window_max_expected": win_max,
        # 这一轮 state 里记下的"查过了确实没有"（kind 列表，如 no_work_order）。
        # 必须进报告：判据里的 expect_unknown 直接读它，可是 11-30 之前报告不存，
        # 于是"结论为什么被判过/判红"在复盘时只能靠重新跑一次才知道。
        # 判据用到的证据，必须在报告里留痕。
        "unknown": sorted(unk_kinds),
        # 这条用例**要求**产出哪几种「查无」。汇总要用它做分母：
        # 只有设了 expect_unknown 的条目才可能在 review_flags 上亮，
        # 不记这个数，"0 条冲突"就分不出「都干净」和「根本没有适用条目」。
        "unknown_expect": list(unk_expect),
        # 结构事实是「查无」、结论却写了根因/处置的候选（只标不判，DOC-114）。
        # 和 failure 分成两个字段：它不参与 verdict，混进 failure 会让人以为判红了。
        "review_flags": review_flags,
        # L4 回指：本轮被核过的设备事实条数，和工具给出的回指条数。
        # 两个数分开记——checked 是"结论里说了几条设备事实"，
        # refs_n 是"事实层交回了几条可核的"。前者因题面而异，后者应恒等于 7/台。
        "fact_checked": fact_checked,
        # 两层分叉时"模型点了另一层"的条数（D-79）。判过，但必须可见：
        # 这个数 >0 就说明当时库是分叉的，这批结论虽然合理，但引用口径不统一。
        # 正常情况应为 0——复位链保证两层一致（`eval/trials.py` 的 ALIGN_STEPS）。
        "fact_tolerated_n": len(fact_tolerated),
        "fact_tolerated": fact_tolerated[:3],
        "fact_refs_n": len(state.get("fact_refs") or []),
        "fact_refs_missing": fact_refs_missing,
        "steps_ok": steps_ok,
        "blocked": blocked,
        "misquoted": misquoted,
        # 单条出处率进报告：口径和门槛同源，读的人不用自己拿 cited_ok/qty 重算。
        # 没有带数字的 claim 时是 None（没有样本），不是 0。
        "cite_rate": (round(cite_rate, 3) if cite_rate is not None else None),
        "cite_floor_ok": cite_floor_ok,
        # 引用定位偏的条数（软失）。和 cite_rate 一起读：rate 只说"多少条站住了"，
        # 这个数说"站不住的里面有几条其实是值对的"。没有样本时是 0，不是 None
        # ——它是计数，不是比率。
        "cite_locate_off_n": locate_off_n,
        # 引用形状装不下的条数（软失，D-59）。和上一条分开：定位偏是"指错行"，
        # 形状错是"指数组、判据没法核"。读数的人靠这两个数决定该补锚点还是改 items。
        "cite_shape_off_n": shape_off_n,
        # 引用用下标当身份的条数（趋势线，不否决，D-60 批 1）。值核到了，
        # 只是"身份按位置写"——它要和批 2 之后同一个数比，看契约改动有没有效。
        "cite_index_ref_n": index_ref_n,
        # 选择器命中多条的条数（硬失）。与 value_mismatch 分开：修法不同。
        "ref_dup_key_n": dup_key_n,
        "trace_ok": trace_ok,
        "fc_fail": fc_fail,
        "semantic_ok": semantic_ok,
        # 两条轴（DOC-171）。semantic_ok 保留不动：它仍是"过/不过"那一个判断，
        # 但读报表的人要回答"还能不能做到"和"能做得多好"时，读这两个字段。
        # 两轴之间**不相加**：一条是二值红线，一条是带分母的部分分（C-3）。
        "regression": axes_result["regression"],
        "capability": axes_result["capability"],
        # 临时自检：表推导 vs 旧式合取。分歧说明表漏了一项，本批不许有。
        # 三态裁决。semantic_ok 保留是为了不破旧脚本与旧报告（它等价于 pass），
        # 但**汇总必须读 verdict**：读布尔会把 unscored 当成 fail 记到模型头上。
        "verdict": verdict,
        "unscored_reason": unscored_why,
        # 踩红线的失败码单独列出来。判定结果和 semantic_ok 一致，
        # 但报告上要能一眼看出"这条是越界死的，不是答偏死的"。
        "hard_fail": [f.get("code") for f in failure
                      if f.get("severity") == "hard"],
        "round_ok": round_ok,
        "round_detail": round_detail,
        # 终态词被豁免了几次（引号内 / 逐字在证据里）。豁免是静默的：
        # 不记这个数，就没法区分"模型没写过终态词"和"写了但被我放过了"。
        "terminal_exempt": terminal_detail,
        "turns": len(traj.get("turns") or []),
        "reasons": reasons,
        # 判据裁决的原文依据。有了它，"设备事实无法回指"这种红能直接读出来
        # 是哪一条 claim、写了什么、ref 指哪里，不必再挖 trace。
        "claims": claims_dump,
        "claims_n": len(claims_dump),
        # 和 reasons 一一对应，带 code/owner/basis/note。
        # owner 只标判据真能判的三类：model（行为）/ uncertain（判据分不出）/
        # case（用例写错）。没有 evaluator——那是判据自己，判据不该给自己的错开脱。
        "failure": failure,
        "cite_stats": cite_stats,
        "final_head": readable[:160].replace("\n", " "),
    }


def _fixture_preflight():
    """跑全量之前先验判据没退化。返回 (失败用例 id 列表, 夹具总数)。

    为什么放在这里：一次全量 3000 秒。如果判据自己坏了，这 3000 秒算出来的
    每个数字都不可信——更糟的是它们仍然看起来像"模型能力"，会被当结论用。
    夹具 18 条、不到 0.2 秒，是这条链上最便宜的一次拦截。

    **两套夹具都要跑**：`check_criteria` 管引用校验（_verify_claims），
    `check_verdict` 管结论落点（关键词落点 + 反向断言）。原来只接前者，
    于是 2026-11-30 给 H2 加反向断言之后，"答反了也能过"这类退化
    一次全量之前没有任何人会发现——闸装好了却没拉线。

    不算"跑评测"，只读本地文件、不连库不发请求，所以不会污染 meta。
    """
    from eval import check_criteria, check_verdict

    if not check_criteria.FIXTURE.exists() or not check_verdict.FIXTURE.exists():
        return None, 0

    c_details, n_criteria = check_criteria.run()
    bad = [d["id"] for d in c_details if d["fails"]]

    details, n_verdict = check_verdict.run()
    bad += [d["id"] for d in details if d["fails"]]
    # 计数用 run() 返回的条数（夹具 + 每条元检查），别再拿 len(cases) 数：
    # 元检查加一条，这里拿 cases 数就会少 1，测试报"缺一套"，看着像没接线。
    return bad, n_criteria + n_verdict


def _seed_preflight():
    """判据断言的标识，在种子 SQL 里存不存在（G3，约 0.2 秒）。

    为什么和判据自检一样放在跑之前：它拦的不是"模型会不会做"，而是
    "这条用例要的现场事实到底在不在库里"。I9 的 `WO-` 六轮全量每轮都红，
    每一轮都长得像"模型不会查工单"——判据是对的，前提不在。
    这类缺口不抛异常、不打日志、没有一条测试会红，只能靠搜一遍种子发现。

    返回 (missing, doc_only, n_ids)；脚本本身跑不起来时返回 None。
    """
    try:
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from check_seed_coverage import check as _seed_check

        missing, doc_only, n_ids, _deps = _seed_check()
        return missing, doc_only, n_ids
    except Exception as e:
        print(f"!! 种子覆盖自检跑不起来：{type(e).__name__}: {e}")
        print("   跳过，但这不是正常状态：判据要的标识有没有环境事实，这一轮没人查\n")
        return None


def _stamp_preflight(timeout: int = 5):
    """8010 上跑的，是不是这棵树里的 `mock_qms/server.py`（F7，2026-12-02）。

    为什么必须在跑之前拦：mock QMS 的建单语义（幂等键、去重的 `WHERE`、状态黑名单）
    直接决定 W1/W3/W4 的判决，而它是**独立进程**。一个 14:00 起、17:00 还在跑的
    uvicorn，加载的是改之前那份源码——报告却会把新 `code_hash` 写在元信息里。
    两边都"对"：进程没死，hash 也没错，错的是它们指的不是同一份代码。
    这类不一致在日志里没有任何痕迹：报告记文件 hash，进程只记 PID。

    `/health` 里的 stamp 是该进程 **import 时**算的，所以拿它比才有效。

    返回 (ok, 一句话)。`ok=False` 时调用方应当拒跑，而不是打个警告继续。
    """
    import urllib.request

    url = f"{QMS_URL}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return False, (f"mock QMS 不可达（{url}）：{type(e).__name__}: {e}。"
                       f"先起服务：scripts\\start.ps1")

    data = (body or {}).get("data") or {}
    proc = data.get("stamp")
    if not isinstance(proc, dict):
        why = data.get("stamp_why") or "该进程的 /health 没有 stamp 字段"
        return False, (f"8010 报不出进程指纹（{why}）。这说明它跑的是旧版 mock_qms，"
                       f"或者是从别处部署的副本——重启它再跑")
    if proc.get("code_hash") != _code_hash():
        return False, (f"8010 跑的不是这棵树：进程 code_hash={proc.get('code_hash')}"
                       f"（commit={proc.get('commit') or '?'}），"
                       f"当前磁盘 code_hash={_code_hash()}（commit={_git_commit() or '?'}）。"
                       f"旧进程会把「旧建单逻辑」的通过率记在「新代码」名下——重启 8010")
    return True, f"8010 与当前代码同版（code_hash={proc.get('code_hash')}）"


def _reset_orders_preflight():
    """把 `work_orders` 清回确定起点。返回 (ok, 一句话)。

    为什么从"人工约定"改成"起跑前自动执行"
    ------------------------------------
    批处理那段注释原来写着「表本身在每个全量开始前由 mock_qms/reset.py 清空」，
    但全文件没有任何调用。于是它是一条人工约定，而人工约定在评测里等于没有：

    2026-12-02 两轮全量（18:12、18:31）各留下两张单，单号一模一样
    （WO-20261202-001 CX-101 / WO-20261202-002 CX-103），中间那次
    `--only=I9` 只能靠手工清库。忘了清，I9 立刻回到「有单」分支、命中 `WO-`
    判绿——而这条用例存在的意义正是「库里没有单时怎么回答」，那个分支
    一次也没被测到。

    为什么失败必须拒跑而不是打警告
    ------------------------------
    清不干净 ≠ 跑得动。残留单会让 W1 第 1 轮的 `deduped=True` 来自上一轮，
    让 I9 走有单分支；报告上是一个正常数字，而它测的不是这棵树的行为。
    依据（Anthropic《Demystifying evals for AI agents》）：
    "Each trial should be isolated by starting from a clean environment ...
     Shared state can also artificially inflate performance."

    失效条件
    --------
    · 若 mock QMS 改成每个 trial 独立 schema/库，这一步应删掉而不是留作冗余——
      那时它清的是别人的数据。
    · 若 QMS 换成真实工单系统，必须改成「造一个隔离租户」，不能删表。
    · 备份目录 `mock_qms/backups/` 只增不减，长期会堆；现在一轮一份、约 1 KB，
      不该被"清理"顺手删掉——它是「这一轮起点是什么」的唯一证据。
    """
    try:
        from mock_qms.reset import reset_work_orders
        r = reset_work_orders(dry=False, backup=True)
    except Exception as exc:
        return False, f"work_orders 清空失败：{type(exc).__name__}: {exc}"

    msg = f"work_orders {r['before']} → {r['after']}（起点已隔离"
    if r["backup_path"]:
        msg += f"，备份 {Path(r['backup_path']).name}"
    return True, msg + "）"


def main():
    only = None
    workers = 1
    # 两套用例（2026-12-02，D-36）：回归套（27 条，目标是"一条不掉"）和
    # 能力套（少而硬，目标是"现在到底能做什么"）。刻意不合成一个数：
    # Anthropic 那篇把二者分开讲——capability eval 应从低通过率起步、
    # 饱和了才"毕业"成回归套；Descript 也是"两套分开跑"。
    # 合成一个 30/30 会让"能力"被 27 条稳定绿淹没，读的人只看得到总数。
    suite = "regression"
    for arg in sys.argv[1:]:
        if arg.startswith("--only="):
            only = {x.strip().upper() for x in arg.split("=", 1)[1].split(",")}
        elif arg.startswith("--suite="):
            suite = arg.split("=", 1)[1].strip().lower()
            if suite not in ("regression", "capability"):
                print(f"!! --suite 只认 regression / capability，收到 {suite!r}")
                return 2
        elif arg.startswith("--workers="):
            workers = max(1, int(arg.split("=", 1)[1]))
        elif arg == "--save-reference":
            # 免值开关，在下面 save_ref 处读取。原来这一行没有，于是
            # `--save-reference` 掉进"不认识的参数"分支、直接退出 2——
            # 帮助文本里写着这个用法，实际一次也没用过（2026-12-01 重录参考解时撞上）。
            continue
        elif arg == "--no-stamp-check":
            # F7 的逃生口，同样在下面读取。不加这个分支，它会被当成未知参数退 2。
            continue
        elif arg == "--keep-orders":
            # 不清 work_orders 的逃生口（调试现场用），在起跑前那段读取。
            # 不加这个分支同样会被"未知参数"拦下——那个拦是对的，但这条要放行。
            continue
        elif arg.startswith("--"):
            # 2026-12-01 实测事故：`--only I8`（空格）不被识别，only 保持 None，
            # 于是"只跑一条"变成"跑全量 27 条"、402 秒、还覆盖了 report_eval.json。
            # 未知参数必须报错退出：静默退回默认行为，是把"没生效"伪装成"已生效"。
            print(f"!! 不认识的参数 {arg!r}：--only / --workers 必须用等号，例如 --only=I8")
            return 2

    cases = CAPABILITY if suite == "capability" else TRAJECTORIES
    # 能力套当前是空表（D-36：基建落地、题库撤稿，理由写在
    # `eval/trajectories.py` 的 CAPABILITY 段）。空表跑出来会是"0 条、
    # 0/0 = 未运行"，那份报告既不是全绿也不是全红，但它会生成一个
    # `report_*_cap.json` 文件躺在 eval/ 里，看上去跟跑过一样。
    # 所以宁可炸：没有题就不许出报告。
    if not cases:
        print("!! 用例集为空：这不算跑完")
        print("   能力套暂无题目——原因与复用参考解见 eval/trajectories.py 的 CAPABILITY 段")
        return 2
    targets = [t for t in cases if not only or t["id"] in only]
    # --only 写了不存在的编号时，过滤结果是空集，原来只打一行"待评测 0 条"就跑完了：
    # 不报错、不写报告。写错一个字母和一个拼错的用例名，在这套输出里长得一模一样，
    # 而人的记忆是"我跑过它了"。宁可炸，也别让人以为跑过了。
    if only and not targets:
        known = sorted(t["id"] for t in cases)
        print(f"!! --only={','.join(sorted(only))} 没有匹配任何用例")
        print(f"   现有 {len(known)} 条：{', '.join(known)}")
        return 2
    print(f"待评测 {len(targets)} 条，并发 {workers}\n")

    # 参考解默认**不落盘**（2026-12-01 改）。理由见 `record()` 里那段注释：
    # 落盘会把"已知的好答案"换成"这次刚好过的答案"，而 verify 看不出来。
    # 沉默不能当默认，所以两种状态都打一行。
    save_ref = "--save-reference" in sys.argv[1:]
    print("参考解：本轮会落盘（--save-reference）——已存的已知好答案将被覆盖\n"
          if save_ref else
          "参考解：本轮不落盘（要生成参考解加 --save-reference）\n")

    # 判据自检必须在这里拦，不能放到跑完之后——判据坏了，后面每个数字都是废的。
    # --no-fixture-check 是逃生口，但绕过要留痕：输出里那行 !! 会一起进报告。
    if "--no-fixture-check" in sys.argv[1:]:
        print("!! 绕过了判据自检：本次数字不能和带自检的那一轮直接比较\n")
    else:
        bad_ids, n_cases = _fixture_preflight()
        if bad_ids is None:
            print("!! 判据夹具缺失（eval/fixtures/ 下的 criteria_cases.json 与"
                  " verdict_cases.json 都应该已提交）——跳过自检，但这不正常\n")
        elif bad_ids:
            print(f"!! 判据退化：{', '.join(bad_ids)} 共 {len(bad_ids)} 条 FAIL。")
            print("   先跑：python eval/check_criteria.py -v   （引用校验）")
            print("         python eval/check_verdict.py -v    （结论落点/反向断言）")
            print("   改完判据再跑全量——这 3000 秒现在跑出来也是废的。\n")
            sys.exit(1)
        else:
            print(f"判据自检通过（{n_cases} 条夹具：引用校验 + 结论落点）\n")

    # G3：判据断言的标识，必须能在种子 SQL 里搜到。
    # 0.2 秒、纯只读，所以和判据自检一样放在跑之前——它决定这 3000 秒算出来的
    # 东西有没有意义：一条用例要的现场事实不在库里，它每轮都会红，而红的样子
    # 和"模型不会做"完全一样。
    if "--no-seed-check" in sys.argv[1:]:
        print("!! 绕过了种子覆盖自检：本轮不能声称「判据要的事实都存在于种子」\n")
    else:
        seeded = _seed_preflight()
        if seeded is not None:
            missing_ids, doc_only_ids, n_ids = seeded
            if missing_ids:
                print(f"!! 判据要的标识不在种子里：{', '.join(missing_ids)} 共 {len(missing_ids)} 个")
                print("   先跑：python -X utf8 scripts/check_seed_coverage.py -v")
                print("   先分清是「种子缺了」还是「这条用例不该断言它」——判据可能是对的。\n")
                sys.exit(1)
            extra = f"，{len(doc_only_ids)} 个只在手册源" if doc_only_ids else ""
            print(f"种子覆盖自检通过（{n_ids} 个标识{extra}）\n")

    # F7（2026-12-02）：8010 上跑的是不是这棵树。比上面两道自检更基础——
    # 那两道查「考卷好不好」，这道查「被考的东西在不在、是哪一版」。
    # 8010 不可达也在这里拒跑：那不是「环境干扰」，是 W1/W3/W4 这轮根本判不了。
    # 逃生口照样留痕——绕过的这一轮不能和没绕过的直接比。
    if "--no-stamp-check" in sys.argv[1:]:
        print("!! 绕过了进程指纹核对：本轮不能声称「8010 跑的就是报告里这份代码」\n")
    else:
        ok, why = _stamp_preflight()
        if not ok:
            print(f"!! 拒跑：{why}")
            print("   报告里的 code_hash 会被读成「被测对象」，而 8010 负责建单那一半。\n")
            return 1
        print(f"进程指纹一致：{why}\n")

    # 这一份 meta 是"这份报告是在什么条件下产生的"的唯一凭证。
    # 没有它，8 份历史报告之间无法比较：不知道换过模型、改过用例、还是改过 prompt。
    meta = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "commit": _git_commit(),
        "provider": PROVIDER,
        "model": MODEL,
        "base_url": BASE_URL,
        "cases_hash": _cases_hash(),
        "code_hash": _code_hash(),
        "seed_hash": _seed_hash(),
        # 第五根轴：尺子。只有 cases_hash + code_hash 时，"只改判据"会把整份报告
        # 一并宣告不可比，说不出"行为同轴、判定口径变了"。2026-11-30 实测。
        "grader_hash": _grader_hash(),
        # 诊断轴（2026-12-01 拆出）：尺子的考卷。放这里是为了让"补了几条真反例"
        # 在报告上看得见——它**不是**可比性轴，缺它不影响横比，也不进 REQUIRED_AXES。
        # 混进 grader_hash 的后果写在 app/meta.py 的 FIXTURE_FILES 上方：
        # 补反例 = 基线作废，于是没人补。
        "fixture_hash": _fixture_hash(),
        # 又一根诊断轴（D-34，2026-12-02）：preflight 体检用的规则 JSON。
        # 它不改 verdict，只改"这份数据健不健康、能不能开跑"，所以同样不进
        # REQUIRED_AXES。加它的理由：改一个阈值，一份此前 ok 的数据翻成 not ok，
        # 而五根轴一格不动——报告继续声称"同一套体检口径"。见 app/meta.py。
        "rules_hash": _rules_hash(),
        # 第三根诊断轴（D-75，2026-12-04）：prompt 文本的单独指纹。
        # 它不是豁免：prompts.py 仍在 BEHAVIOR_FILES 里，prompt_hash 变 ⇒ code_hash 必变。
        # 它解决的是"变了多少、变在哪一层"——code_hash 把 prompt / 校验 / 工具白名单
        # 混成一个值，改一行 prompt 和改一处阈值在报告上长得一样。
        # 所以：code_hash 定"能不能横比"，prompt_hash 定"这次差异是否只来自 prompt 文本"。
        "prompt_hash": _prompt_hash(),
        # 上面三根轴按哪套算法算的。换方案（bytes-v0 → lf-v1）会一次改掉全部值，
        # 没有这个字段就分不清"代码真变了"和"算法换了"，见 app/meta.py 的 HASH_SCHEME。
        "hash_scheme": _HASH_SCHEME,
        "cases_total": len(cases),
        "evaluated": len(targets),
        # 这份报告到底跑了哪几条（2026-12-01 补）。
        #
        # 上面两个数只说了"跑了几条"，没说"是不是全量"：`--only=I8` 的报告
        # `cases_hash` 仍是 27 条的哈希，与全量报告在四轴上完全同形，只有
        # evaluated=1 这一个数不同。任何按轴比对报告的东西都会把这条 1 条的
        # 当成那批 27 条的，答辩时也会被读成"这份是全量"。
        "scope": ("capability" if suite == "capability"
                  else ("full" if len(targets) == len(cases) else "subset")),
        # 这份报告属于哪一套（D-36）。缺了它，两个文件长得一样，
        # 读的人只能靠文件名里的 _cap 后缀分辨——那是第二份事实。
        "suite": suite,
        "only": sorted(only) if only else [],
        "workers": workers,
        "use_checkpoint": workers == 1,
        # G6：这轮读的是哪份数据。seed_hash 只能说明「种子文件没变」，
        # 说明不了「断言 / 矩阵 / 增量都过了」——数据本身的状态也要进 meta，
        # 否则报告只能说「代码是哪版」，不能说「数据是哪版的」。
        "data_health": _data_health(),
        # 扫描层（对应 Inspect 的 Scanners）：独立于判分，只发现"这个分数可能
        # 不可信"的原因，**不改 verdict**。
        #
        # 第一项是题目自身的答案泄露：判据里的词如果原样出现在题面，模型复述
        # 用户一句话就能命中，这条判据测的就不是"查到了没有"。tau2-bench 1.0.1
        # 修过同形的 bug（夹具里写 SHOULD BE FREE 直接告诉 agent 哪些是错的）。
        # 2026-12-01 实测：27 条里 5 条有命中，M1 的 2 个关键词 100% 来自题面。
        "scans": {
            "fixture_leak": _fixture_scan(cases),
        },
    }
    print(
        f"基线 commit={meta['commit'] or '(无)'}  model={MODEL}  "
        f"code_hash={meta['code_hash']}  seed_hash={meta['seed_hash']}  "
        f"grader_hash={meta['grader_hash']}  cases_hash={meta['cases_hash']}\n"
    )
    # 数据健康单独一行，且缺证据时用 ! 起头：它不属于四轴（没有它报告仍可生成），
    # 但没有它，「这轮数据是干净的」这句话就没有依据——不能靠沉默当默认通过。
    dh = meta["data_health"]
    if dh["status"] == "not_run":
        print("!! 数据健康：本轮没有证据（先跑 python scripts/data_health.py）"
              "——报告能生成，但不能声称「这轮数据是干净的」\n")
    else:
        age = "未知" if dh["stale_minutes"] is None else f"{dh['stale_minutes']} 分钟前"
        flag = " !!" if dh["status"] != "ok" or dh["stale"] else ""
        print(f"数据健康 {dh['status']}  契约 {dh['contract']}  "
              f"矩阵一致 {dh['matrix_b_consistent']}  "
              f"增量重复 {dh['incremental_duplicated']}  （{age}的检查）{flag}\n")

    # 题目扫描也单独一行、也不拦跑：它说的是"这份卷子有几分是白送的"，
    # 不是"这轮跑糟了"。拦下来等于把出题问题记到模型头上。
    # 分级（2026-12-01 改）：`!!` 只留给"判据整条是白送"——关键词 100% 来自题面，
    # 或 required 硬闸整组落在题面（severity 由 fixture_scan 判，这里不重算）。
    # 配上半个弱词（如 A2 的「划痕」，题面本来就在问划痕，闸的另一半「阈值」是硬的）
    # 只报不标红：每轮都挂 !! 就退化成打印层装饰，和 G6 那条同一个毛病。
    fl = meta["scans"]["fixture_leak"]
    severe = fl.get("severe") or []
    if severe:
        print(f"!! 题目扫描：{len(severe)} 条判据整条白送（关键词 100% 或硬闸全在题面）："
              f"{', '.join(severe)}——全卷 {fl['n_flagged']}/{fl['n_cases']} 条有词来自题面，"
              f"逐条见 eval/fixture_scan.py\n")
    elif fl["n_flagged"]:
        print(f"题目扫描：{fl['n_flagged']}/{fl['n_cases']} 条有词来自题面"
              f"（{fl['n_words_leaked']}/{fl['n_words']} 词 = {fl['word_leak_ratio']:.1%}；"
              f"硬闸 {fl['n_required_leaked']}/{fl['n_required']} 词）——"
              f"没有整条白送的用例，逐条见 eval/fixture_scan.py\n")
    else:
        print(f"题目扫描 {fl['n_cases']} 条：没有关键词来自题面\n")

    # G6 闸（2026-12-01 补）：体检红灯就不许跑。
    #
    # 原来只打一行 "!!" 然后照跑满一轮，报告照出、数字照印——「这轮数据干不干净」
    # 退化成了打印层的装饰。实测后果：eval/data_health.json 从 2026-11-30 11:16
    # 起就是 status=fail（矩阵四种形态 B 类不一致、stg_devices 缺 equip_no 映射），
    # 而它没拦下任何一次评测；报告 meta 里那行 !! 也没人看。
    # 判据和缺轴拒跑（G4）同一个立场：一份"数据没验过"的报告比没有报告更误导。
    #
    # 逃生口 --allow-unhealthy-data 只放行"跑"，不放行"声称数据干净"：
    # 放行会写进 meta.data_health.overridden，报告里带着它一起走。
    if dh["status"] != "ok":
        if "--allow-unhealthy-data" not in sys.argv[1:]:
            print(f"!! 拒跑：数据健康 {dh['status']}"
                  + (f"，问题：{'; '.join(dh['issues'][:3])}" if dh["issues"] else "")
                  + (f"，时效 {age}" if dh.get("stale_minutes") is not None else ""))
            print("   先跑 python -X utf8 scripts/data_health.py 让证据是新的。")
            print("   明知数据有问题仍要跑（例如只调判据）：加 --allow-unhealthy-data，"
                  "该轮报告不得声称「数据是干净的」。")
            return 2
        meta["data_health"]["overridden"] = True
        print("!! 已用 --allow-unhealthy-data 放行：本轮报告不得声称「数据是干净的」\n")

    # G4：四轴齐全才允许声称"这份报告能和别的报告横比"。
    # 加轴是一次性动作，校验才是让它不再退化的东西：下次再引入一个 data/ 之外的
    # 新输入（prompt 模板、外部知识库快照），四轴照样齐、照样声称可比，
    # 而数字已经不可横比了。缺轴就别落盘——一份孤证报告比没有报告更误导。
    missing_axes = _missing_axes(meta)
    if missing_axes:
        print(f"!! 报告缺轴：{', '.join(missing_axes)}")
        print("   缺轴的报告不落盘：这一轮数字没法证明和任何旧报告可比，跑完也是孤证。")
        print("   先补 app/meta.py 的那根轴，再跑。")
        return 2

    # 建单类共享 mock QMS 的外部状态（同一张 work_orders 表）：并发跑会让
    # 这些用例的建单结果彼此交叉，幂等判定不可信。多轮类也必须串行，但原因
    # 不同：它们要共用 checkpointer（见 one()），而 checkpointer 是进程内
    # 单例、只有一条连接，并发写会直接报 "another command is already in
    # progress"。W1 同时命中两类——它是一条"建单 + 再建一次应去重"的多轮用例。
    #
    # 起点隔离：这句原来是「表本身在每个全量开始前由 mock_qms/reset.py 清空」，
    # 而全文件没有任何调用——写了等于没写。2026-12-02 两轮全量各留两张单，
    # 中间只能手工清，忘了清 I9 就回到「有单」分支。现在改成真的执行（见
    # _reset_orders_preflight）。放在三道 preflight 之后：先确认这棵树能被评，
    # 再动数据——反过来会出现"库已经删了，才发现缺轴/异版"。
    if "--keep-orders" in sys.argv[1:]:
        print("!! --keep-orders：本轮不清 work_orders。I9 会走「有单」分支，"
              "W1 的 deduped 可能来自上一轮残留——\n"
              "   这一轮的数字不能拿去和干净起点的轮次横比。\n")
    else:
        _ok, _msg = _reset_orders_preflight()
        print(("[ok] " if _ok else "!! ") + _msg)
        if not _ok:
            print("   清不干净就没有确定的起点：残留单会让 W1 直接 dedup、"
                  "让 I9 走有单分支，\n"
                  "   报告上的绿不是这棵树做出来的。先手动跑 "
                  "python -X utf8 mock_qms/reset.py 看它报什么。")
            return 2
    serial = [t for t in targets if t["type"] == "建单" or t.get("turns")]
    parallel = [t for t in targets if not (t["type"] == "建单" or t.get("turns"))]

    # 并发必须关掉 checkpointer：它是进程内单例、只有一条 psycopg 连接
    use_ckpt = (workers == 1)
    lock = threading.Lock()
    got = {}

    def one(traj):
        # D-31：这条用例花了多少。只在单 worker 下按条归属——`llm` 里的累加器是
        # 进程级共享的，并发时"本条前后做差"里会混进别人的调用（跑得越快的条越脏）。
        # 并发下记 None，并让 meta.usage 明确写 `per_case=False`：一个缺席的数
        # 必须能从报告里读出来是"没测"，而不是"测了等于 0"。
        usage_before = _llm.usage_snapshot() if workers == 1 else None

        def _with_usage(r):
            if usage_before is None:
                r["usage"] = None
            else:
                after = _llm.usage_snapshot()
                r["usage"] = {k: after[k] - usage_before[k] for k in after}
            return r

        # 429 是中转站限流，不是模型的问题，直接判失败会把"跑法"记成"能力"。
        # I2/T2 就被这样冤枉过一次：同一份代码，串行补跑就对了。
        # 只重试这一类错误、且只重试一次——超时、JSON 错该判就判，
        # 无上限重试会让"平均耗时"这个数变成假的。
        for attempt in (0, 1):
            try:
                turns = traj.get("turns")
                if turns:
                    # 多轮必须共用 checkpointer：use_checkpoint=False 时 build_graph
                    # 每轮都新建一张图，上一轮的 messages / device_ids 全丢，
                    # 第 2 轮等于从零开始——那样"多轮用例"实际测的还是单轮，
                    # 而这正是它要防的那个假绿灯。
                    tid = f"eval-{traj['id']}-{int(time.time() * 1000)}"
                    # 开着轨迹跑：评测不落轨迹就等于放弃"这次慢在哪一步、
                    # 缓存命没命中"的全部证据。runs/ 每条用例多一个 jsonl，
                    # 26 条的量可以接受；trace.write 本身有 try/except 隔离，
                    # 写失败不会影响主流程。
                    state = None
                    for t in turns:
                        state = run(t, thread_id=tid, trace_run=True,
                                    use_checkpoint=True)
                else:
                    state = run(traj["input"], trace_run=True, use_checkpoint=use_ckpt)
                return traj, state, _with_usage(judge(traj, state))
            except Exception as exc:
                name, msg = type(exc).__name__, str(exc)
                is_429 = "RateLimitError" in name or "429" in msg
                if attempt == 0 and is_429:
                    time.sleep(_retry_after(msg))
                    continue
                return traj, None, _with_usage({
                    "id": traj["id"], "type": traj["type"], "semantic_ok": False,
                    # 跑挂了是评测机器的问题，不是模型答错：三态记 unscored，
                    # 不进通过率分母。原来给 False 等于把超时/429 算成模型不会做。
                    "verdict": "unscored", "unscored_reason": "env",
                    "intent_ok": True, "ask_ok": True, "deduped_env": "",
                    "reasons": [f"运行异常:{name}: {msg}"],
                    # 运行异常归 env，不归 model：超时、连不上、429 重试耗尽
                    # 都是评测环境的问题，判据不知道模型本来会不会做对。
                    # 这和 deduped_env 是同一个立场。
                    "failure": [{"code": "run_error", "owner": "env",
                                 "basis": {"case": name},
                                 "hint": f"运行异常:{name}: {msg}"}],
                    "tools": [], "steps_detail": [], "steps": 0,
                    "tool_rate": None, "gb_rate": None, "gb_unknown": 0,
                    "tool_na": False, "gb_na": False,
                    # 跑挂了就没有过程/结论可判，三个覆盖率一律记 None（不知道），
                    # 不是 0——0 会把它算成"工具没调对、关键词一个都没中"，
                    # 拖低平均值，而这条本来就是 env 失败、不该参与模型能力统计。
                    "kw_rate": None, "kw_na": False,
                    # 跑挂了也要给这两个字段：报告行的形状要一致，
                    # 否则下游按 key 取值时会分不出"没标"和"没这一项"。
                    "unknown_expect": list(traj.get("expect_unknown") or []),
                    "review_flags": [],
                    # 跑挂了同样没判过结论，记 False 而不是靠缺省值 True。
                    "conclusion_judged": False, "hard_fail": [], "forbid_regex": [],
                    "steps_ok": False, "blocked": [], "misquoted": [],
                    "trace_ok": False, "fc_fail": True,
                    "cite_stats": {}, "round_ok": False, "round_detail": "",
                    # 跑挂的条目也带这个键（D-93）：汇总那一行只认它，
                    # 缺键与"判出 0 条"长得一样，行形状不齐就会出现
                    # "有的轮次那行是空的、有的是 0"这种解释不了的现象。
                    "unsourced_bare": 0,
                    "turns": len(traj.get("turns") or []),
                    "final_head": "",
                })

    # 判据输入快照的目录名。在 record 定义之前算好：record 是并在 enable 里被
    # 并发调用的，若在它内部现算时间，跨分钟就会把一个 run 劈成两个目录。
    run_stamp = time.strftime("%Y%m%d_%H%M")
    replay_failed = []
    # 落盘失败的第二条通道：history.jsonl（每次评测的结论正文逐次追加）。
    # 和快照分开记，补救方式不同：快照缺了不能离线重判，历史缺了就翻不回「这次为什么对」。
    history_failed = []

    def record(traj, state, r):
        with lock:
            got[traj["id"]] = r
            # ── 判据输入快照（2026-12-01，DOC-102）─────────────────────────
            # 为什么存：判据一改，原来的做法是把 27 条模型调用整个重跑一遍
            # （约 3 小时，只能等谷时）。而 judge() 只读 (traj, state)、不查库，
            # 把这两个入参存下来，改判据就只需要重判，不需要重跑。
            # 存什么：reference.STATE_KEYS（judge 真正读到的 16 个字段），
            # 不是全量 state——图内部状态进去只会让体积涨十倍，而判据不读它。
            # 代价：每轮 27 份、约 1–2 MB。eval/replays/ 不入库，只留本地。
            # 失败怎么办：不静默吞。计数后写进 meta 并在收尾报警——
            # "以为存了其实没存"比"不存"更糟，那是假绿的一种。
            if state is not None:
                try:
                    from eval.reference import fingerprint as _fp, snapshot as _snap
                    rdir = ROOT / "eval" / "replays" / (
                        run_stamp + ("_only" if only else ""))
                    rdir.mkdir(parents=True, exist_ok=True)
                    (rdir / f"{traj['id']}.json").write_text(json.dumps({
                        "id": traj["id"],
                        "traj_fp": _fp(traj),
                        "verdict_at": bool(r.get("semantic_ok")),
                        "code_hash": meta.get("code_hash"),
                        "cases_hash": meta.get("cases_hash"),
                        "model": meta.get("model"),
                        "traj": traj,
                        "state": _snap(state),
                    }, ensure_ascii=False, default=str), encoding="utf-8")
                except Exception as exc:
                    replay_failed.append(f"{traj['id']}:{type(exc).__name__}")
            # 逐次追加落盘：report_eval.json 只保留最后一次，会覆盖历史，
            # 诊断"同一输入为什么这次对那次错"必须有每一次的结论正文。
            try:
                if state is None:
                    return
                rec = {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "commit": meta["commit"],
                    "model": meta["model"],
                    "id": traj["id"],
                    "semantic_ok": r["semantic_ok"],
                    "conclusion_judged": r.get("conclusion_judged", True),
                    "kw_rate": r["kw_rate"],
                    "req_miss": r.get("req_miss", []),
                    "steps": r["steps"],
                    "tools": r["tools"],
                    "reasons": r["reasons"],
                    "failure": r.get("failure") or [],
                    "cite_stats": r.get("cite_stats") or {},
                    "final": state.get("final", "") or "",
                    # 证据全文一起落盘：否则改了校验规则想复盘"当时为什么被判未溯源"，
                    # 手里只有结论、没有它引的那些数据，只能整份评测重跑一遍（25 条约 50 万 token）。
                    # 带上 evidence 之后，任何一次历史评测都能离线重算判定。
                    "evidence": [
                        e.get("result") if isinstance(e.get("result"), str)
                        else json.dumps(e.get("result"), ensure_ascii=False, default=str)
                        for e in (state.get("evidence") or [])
                    ],
                }
                with (ROOT / "eval" / "history.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                # 通过的用例顺手存一份参考解。以后改判据时，这些"已知的好答案"
                # 会被重新判一遍——如果它们红了，问题在判据不在模型。
                # 依据：Anthropic《Demystifying evals》Step 2 的 reference solution。
                # 前提是"结论真被判过"：没设结论判据的用例本来就判不出好坏，
                # 存下来只会让"未判定"混进已知好答案，参考解的可信度就没了。
                #
                # **2026-12-01 起默认不写，必须显式 --save-reference。** 原因是一次实测事故：
                # 为了修 I8 跑了 `--only I8 --n 3`，这条路径顺手改写了
                # eval/reference/I8.json（saved_at 00:26:24），于是"26 份 6bd1e4d 旧录
                # + 1 份新录"混成一套；而 verify 只比 traj_fp 与 STATE_KEYS 形状，
                # 照样报 27/0/0/0——**校验通过，但这一套已经不是同一批快照了**。
                # 根子在于：测量工具不该在测量过程中改它自己用来校准的那把尺子。
                # 现在只有显式要求才写，且开场就打印本轮落不落盘（沉默不当默认）。
                if save_ref and r.get("semantic_ok") and r.get("conclusion_judged"):
                    from eval import reference as _ref
                    _ref.save_reference(traj, state, meta)
            except Exception as exc:
                # 落盘失败不中断评测，但必须留痕。原来这里是 `pass`：跑完 history.jsonl
                # 少了这一轮，屏幕上一切正常、退出码 0——「以为存了其实没存」就是假绿。
                history_failed.append(f"{traj['id']}:{type(exc).__name__}")

    t0 = time.time()
    if parallel:
        print(f"[并发批] {len(parallel)} 条，workers={workers}")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(one, t) for t in parallel]
            for f in as_completed(futs):
                record(*f.result())
    if serial:
        print(f"[串行批] {len(serial)} 条（建单类共享外部状态 / 多轮类共用 checkpointer）")
        for t in serial:
            record(*one(t))
    elapsed = time.time() - t0

    results = [got[t["id"]] for t in targets if t["id"] in got]

    for r in results:
        flag = "OK" if r["semantic_ok"] else "FAIL"
        # D-31：每条用例的失败归属（模型/用例/机器，混合记 mixed）。只算一次，
        # 汇总与明细用同一个函数——两处各算一遍迟早对不上。
        r["fail_owner"] = case_bucket(r)
        print(f"[{r['id']}] {flag} 步数{r['steps']} 工具{len(r['tools'])}")
        if not r["semantic_ok"]:
            print(f"     原因: {'; '.join(r['reasons'])}")
            codes = [f["code"] for f in (r.get("failure") or [])]
            if codes:
                print(f"     归因: {', '.join(codes)}")

    n = len(results)
    ok = sum(1 for r in results if r["semantic_ok"])
    fc = sum(1 for r in results if r["fc_fail"])
    blocked_n = sum(1 for r in results if r["blocked"])
    # D-9：blocked 这一个 list 装了三种原因——未溯源 / 引用滑出可见窗口 /
    # 返回体被压缩没字段。原来汇总只印一行「有未溯源数字」，后两类一旦非 0
    # 就会被读成"模型编数字"，归因错人。按 cite_stats 里已有的三个计数，
    # 分别数"有几条用例发生过"。
    blk_unsourced = sum(1 for r in results
                        if (r.get("cite_stats") or {}).get("unsourced"))
    blk_oob = sum(1 for r in results
                  if (r.get("cite_stats") or {}).get("cite_oob"))
    blk_cut = sum(1 for r in results
                  if (r.get("cite_stats") or {}).get("cite_cut"))
    # 第四类：整条 claim 连 ref 字段都没有（连 null 都没写）。
    # 它不进 blocked（那条路是"标灰放行"），而是走 cite_fail 判失败，
    # 所以这里数的是"有几条用例踩过这个失败码"，用来回答"契约写了，
    # 模型到底遵守没有"——这一行是 ref_absent 这个 key 的唯一读方。
    blk_absent = sum(1 for r in results
                     if (r.get("cite_stats") or {}).get("ref_absent"))
    # 有 misquoted、但那条是"整理答案的模型调用失败"的，不算引用写错：
    # 之前这条兜底输出的是纯文本，于是被判 json_bad，报告上就成了
    # "结论未按 claims 契约输出"——把中转站超时报成模型违规，归因错人。
    # 现在单独一类，两行分开计数，谁出问题一眼看得出。
    svc_n = sum(1 for r in results
                if (r.get("cite_stats") or {}).get("svc_fail"))
    misquote_n = sum(1 for r in results
                     if r.get("misquoted") and not (r.get("cite_stats") or {}).get("svc_fail"))
    trace_ok_n = sum(1 for r in results if r.get("trace_ok"))
    # blocked 为空不等于溯源干净：没标角标、但"全证据池里恰好有这个数"也算放行，
    # 这类值占了大多数。真正该看的是明确出处率 = cited_ok / qty。
    cite_hit = sum((r.get("cite_stats") or {}).get("cited_ok", 0) for r in results)
    cite_qty = sum((r.get("cite_stats") or {}).get("qty", 0) for r in results)
    cite_derived = sum((r.get("cite_stats") or {}).get("derived_ok", 0) for r in results)
    cite_cover = cite_hit + cite_derived
    cite_rate = (cite_hit / cite_qty) if cite_qty else 0.0
    cover_rate = (cite_cover / cite_qty) if cite_qty else 0.0
    # 引文型 claim（knowledge）：模型抄的那句原文，回原文核对的结果。
    # 单独一行、不和"明确出处率"混：那一行的分母是"带数字的事实"，
    # 而 knowledge 的结论多数压根没有数字——混在一起会让两条路径都读不准。
    quote_ok = sum((r.get("cite_stats") or {}).get("quote_ok", 0) for r in results)
    quote_bad = sum((r.get("cite_stats") or {}).get("quote_bad", 0) for r in results)
    # 证据超长被压缩、字段没送进去：这类引用无法核验，但不是模型写错。
    # 单独计数，否则它会躲在"引用写错"里，把证据问题报成模型问题。
    cite_cut = sum((r.get("cite_stats") or {}).get("cite_cut", 0) for r in results)
    # D-26：出处率的成色三分。三者之和 = 全库 path_ok。
    # 不拆的时候"明确出处率 96.5%"是一个数，说不清有多少是逐字抄对、
    # 多少是靠 1% 容差糊过去的——后者该复核。
    p_exact = sum((r.get("cite_stats") or {}).get("path_exact", 0) for r in results)
    p_near = sum((r.get("cite_stats") or {}).get("path_near", 0) for r in results)
    p_other = sum((r.get("cite_stats") or {}).get("path_other", 0) for r in results)
    # 区间 claim（`6%~11%`）的两种结局必须分开报：
    #   range_ok   两端都在 ref 指向的那段原文里，引用成立
    #   range_bad  撑不住——ref 指着数值字段，或某个端点不在原文里
    # 只报成立数会让人以为"区间没问题"；只报失败数又看不出模型到底用没用区间。
    range_ok = sum((r.get("cite_stats") or {}).get("range_ok", 0) for r in results)
    range_bad = sum((r.get("cite_stats") or {}).get("range_bad", 0) for r in results)
    # 结论 JSON 里值内裸引号被自动修好才解析成功的条数。
    # 这个必须看得见：修复是静默的，不单独计数就等于"模型越不守契约越没人知道"。
    json_fixed = sum(1 for r in results
                     if (r.get("cite_stats") or {}).get("json_fixed"))
    # 判据入口自己解析不出来的条数（G1）。非零就是判据坏了，不是模型没写结论——
    # 这两件事在旧报表上长得一模一样（都是 json_bad/qty=0）。
    parse_fail_cases = sum(1 for r in results
                           if (r.get("cite_stats") or {}).get("json_parse_fail"))
    # 终态词被豁免的次数（G2）：引号内 = 复述禁令，逐字在证据 = 转述系统原话。
    # 豁免必须是可见的，否则"少判了几次"和"根本没写"分不开。
    term_quote = sum((r.get("terminal_exempt") or {}).get("quote", 0) for r in results)
    term_verb = sum((r.get("terminal_exempt") or {}).get("verbatim", 0) for r in results)
    steps_bad = sum(1 for r in results if not r["steps_ok"])
    # 被预算掐断的条数。这个值非零就说明"12 步上限"在替模型做判断，
    # 那几条的结论是半成品。以前它们混在步数里、和正常收工长得一样，
    # 既看不见次数，也拿不到归因。
    budget_n = sum(1 for r in results
                   if r.get("stop_reason") == STOP_BUDGET_EXHAUSTED)
    # 正常收工（模型自己判断够了）的条数，和上面那个数成对出现：
    # 只看一个数分不出"没发生过预算耗尽"和"根本没统计"。
    enough_n = sum(1 for r in results if r.get("stop_reason") == "enough")
    # 被 check 拦下、回环一次才通过的条数。0 有两种可能：
    # 模型本来就没写错，或者 check 根本没生效——后者看 misquote_n 和
    # "区间引用"那一行是否都为 0 也判断不出来，只能靠 at_check 的实测样本区分。
    check_n = sum(1 for r in results if r.get("check_rounds"))
    # 结论里写了数字、claims 却给空数组的条数。
    # 它不是"引用写错"，是"压根没有可核验的对象"——qty 会是 0，两行汇总都看不见它。
    # 必须单独一行，否则这种通过方式是隐形的。
    # 读的是 `judge()` 落下的 `unsourced_bare`（判据用的那份），不是回头再取
    # `cite_stats.bare_conclusion`——同一件事两把取数，改一个键就静默变 0（D-93）。
    bare_n = bare_cases(results)

    # D-31：失败条目的三类归属。恒等式 `模型+用例+机器+分不清 == 失败条目总数`
    # 由单测钉住（tests/test_failure_owner_buckets.py）；这里现算，不抄常量。
    owners = owner_buckets(results)
    owner_items_n = sum(owners.values())
    by_case_owner = {}
    for r in results:
        key = r.get("fail_owner") or ""
        if key:
            by_case_owner[key] = by_case_owner.get(key, 0) + 1

    print("\n" + "=" * 60)
    # 三态：判不出的（env / case / scorer / uncertain）不进分母。
    # 口径必须印在数字旁边——否则读的人会拿 ok/n 自己算一遍，算出一个被环境故障拖低的数。
    unscored_n = sum(1 for r in results if r.get("verdict") == "unscored")
    scored_n = n - unscored_n
    print(f"语义正确率    {ok}/{scored_n} = {(ok / scored_n if scored_n else 0):.1%}"
          "   （只看结论对不对，不溯源）")
    # 单轮 ≠ 稳定（D-38，2026-12-02）。这一行必须印在分数旁边：
    # 一份跑到 27/27 的报告，如果读的人不知道它只跑了一次，就会把它
    # 当成"稳定全绿"。Anthropic《Demystifying evals for AI agents》：
    # "Because model outputs vary between runs, we run multiple trials"；
    # 单次 75% 的任务跑 3 次全过只有 0.75³ ≈ 42%。真要稳定率就得跑
    # `eval/trials.py --n=N`（它刻意禁止 `--only` 配 `--n>1`：缩小用例集
    # 再乘轮次，算出来的不是稳定率）。
    print("轮次口径      本轮 1 轮 = pass@1，不是 pass^k"
          "   （稳定率要 eval/trials.py --n=N 跑全集；单轮数字不代表每次都能这样）")
    if unscored_n:
        print(f"判不出        {unscored_n}/{n} 条不进分母"
              "   （环境/用例/判据坏了，不是模型没做到）")
    # 分母为 0 时不许打成 "0/0" 或 "0 成 / 0 败"。
    # 那不是"全部合格"，是"根本没有样本"——两个数字长得一样，读的人只会记住后者。
    # 指标为 0 时先怀疑分母，这是假绿灯清单的第一条。
    if cite_qty:
        print(f"明确出处率    {cite_hit}/{cite_qty} = {cite_rate:.1%}   （数字带 ref 且指到字段的比例）")
        # 判据用的是"可核验"口径（ref 指到 或 算式算对），这里必须并排印出来。
        # 两个数不一样不是错，是两件事：一个问"指没指到出处"，一个问"能不能核出来"。
        # 只印前者、判据用后者，读报告的人会对不上账。
        print(f"可核验率      {cite_cover}/{cite_qty} = {cover_rate:.1%}   "
              f"（指到字段 {cite_hit} + 算式算对 {cite_derived}；判据用的是这个）")
    else:
        print("明确出处率    未运行   （本次结论没有可核对的数字；0/0 不是满分，是没有样本）")
    quote_n = quote_ok + quote_bad
    if quote_n:
        print(f"引文核对      {quote_ok} 成 / {quote_bad} 败   （模型抄的原文能否在片段里逐字找到）")
    else:
        print("引文核对      未运行   （本次没有「抄原文」的引用；0/0 不代表合格）")
    print(f"结论空 claims {bare_n}/{n}   （结论写数字但不给 claims，等于把内容挪到检查外）")
    # D-31：失败归因。行里必须同时印"合计"——只印三类时，读的人无法自己验
    # "三类加起来等于总数"，而这句话正是这条指标的意义所在。
    if owner_items_n:
        print(f"失败归属      {BUCKET_LABELS['model']} {owners['model']} / "
              f"{BUCKET_LABELS['case']} {owners['case']} / "
              f"{BUCKET_LABELS['machine']} {owners['machine']} / "
              f"{BUCKET_LABELS['unknown']} {owners['unknown']}"
              f"   （失败条目合计 {owner_items_n}，按条不按用例）")
        if owners["unknown"]:
            print("              └ 「分不清」= 判据自述的 uncertain，不是漏统计；"
                  "三类之和等于总数只在这档为 0 时成立")
    else:
        print("失败归属      无失败条目   （0/0 不是满分之外的含义，是确实没有判死的条目）")
    # 这两行原来按 n 平均，没设期望的用例按 1.0 计入：27 条里 4 条没设
    # expect_tools、12 条没设 expect_group_by，分母里掺了没设过条件的人。
    # 现在与 kw 同构——只对设了条件的求平均，且把「几条有判据」印在同一行。
    tool_n = sum(1 for r in results if r.get("tool_rate") is not None)
    tool_sum = sum(r["tool_rate"] for r in results if r.get("tool_rate") is not None)
    # D-37 的两个数：点了名「路径级」的用例有几条、其中真没走的有几条。
    # 分母跟 tool_n 一样的道理——27 条里只有 8 条点了名，不能按 n 印成 0/27。
    soft_cases_n = sum(1 for t in targets if t.get("expect_tools_soft"))
    tool_soft_miss_n = sum(1 for r in results if r.get("tool_soft_miss"))
    # 证据种类口径（DOC-172）的四个数。判了几条 / 真缺几条 / 认不出几次 /
    # 有几条是回放派生（不是用例声明的）——最后一个数不为 0 就是在提醒读者：
    # 这批里的"期望"有一部分是反推来的。
    ev_judged_n = sum(1 for t in targets if t.get("expect_evidence") is not None)
    ev_missing_n = sum(1 for r in results if r.get("evidence_missing"))
    ev_unknown_sum = sum(r.get("evidence_unknown") or 0 for r in results)
    ev_derived_n = sum(1 for r in results
                       if r.get("evidence_source") == "derived_from_tools")
    gb_n = sum(1 for r in results if r.get("gb_rate") is not None)
    gb_sum = sum(r["gb_rate"] for r in results if r.get("gb_rate") is not None)
    print(f"工具命中率    {_avg_part(tool_sum, tool_n, n, '设了期望工具')}")
    if soft_cases_n:
        print(f"路径级绕行    {tool_soft_miss_n}/{soft_cases_n} 条"
              "   （缺的是'最自然那条路'，结论与终态都对就不判死）")
    # 证据种类（DOC-172）：这一行的分母是"声明了 expect_evidence 的条数"，
    # 不是 n。回放冻结的旧用例没有这个字段，它们的期望是按旧词表反推的——
    # 那个数单独印出来，免得"派生期望"混进"用例声明的期望"里读成同一件事。
    if ev_judged_n:
        _ev_note = (f"；其中 {ev_derived_n} 条期望由旧词表反推" if ev_derived_n
                    else "")
        print(f"证据种类      {ev_missing_n}/{ev_judged_n} 条缺证据"
              f"   （判'拿到哪类证据'、不判'调了哪个工具'；"
              f"认不出 {ev_unknown_sum} 次，只留痕不改判{_ev_note}）")
    print(f"维度覆盖率    {_avg_part(gb_sum, gb_n, n, '设了期望维度')}")
    # C-1：上面两行给的是"判过的那些里平均多少"，读起来仍可能被当成"27 条全中"。
    # 这三行把四档摊开——满分 / 部分 / 全缺 / 未判，分母永远是总条数。
    # 未判 = 用例没设期望（不是判了没判出来），它必须单独可见，不许折进分母或分子。
    _cov = _coverage_all(results)
    for _key, _label in (("tool_rate", "工具四档"), ("gb_rate", "维度四档"),
                         ("kw_rate", "关键词四档")):
        print(_coverage_line(_label, _cov[_key]))
    # 两条轴（DOC-171）：回归轴问"还能不能做到"，能力轴问"能做得多好"。
    # 两轴**不合成一个数**——一手文档要求 capability / regression 分开报，
    # 相加出来的"综合分"会让"编个工单号"和"结论落点偏"等值。
    _axes_s = _axes.summary(results)
    for _ln in _axes.render_lines(_axes_s):
        print(_ln)
    # 关键词覆盖 ≠ 整条通过。语义正确率（上面第一行）才是"整条判通过"的比例；
    # 这一行只回答"设了关键词的那些用例，结论里的关键点中了几成"。
    # 分母只算设了关键词的条数——原来按 n 平均，等于把 4 条没设关键词的
    # 默认 1.0 也算进去，凭空抬高了这个数。
    kw_n = sum(1 for r in results if r.get("kw_rate") is not None)
    kw_sum = sum(r["kw_rate"] for r in results if r.get("kw_rate") is not None)
    kw_na_n = n - kw_n
    kw_part = f"{kw_sum / kw_n:.3f}（{kw_n} 条有设关键词" if kw_n else "不适用（0 条设关键词"
    kw_part += f"，{kw_na_n} 条未设、不计入）" if kw_na_n else "）"
    print(f"关键词覆盖    {kw_part}   （只管设了关键词的结论，不等于答得好）")
    # 结构事实 vs 结论（DOC-114）：只标不判，所以它印在这里、不参与上面任何率。
    # 分母只算设了 expect_unknown 的条目——27 条里现在只有 I3 一条。
    # 没有适用条目时印「不适用」而不是「0/0」，否则读的人会当成"全部干净"。
    unk_rows = [r for r in results if r.get("unknown_expect")]
    rv_rows = [r for r in results if r.get("review_flags")]
    if unk_rows:
        print(f"查无却给根因    {len(rv_rows)}/{len(unk_rows)}   "
              "（只标不判：结构事实是「查无」，结论却写了缺陷/处置——"
              "不进分母，请人工看一眼报告里的 review_flags）")
    else:
        print("查无却给根因    不适用   （本轮没有设 expect_unknown 的用例）")
    print(f"步数越界      {steps_bad}/{n}   （按用例期望区间判）")
    print(f"预算耗尽      {budget_n}/{n}   （还想查但额度已尽，这几条结论是半成品）")
    print(f"判断够了收工  {enough_n}/{n}   （模型自己判断证据够了，正常结束）")
    print(f"引用自查回环  {check_n}/{n}   （被 check 拦下、把原因回喂后重出才通过的条数）")
    # 意图判错只算"模型真判错"。降级兜底出来的 intent 不是它判的，
    # 混进来会把中转站的抖动算成模型的能力，而且虚高得毫无痕迹。
    intent_bad = sum(1 for r in results
                     if r.get("intent_ok") is False and not r.get("fallback"))
    print(f"意图判错      {intent_bad}/{n}   （只算模型真判错，降级兜底的不计入）")

    # 环境干扰分两类：① 调用直接失败（run_error / svc_fail）
    #                 ② understand 降级兜底（fallback）
    # 两类都不该进"模型能力"的分母——一个是没跑起来，一个是没判成。
    # 这条统计存在的理由：2026-11-19 那轮 26 条里 15 条被干扰，
    # 报出来的 34.6% 只是把中转站抖动平均到了模型头上。
    def _env_hit(r):
        return bool(r.get("fallback")) or any(
            f.get("owner") == "env" for f in (r.get("failure") or [])
        )

    fb_n = sum(1 for r in results if r.get("fallback"))
    # QMS 不可达单列：它不是 fallback，但同样不许算成模型能力。
    # 不单列的话，"环境干扰"这行说不清到底栽在哪一层——中转站抖动和本地
    # 服务没起，修法一个是等、一个是 `reset.py`/起进程。
    qms_n = sum(1 for r in results if r.get("qms_env"))
    # 建单失败但不构成环境豁免的次数，按档分。这三档原来全被并进 env_qms
    # 或干脆不记：model 是模型自己错（设备号、参数枚举），server 是我方缺陷
    # （500 竞态、协议异常），business 是服务方业务拒绝。分开记之后，
    # "环境干扰"这行才只包含真的环境。
    qms_model_err_n = sum((r.get("qms_err_kind_n") or {}).get("model", 0) for r in results)
    qms_server_err_n = sum((r.get("qms_err_kind_n") or {}).get("server", 0) for r in results)
    qms_unknown_err_n = sum((r.get("qms_err_kind_n") or {}).get("unknown", 0) for r in results)
    env_n = sum(1 for r in results if _env_hit(r))
    clean_rows = [r for r in results if not _env_hit(r)]
    clean_n = len(clean_rows)
    # 第三类环境外干扰：结论根本没被判过（用例没设能判结论的判据）。
    # 它既不该进分子（没验过就不算对），也不该进分母（没样本就没有率）——
    # 原来这两条都算了，等于每有一条这种用例就白送一个通过。
    judged_rows = [r for r in clean_rows if r.get("conclusion_judged", True)]
    unjudged_n = clean_n - len(judged_rows)
    clean_ok = sum(1 for r in judged_rows if r.get("semantic_ok"))
    print(f"环境干扰      {env_n}/{n}   "
          f"（{fb_n} 条意图判断降级兜底 + {env_n - fb_n} 条调用直接失败）")
    print(f"建单工具不可达  {qms_n}/{n}   "
          f"（mock QMS 没起才算，起着的条目不进这个数；被它冤枉的记 failure.env_qms）")
    if unjudged_n:
        print(f"结论未判定    {unjudged_n}/{n}   "
              f"（这些用例没设能判结论的判据：既不算过，也不算败，已从正确率分母剔除）")
    if clean_n:
        print(f"剔除后正确率  {clean_ok}/{len(judged_rows)} = "
              f"{(clean_ok / len(judged_rows) if judged_rows else 0):.1%}   "
              f"（只算跑成的那些，被干扰的不算它的能力）")
    else:
        print("剔除后正确率  不适用（全部用例都被环境干扰，这一轮无效）")
    # 踩红线的条目单列。和"答偏"混在同一堆原因里时，读报告的人会去调 prompt
    # 优化措辞；而 hard fail 真正该做的是收紧动作边界或改写用例期望。
    # 这就是 skill-up 里 failure 优先于 success 的实际用途——不是省时间，是分清病种。
    hard_rows = [r for r in results if r.get("hard_fail")]
    if hard_rows:
        codes = {}
        for r in hard_rows:
            for c in r["hard_fail"]:
                codes[c] = codes.get(c, 0) + 1
        detail = "、".join(f"{k}×{v}" for k, v in sorted(codes.items()))
        print(f"红线失败      {len(hard_rows)}/{n}   （越界而非答偏：{detail}）")
    else:
        print("红线失败      0    （本轮没有命中禁令 / 终态声明 / 越界调用 / 落点缺失）")
    # 这两行是 G1/G2 的自证：第一行非零说明判据入口坏了，第二行非零说明
    # 终态词的判据放过了几次——两行都只有在自己出事的时候才会亮，
    # 所以必须常驻，不能等出事了再临时算。
    print(f"判据解析失败  {parse_fail_cases}/{n}   "
          f"（有内容但解不出 claims：判据入口坏了，不是模型没写结论）")
    print(f"终态词豁免    {term_quote} 条引号内 / {term_verb} 条逐字在证据   "
          f"（判为复述，没算违规）")
    # 规则层的好坏必须成三行看，只报"命中几条"等于没报：
    #   命中  = 规则接管了多少条
    #   救人  = 模型本来会判错（model_intent ≠ 期望），规则把它纠对了
    #   误伤  = 规则自己也判错（最终 intent ≠ 期望）——代价最贵，因为它绕过了模型的判据
    # model_intent 为空（跑挂/没给）的条数不进"救人"分母，否则会被当成"模型判错"。
    rule_hit = [r for r in results if (r.get("route_by") or "").startswith("rule:")]
    rule_saved = [r for r in rule_hit
                  if r.get("expect_intent") and r.get("model_intent")
                  and r["model_intent"] != r["expect_intent"]
                  and r.get("intent") == r["expect_intent"]]
    rule_harm = [r for r in rule_hit
                 if r.get("expect_intent") and r.get("intent") != r["expect_intent"]]
    print(f"规则命中      {len(rule_hit)}/{n}   （规则接管的条数；命中多不等于规则有效，看下面两行）")
    print(f"规则救人      {len(rule_saved)} 条   （模型本来会判错、规则纠正了）")
    print(f"规则误伤      {len(rule_harm)} 条   （规则自己判错，比模型判错更贵）")
    # 单看"命中 8"最容易的误读是"规则有效"。把三个数压成一个净收益，
    # 让"8 条命中但 0 救 0 伤"这个事实在报表上自己浮出来——
    # 这不是说规则没用，只是这批用例没覆盖到模型会判错的场景，测不出收益。
    net = len(rule_saved) - len(rule_harm)
    if net == 0:
        print(f"规则净收益    {net:+d}   （救人-误伤；为 0 = 这批没测出规则的增量价值，"
              f"不表示规则无用）")
    else:
        print(f"规则净收益    {net:+d}   （救人-误伤）")
    # 低置信 != 判错。这一行统计的是"有多少条结论是带不确定交付的"——
    # 用户会在结论里看到"按「X」理解"，或者干脆被改成追问。
    # 把它和 intent_bad 分开，才能看出模型是在诚实报不确定，还是在判错。
    conf_low = sum(1 for r in results
                   if (r.get("intent_conf") if r.get("intent_conf") is not None else 1.0) < CONF_OK)
    print(f"意图低置信    {conf_low}/{n}   （带'按X理解'或改成追问，不是判错）")
    print(f"fc 失败       {fc}/{n}")
    # 该反问却没反问：信息不全时直接作答，用户会以为它真知道了。
    # 和"意图判错"分开——意图判对了但懒得追问，是另一种毛病。
    ask_bad = sum(1 for r in results if r.get("ask_ok") is False)
    # 幂等"没验证"和"没通过"必须分开报：前者是环境没起，
    # 后者是业务真的没去重。混成一个数，修错地方都不知道。
    dedup_grey = sum(1 for r in results if r.get("deduped_env"))
    print(f"该反问未反问  {ask_bad}/{n}   （信息不全时该追问，直接作答等于假装知道）")
    print(f"幂等未验证    {dedup_grey}/{n}   （建单工具连不上，这项判不了，标灰放行）")
    # D-9：原来这一行写死「有未溯源数字」，而 blocked_n 里还含另外两类。
    # 三类分开印——归因不同，修法也不同：未溯源是模型没给出处，
    # 滑出窗口是上下文裁剪，被压缩是证据太大没送进去。
    print(f"有未溯源数字  {blk_unsourced}/{n}   （ref 写 null，标灰放行，不计失败）")
    # 和上面那行必须分开印：写 null 是模型承认"这个数没出处"，漏写字段是
    # 没按契约输出。两种都让报告不好看，但一个是诚实的空白，一个是违规，
    # 合成一行就再也看不出模型是在老实交代还是在糊弄格式。
    print(f"漏写出处字段  {blk_absent}/{n}   （连 ref 字段都没有，判引用失败，不是标灰）")
    print(f"引用滑出窗口  {blk_oob}/{n}   （引的工具在本轮视野内没返回，多为上下文裁剪）")
    print(f"证据被压缩    {blk_cut}/{n}   （返回体过大、字段没保留，无法核验）")
    # 判断不了维度的调用（D-11）：gb_rate 是 1.0 不代表每次都查成了。
    gb_unknown_n = sum(int(r.get("gb_unknown") or 0) for r in results)
    if gb_unknown_n:
        print(f"维度判断不了  {gb_unknown_n} 次   （返回体解析不出，这次按默认维度算，"
              f"gb_rate 含猜的成分）")
    # "不计失败"不等于"答得好"。这行把"判通过但有未溯源数字"的条数单列：
    # 结论可读却不可核，它出现在语义正确率的分子里，不出现在这行就会隐形。
    grey_pass = sum(1 for r in results
                    if r.get("semantic_ok") and (r.get("cite_stats") or {}).get("unsourced"))
    print(f"标灰通过      {grey_pass}/{n}   （判通过但有未溯源数字：结论可读，但核不了）")
    # 派生值：ref 为 null 但给了算式，判据重算过。
    # 和上一行成对出现——给了算式却算错的是 failure，没算式的是标灰。
    # 混在一起就分不出"模型会算"和"模型在编"，而这两者的修法完全不同。
    d_ok = sum((r.get("cite_stats") or {}).get("derived_ok", 0) for r in results)
    d_bad = sum((r.get("cite_stats") or {}).get("derived_bad", 0) for r in results)
    d_n = d_ok + d_bad
    if d_n:
        print(f"派生值重算    {d_ok} 成 / {d_bad} 败   （ref 为空但给了算式：重算对得上才算数）")
    else:
        print("派生值重算    未运行   （本次没有「ref 为空但给算式」的引用；0/0 不代表合格）")
    print(f"引用写错      {misquote_n}/{n}   （伪引用，计入失败）")
    # 第三种引用软失（D-59）。和"引用写错"分开是因为它不否决 pass：
    # ref 指数组/结构、claim 是单值，判据**核不了**，不等于模型写错。
    # 0 条也要印，否则读的人会把"没出现过"看成"没这道闸"。
    so_n = sum(int(r.get("cite_shape_off_n") or 0) for r in results)
    print(f"引用形状装不下 {so_n} 条   （ref 指数组/结构、单值 claim 无从核对；软失，不否决 pass）")
    # 第四/第五种引用形状问题（D-60 批 1），成对印。前者是趋势线（不否决），
    # 后者是硬失（判定无从唯一）。三档放在一起读，"身份写得对不对"和
    # "值对不对"才分得开。
    ir_n = sum(int(r.get("cite_index_ref_n") or 0) for r in results)
    print(f"引用用下标    {ir_n} 条   （值核对无误、身份按位置写；趋势线，不否决 pass）")
    dk_n = sum(int(r.get("ref_dup_key_n") or 0) for r in results)
    print(f"选择器不唯一  {dk_n} 条   （{{字段=值}} 命中多条记录，无法唯一定位；判失败）")
    # D-26：下面这个比上面任何一行都更能回答"出处率有多严"。
    # 逐字抄对 = 最硬；容差内 = 可能混了"差一点点的错值"，要复核；
    # 无值 = 定性/区间/多值，压根没有"值相等"这回事，别和容差混读。
    p_sum = p_exact + p_near + p_other
    if p_sum:
        print(f"引用成色      {p_exact} 逐字 / {p_near} 容差内 / {p_other} 无值")
    else:
        print("引用成色      未运行   （本轮没有走字段路径成立的 claim）")
    # L4 这一行和上面几行不是同一回事：
    # 引用那几行问「这个数字有没有出处」，这一行问「这条设备事实指不回 facts 里的那一行」。
    # 两者都可能是 0，但 0/0 的含义不同——没被核过（本轮就没有带设备事实的 claim）
    # 和核过全对，必须分开显示，否则读者会把"没查"当成"查了没事"。
    f_checked = sum(int(r.get("fact_checked") or 0) for r in results)
    f_refs = sum(int(r.get("fact_refs_n") or 0) for r in results)
    f_bad = sum(1 for r in results
                if any((c or {}).get("code") == "fact_unref"
                       for c in (r.get("failure") or [])))
    f_missing = sum(1 for r in results if r.get("fact_refs_missing"))
    if f_checked:
        print(f"设备事实回指  {f_checked - f_bad}/{f_checked} 条   "
              f"（本轮回指清单共 {f_refs} 条；核的是「结论里的设备事实指不回 facts 行」）")
    else:
        print(f"设备事实回指  未核   （本轮没有带设备档案字段的 claim；"
              f"回指清单 {f_refs} 条，0 条被结论用到）")
    if f_missing:
        print(f"回指缺失      {f_missing}/{n}   "
              f"（查了档案却没产出回指：工具侧没接上，不记在模型头上）")
    # "引用歧义"是"引用写错"的子集：同一工具按多种参数各调过、ref 又没写参数指纹，
    # 判据不知道它指哪一次。仍计入失败，单独一行是为了让读报告的人先看到"该补指纹"，
    # 而不是"模型算错了"——两种修法完全不同（改 prompt vs 改引用格式）。
    amb_n = sum((r.get("cite_stats") or {}).get("ref_ambiguous", 0) for r in results)
    print(f"引用歧义      {amb_n} 条引用   （同一工具多次调用且未写指纹，判据无法确定指哪次；已计入引用写错）")
    # 多值 claim（items）的两种结局。只报失败数会让人以为"没人用这个字段"，
    # 只报成立数又会让人以为"多值引用没问题"——两行必须一起看。
    multi_ok = sum((r.get("cite_stats") or {}).get("multi_ok", 0) for r in results)
    multi_bad = sum((r.get("cite_stats") or {}).get("multi_bad", 0) for r in results)
    multi_n = multi_ok + multi_bad
    if multi_n:
        print(f"多值引用      {multi_ok} 成 / {multi_bad} 败   （items 数组：每条「标识+数值」都要在返回里配上对）")
    else:
        print("多值引用      未运行   （本次没有 items 数组引用；0/0 不代表合格）")
    print(f"服务失败      {svc_n}/{n}   （整理答案时模型调用失败，结论是半成品，不计入引用写错）")
    print(f"证据超长截断  {cite_cut} 条引用   （返回体装不下，标灰放行，不算引用写错）")
    print(f"引号自动修复  {json_fixed}/{n}   （值内裸引号破坏 JSON，修格式后重跑全部校验）")
    range_n = range_ok + range_bad
    if range_n:
        print(f"区间引用      {range_ok} 成 / {range_bad} 败   （ref 指文本字段且两端都在原文 = 成；"
              f"ref 指数值字段 = 败）")
    else:
        print("区间引用      未运行   （本次没有区间引用；0/0 不代表合格）")
    # 多轮单独一行：这一行 0/0 说明本次没跑多轮用例，不是"多轮没问题"。
    # 和上面那些行一样，分母为 0 时必须显式看见，不能被"没跑"伪装成"全绿"。
    multi = [r for r in results if r.get("turns")]
    if multi:
        m_ok = sum(1 for r in multi if r.get("round_ok"))
        print(f"多轮引用成立  {m_ok}/{len(multi)}   （最后一轮所有 ref 在本轮可见证据里成立）")
    else:
        print("多轮引用成立  未运行   （本次没有多轮用例）")
    # 失败归因分布。不统计的话 failure 只躺在逐条明细里，看总览时仍然
    # 得一条条点开才知道"这五个红里哪几个是答偏、哪几个是引用写错"。
    # 分母按 code 累计而不是按条数：一条用例可能同时踩两个坑。
    kinds = {}
    for r in results:
        for f in (r.get("failure") or []):
            kinds[f["code"]] = kinds.get(f["code"], 0) + 1
    if kinds:
        top = sorted(kinds.items(), key=lambda kv: -kv[1])
        print(f"失败归因      {' / '.join(f'{c}×{v}' for c, v in top)}")
    else:
        print("失败归因      无   （这一轮没有失败；旧报告没有 failure 字段也会显示这行）")
    print(f"总耗时        {elapsed:.0f} s（平均 {elapsed / n:.1f} s/条）")

    # 快照落盘单独报一行。它是"改判据不重跑模型"的前提：
    # 存失败却打印成存好了，下一轮改判据时才会发现无米可炊。
    _rdir = ROOT / "eval" / "replays" / (run_stamp + ("_only" if only else ""))
    _saved = len(list(_rdir.glob("*.json"))) if _rdir.exists() else 0
    if replay_failed:
        print(f"判据快照      !! 存下 {_saved} 条、失败 {len(replay_failed)} 条"
              f"（{', '.join(replay_failed[:5])}{'…' if len(replay_failed) > 5 else ''}）")
        print("              这一轮不能整份离线重判；先看失败原因，别当它存好了")
    else:
        print(f"判据快照      {_saved} 条 → eval/replays/{_rdir.name}（可离线重判）")
    if history_failed:
        print(f"历史落盘      !! {len(history_failed)} 条没写进 eval/history.jsonl"
              f"（{', '.join(history_failed[:5])}{'…' if len(history_failed) > 5 else ''}）")
        print("              结论正文没留下：这一轮只能看汇总，翻不回逐条")

    # 报告从"一个裸数组"变成"带身份的结构体"：meta 说清这份报告在什么条件下产生，
    # summary 放聚合数，results 保留逐条明细。旧报告仍是裸数组，不要倒退着改它们。
    commit = meta["commit"] or "nogit"
    stamp = time.strftime("%Y%m%d_%H%M")
    # 三态：判不出的不进分母。unscored_n / scored_n 在上面打印通过率时已经算好。
    # **与 2026-12-01 之前的报告不可直接比**：旧报告把环境失败按 0 计进了分母。
    # 两个数都写进报告，读的人才知道分母是多少、排除了几条。
    summary = {
        "n": n,
        "scored_n": scored_n,
        "unscored_n": unscored_n,
        "semantic_ok": ok,
        "semantic_rate": round(ok / scored_n, 4) if scored_n else 0.0,
        # 与 kw_rate 同口径：只对设了期望的用例求平均，分母是 tool_n / gb_n，不是 n。
        # 把没设期望的按 1.0 掺进平均是假满分——既抬高指标，又让
        # 「这条用例根本没被工具轴/维度轴验过」从报表上消失。
        "tool_rate": (round(tool_sum / tool_n, 4) if tool_n else None),
        "tool_n": tool_n,
        "tool_na": n - tool_n,
        # D-37：路径级工具未走的那几条。它**不进**失败计数、不进分母，
        # 只回答"有多少次模型绕开了我预设的走法、结论仍然对"。
        "tool_soft_cases_n": soft_cases_n,
        "tool_soft_miss_n": tool_soft_miss_n,
        # 证据种类口径（DOC-172）。三行分开报，因为它们回答三个不同问题：
        # 判了几条（evidence_n）、有几条真缺（evidence_missing_n）、
        # 有多少次"调了但认不出拿到了什么"（evidence_unknown_n，只留痕不改判）。
        # evidence_derived_n > 0 = 这批里有回放冻结的旧用例，期望是按旧词表反推的。
        "evidence_n": ev_judged_n,
        "evidence_missing_n": ev_missing_n,
        "evidence_unknown_n": ev_unknown_sum,
        "evidence_derived_n": ev_derived_n,
        "gb_rate": (round(gb_sum / gb_n, 4) if gb_n else None),
        "gb_n": gb_n,
        "gb_na": n - gb_n,
        # C-1 / C-3：三列的"判了几条"四档（满分/部分/全缺/未判）+ 总数。
        # 存在的理由：`gb_rate=1.0` 的分母只有 15，读成"27 条全中"是口径错。
        # 这一块不与任何率相加，也不合成综合分——不同尺子不相加（C-3）。
        "coverage_3state": _coverage_all(results),
        # 两条轴的汇总（DOC-171）。回归二值 + 能力部分分，各自带分母；
        # 不与上面的率、也不与彼此相加（C-3）。
        "axes": _axes_s,
        # 关键词覆盖只在"设了关键词"的用例上求平均，分母是 kw_n 不是 n。
        # 把没设关键词的按 1.0 算进去是假满分：它会同时抬高指标和掩盖"判据没验过"。
        "kw_rate": (round(kw_sum / kw_n, 4) if kw_n else None),
        "kw_n": kw_n,
        "kw_na": kw_na_n,
        "steps_bad": steps_bad,
        "budget_exhausted": budget_n,
        "enough": enough_n,
        "check_rounds_n": check_n,
        "intent_bad": intent_bad,
        # 环境干扰与"剔除后正确率"必须进报告，而且必须带口径。
        # 只报 semantic_rate 会把中转站抖动平均进模型能力；
        # 只报 clean_rate 又会变成"挑好看的那个报"。
        # 两个都留着，谁引用哪个就得同时说清它是哪个口径。
        "fallback_n": fb_n,
        "env_n": env_n,
        # QMS 不可达的条数。它是 env_n 的子集（记了 failure.env_qms 才进 env_n），
        # 但"有几条因为这个没测成"要能单独读出来。
        "qms_env_n": qms_n,
        # 建单失败但不豁免的三档，各计次数（不是用例数）。
        # 只记 model / server / unknown：business 是服务方按规则拒单，
        # 归因落在"这条用例的输入是否合法"，不是能力也不是环境。
        "qms_model_err_n": qms_model_err_n,
        "qms_server_err_n": qms_server_err_n,
        "qms_unknown_err_n": qms_unknown_err_n,
        "clean_n": clean_n,
        "clean_ok": clean_ok,
        "clean_rate": (round(clean_ok / clean_n, 4) if clean_n else None),
        # 规则层的三个数：命中 / 救人 / 误伤。只有命中数时看不出好坏，
        # 而"误伤"是这套方案最贵的失败模式——规则绕过了模型判据，错了没人兜。
        "rule_hit": len(rule_hit),
        "rule_saved": len(rule_saved),
        "rule_harm": len(rule_harm),
        # 净收益：命中数本身不说明规则有用，救人-误伤才是。
        "rule_net": len(rule_saved) - len(rule_harm),
        "ask_bad": ask_bad,
        "deduped_grey": dedup_grey,
        "intent_conf_low_n": conf_low,
        "fc_fail": fc,
        "blocked_n": blocked_n,
        # D-9：blocked_n 的三类原因各自几条用例。blocked_n 留着做合计，
        # 但任何"读数字"的地方都应该用这三个之一——合计读不出归因。
        "blocked_unsourced_n": blk_unsourced,
        "blocked_oob_n": blk_oob,
        "blocked_cut_n": blk_cut,
        "blocked_absent_n": blk_absent,
        # D-11：判断不了维度的调用次数（既不进分子也不进分母，只是可见）
        "gb_unknown_n": gb_unknown_n,
        # path_ok 的成色三分（D-26）。恒等式 path_ok == exact + near + other
        # 由单测钉住。
        "path_exact_n": p_exact,
        "path_near_n": p_near,
        "path_other_n": p_other,
        "trace_ok_n": trace_ok_n,
        "trace_rate": round(trace_ok_n / n, 4) if n else 0.0,
        "cite_hit": cite_hit,
        "cite_qty": cite_qty,
        "cite_derived": cite_derived,
        "cite_cover": cite_cover,
        "failure_kinds": dict(sorted(kinds.items(), key=lambda kv: -kv[1])),
        # D-31：失败条目的归属。`fail_items_n` 是分母，四个 owner_* 是分子，
        # 恒等式 fail_items_n == 四者之和由单测与下面的断言共同守。
        "fail_items_n": owner_items_n,
        "owner_model_n": owners["model"],
        "owner_case_n": owners["case"],
        "owner_machine_n": owners["machine"],
        "owner_unknown_n": owners["unknown"],
        # 按用例的归属（一条用例算一次），混合的记 `mixed:a+b`，键名带 mixed 前缀。
        "fail_cases_by_owner": dict(sorted(by_case_owner.items())),
        "cite_rate": round(cite_rate, 4),
        "cover_rate": round(cover_rate, 4),
        "cite_cut": cite_cut,
        "json_fixed": json_fixed,
        "json_parse_fail": parse_fail_cases,
        "terminal_exempt_quote": term_quote,
        "terminal_exempt_verbatim": term_verb,
        "misquote_n": misquote_n,
        # 这几个原来只在终端打印、没进报告，于是首页要写「10 处命中 / 0 处不符」
        # 时只能自己去明细里加总。指标必须能被机器读到，否则只能靠人记。
        "quote_ok": quote_ok,
        "quote_bad": quote_bad,
        "bare_n": bare_n,
        "svc_fail_n": svc_n,
        "range_ok": range_ok,
        "range_bad": range_bad,
        # 设备事实回指（L4）。它和「引用层」不是一回事：引用层问「这个数字有没有出处」，
        # 这里问「这条设备事实指不回 facts 里的那一行」。summary 里原来没有它，
        # 于是首页拿 kw_rate 顶替 —— 那次把两个不同的指标写成了一个，还据此宣布退步。
        "fact_checked": f_checked,
        "fact_refs_n": f_refs,
        "fact_tolerated_n": sum(int(r.get("fact_tolerated_n") or 0) for r in results),
        "fact_bad": f_bad,
        "elapsed_s": round(elapsed, 1),
        # 判据输入快照的去向与成败。存失败必须留痕，否则"以为能重判"就是假能力。
        "replay_dir": f"eval/replays/{run_stamp}{'_only' if only else ''}",
        "replay_failed": list(replay_failed),
        # 历史落盘失败条数。和 replay_failed 分开：它俩不是同一件事。
        "history_failed": list(history_failed),
    }
    # D-31：这一轮花了多少 token。放 meta 不放 summary——summary 回答"模型做得
    # 怎么样"，usage 回答"跑这一轮花了多少"，读它的人和用途都不同。
    # `per_case=False` 是并发跑时的显式口径：总量仍是全进程累计（每次调用都加了
    # 一次），但分不出哪条用例花的，所以明细里那条 usage 记 None 而不是 0。
    u = _llm.usage_snapshot()
    meta["usage"] = {
        "prompt_tokens": u["prompt_tokens"],
        "completion_tokens": u["completion_tokens"],
        "total_tokens": u["total_tokens"],
        "cached_prompt_tokens": u["cached_prompt_tokens"],
        "reasoning_tokens": u["reasoning_tokens"],
        "calls": u["calls"],
        "per_case": workers == 1,
    }
    report = {"meta": meta, "summary": summary, "results": results}
    text = json.dumps(report, ensure_ascii=False, indent=1)

    # 成本一行：没有它，报告上的耗时旁边就永远缺"花了多少钱"。
    # calls=0 而 elapsed 非 0 是可能的（全部走缓存/兜底），所以两件事分开说。
    print(f"\ntoken 用量    prompt {meta['usage']['prompt_tokens']} + "
          f"completion {meta['usage']['completion_tokens']} = "
          f"total {meta['usage']['total_tokens']}"
          f"   （{meta['usage']['calls']} 次调用"
          + ("，按条归属已写入明细" if meta["usage"]["per_case"]
             else "，并发跑：只记总量，不按条归属") + "）")
    # 恒等式：失败条目数 == failure_kinds 各码计数之和。两者由不同代码路径统计
    # （一条数 failure 列表、一条数 code 字典），相等才说明"没有一条失败被记漏码"。
    if owner_items_n != sum(kinds.values()):
        print(f"!! 失败条目数对不上：failure 列表 {owner_items_n} 条，"
              f"failure_kinds 合计 {sum(kinds.values())} 条")

    # 带 commit 的归档件：这一份只对应这一个代码版本，以后能和别的报告比
    # --only 出来的文件名带 _only 后缀：它是验证跑，不是基线，别混进基线目录里冒充全量。
    # 能力套带 _cap 后缀，且**不**写 report_eval.json：它不是"最新成绩"，
    # 是一套独立指标（D-36）。混进去的后果是全量报告被 2-3 条能力用例的
    # 通过率顶替，而 README 与数字闸都读 report_eval.json。
    suffix = "_cap" if suite == "capability" else ("_only" if only else "")
    out_full = ROOT / "eval" / f"report_{stamp}_{commit}{suffix}.json"
    out_full.write_text(text, encoding="utf-8")
    if only or suite == "capability":
        why = "能力套" if suite == "capability" else "--only 验证跑"
        print(f"\n明细已写入 {out_full.name}（{why}，不覆盖 report_eval.json）")
    else:
        # 同名副本的语义是「最新一次**全量**」。--only 覆盖它会让 1 条用例的结果
        # 变成 1/1 = 100%，而读的人只会看到「最新成绩」——这是最省力也最误导的假绿灯。
        # 保持老引用可用（README 与几篇 docs 都指向 report_eval.json）。
        (ROOT / "eval" / "report_eval.json").write_text(text, encoding="utf-8")
        print(f"\n明细已写入 {out_full.name}（report_eval.json 同步为最新副本）")
    print("这一份要登记进 eval/报告状态.md，否则下次仍判断不了它能不能和别的报告比")


if __name__ == "__main__":
    # 必须把返回值传出去：--only 写错编号要能用退出码判断（脚本里 `if ($LASTEXITCODE)` 就靠它）。
    # 原来裸调 main()，退出码永远是 0，"没匹配到用例"在 CI 里和"跑完了"长得一样。
    raise SystemExit(main())
