"""结论校验：纯函数，不读 state。

从 `nodes.py` 抽出来的 claims 校验链（DOC-95 修复①）。抽的理由不是"文件太长"，
而是 `verify` 原先同时干了四件事——引用核对、数字核算、终态词/半成品判定、驱动回边，
判与改混在一起，无法单独验证"判得对不对"。

抽完之后这里只做判定，不读任何 state、不发 trace、不改写结论：
输入是「结论字符串 + 本轮可见证据 + 几条旁证（check 回环提醒 / svc_fail / 模板文案）」，
输出是一份判定结果。`nodes.verify` 只负责取输入、发 trace、把冲突与查无并回 state。

判定四层（口径一个都没改）：
  path_ok    工具名（+指纹）找得到返回，且该字段里确实有这个值   → 通过
  path_bad   工具名找得到、字段也取得到，但值对不上             → 硬拦（明确编造）
  path_miss  工具名对上了，这个字段路径在返回里取不到            → 硬拦（编了路径）
  cite_oob   这个工具在本轮视野内根本没有返回（多为上下文裁剪）   → 记为未引用，不判死
  ref_bad    格式就不是 `工具名#路径`（比如把编号 `7#` 写回来）   → 硬拦
"""

import ast
import json
import math
import operator
import re

from app.tools import TOOL_IMPLS

# 证据标签："[query_calibration] {...}" 或 "[query_defect_log{group_by=defect}] {...}"。
# _payload 写到最前面，_load_obj 负责剥掉。
# 用文本前缀而不是往 JSON 里加 "_ev" 字段，是因为工具返回可能是 list 或标量，
# 加字段要么改结构（模型引用的路径全变）、要么加不进去；前缀对所有类型都成立，
# 且完全不影响 JSON 内部的字段路径。
#
# 这里必须是工具名，不能是编号：编号是位置、会随上下文裁剪漂移，工具名是身份。
# `{参数指纹}` 是第二层身份：同一工具一轮里调两次（换 group_by 再查一遍），
# 光有工具名分不出是哪一次。指纹写的是"这次查的是什么"，不是"这是第几次"——
# 序号会漂，参数不会：模型记得住"按缺陷分组的那次"，记不住"第二次调用"。
_TOOL_TAG = re.compile(r"^\[([a-z][a-z0-9_]{2,40})(\{[^{}]*\})?\] ")
# 引用格式：工具名#字段路径，可选带参数指纹 → 工具名{device_id=CX-104}#字段路径。
# 工具名是身份，不随轮次/裁剪漂移；指纹再把它精确到"哪一次调用"。
# 开头必须是字母且有 3 个字符以上：这样 "1#path" 这种编号写法会直接判格式错，
# 而不是被当成"工具名是 1"再滑到别的分支里。
_REF_PAT = re.compile(r"^\s*([a-z][a-z0-9_]{2,40})(\{[^{}]*\})?#(.+?)\s*$")

# 判"结论里有没有数字"之前，先把标识符剥掉。
# 第一次真实触发就踩到：手册答"没有 CX-104 这个型号"，结论被判成
# "写了数字但 claims 为空"——104 是型号编号，不是量。
# 这和 verify 早先定的口径一致：设备号 / 告警码 / 日期属于标识符，刻意排除。
_IDENT_RE = re.compile(
    r"[A-Za-z]{1,8}-\d{2,8}(?:-\d{2,8})*"                    # CX-104 / E-101 / WO-20261116-004
    r"|\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?"     # 2026-11-14 23:14:56
    r"|\d{2}-\d{2}"                                          # 11-07
)


def _split_sig(sig):
    """把 `device_id=CX-102,group_by=station,batch` 拆成键值对。

    不能直接按逗号 split：group_by 从 2026-11-19 起支持多维（"station,batch"），
    值内的逗号和参数分隔符是同一个字符。规则是——**没有 "=" 的片段并回上一个
    键的值**。于是 `group_by=station,batch` 得到 {"group_by": "station+batch"}，
    而 `a=1,b=2` 仍是两个键。
    """
    pairs, key = {}, None
    for tok in re.split(r"[,;]", str(sig or "")):
        tok = tok.strip()
        if not tok:
            continue
        if "=" in tok:
            key, val = tok.split("=", 1)
            pairs[key.strip()] = val.strip()
        elif key:
            pairs[key] = pairs[key] + "+" + tok
    return pairs


def _norm_sig_val(v):
    """逗号与加号视为等价：模型可能把多维值写成 station,batch 或 station+batch。"""
    return str(v).replace(",", "+").replace(" ", "")


def _sig_matches(model_sig, cand_sig):
    """模型写的指纹是否被候选覆盖（子集匹配，值归一）。

    用子集而不是全等：模型常只抄最有区分力的那个参数（如只写 group_by），
    全等比会一律不匹配、退化成"同工具全候选"，指纹等于白写。
    """
    m, c = _split_sig(model_sig), _split_sig(cand_sig)
    if not m:
        return False
    for k, v in m.items():
        if k not in c or _norm_sig_val(c[k]) != _norm_sig_val(v):
            return False
    return True
# 取不到值的哨兵。用独立对象而不是 None：字段值本身可能就是 null，
# 两者必须能分开——"字段不存在"和"字段就是空"是两件事。
_ASPECTS = ("profile", "defect", "calibration", "light")

_MISS = object()


def _load_obj(e):
    """证据对象的原始结构。tool 事件里 result 是 JSON 字符串，也可能已经是 dict。

    先剥掉 _payload 加的 "[工具名] " 前缀——它只是给模型看的身份标记，
    不是数据的一部分。不剥掉，json.loads 会失败，所有引用都被判 ref_bad，
    报出来又是"模型引用写错"，而真凶是包装格式。
    """
    r = e.get("result")
    if isinstance(r, (dict, list)):
        return r
    if not isinstance(r, str):
        return _MISS
    m = _TOOL_TAG.match(r)
    if m:
        r = r[m.end():]
    try:
        return json.loads(r)
    except (ValueError, TypeError):
        return _MISS


# 字段路径切段：按 "." 分段，段内允许尾部一个或多个 [下标]。
# 这里**不能用** `[A-Za-z_]\w*` 限定键名——工具返回里会出现中文键和带括号的键
# （check_doc_conflict 多参数时是 {"by_param": {"标定周期(天)": {...}}}）。
# 旧正则遇到中文键会整段跳过，把 `by_param.标定周期(天).conflicts` 读成
# `by_param.conflicts`，于是必然 MISS，报出来却是"模型引用写错"。
# 在那个规则下，模型引用得越准，被判错越多。
_PATH_NAME = re.compile(r"\[\d+\]")
_PATH_IDX = re.compile(r"\[(\d+)\]")
# 选择器 `groups{key=1号工位}`：按下标取值会把「抄对判错」变成常态。
# 实测 fixture 里 groups 的顺序是 1号/3号/2号，1号工位恰好在 [0]——
# 只是巧合，换 2 号工位就没法用下标写，而模型按工位名写 ref 是对的。
# 故 ref 允许在段尾追加 {字段=值}，按记录内字段精确匹配定位。
_PATH_SEL = re.compile(r"\{([^{}]+)\}")


def _split_path(path):
    """按 `.` 切路径段，**但花括号里的点不切**。

    为什么必须护：选择器的值是一段原样抄来的文本，里面完全可能有小数点。
    `chunks{section=3.5 标定允许漂移}.text` 若按点硬切，会切成
    `chunks{section=3` + `5 标定允许漂移}` + `text` —— 第二段是个不存在的字段名，
    整条判 MISS，报出来却是"模型引用写错"。

    2026-12-03 实测（批 2 第一次全量）：H2 / H4 / M2 三条，模型把 evidence 里
    真实存在的 `3.5 标定允许漂移`、`3.2 光源亮度设定` 一字不差抄进选择器，
    被判 cite_wrong；`semantic_ok` 从 27 掉到 23，其中 3 条是这一处误杀。
    与 D-58/D-59/D-60 同一个病：判据自己读不懂，却记在模型账上。

    约束来源：JSON Pointer（RFC 6901）用 `/` 分段且规定 `~` 转义，
    JSONPath（RFC 9535）的 filter/name selector 在括号内是独立语法域，
    点号不参与分段。这里是同一原则的最小实现。

    失效条件：路径里出现**未配对**的花括号（`{` 或 `}` 只有一半），
    depth 会一直不归零，剩下的点全被吞进同一段——那时表现为 MISS，
    不抛异常。要更严就得在解析前先校验括号配对。
    """
    segs, buf, depth = [], [], 0
    for ch in str(path or ""):
        if ch == "{":
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        if ch == "." and depth == 0:
            segs.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    segs.append("".join(buf))
    return segs


def _get_path(obj, path, dup_out=None):
    """按 a.b[0].c 或 groups{key=1号工位}.rate 取值。任一段不存在返回 _MISS，不抛异常。

    选择器只在取到 list 之后生效，且要求记录内该字段**精确相等**——
    不做子串匹配：`{key=1}` 会命中 `1号工位`，那等于把"抄对"放宽成"抄个大概也对"，
    正好是这类判据最该避免的误放行。

    dup_out（可选 list）：同一个选择器命中**超过一条**记录时，把
    `(字段, 值, 命中条数)` 追加进去，取第一条的行为不变。用途只有一个——
    调用方要判断"这个 {key=...} 到底是不是唯一指认"。不传就不收集，
    所以既有调用点的行为一字未动。
    """
    cur = obj
    for seg in _split_path(path):
        if not seg:
            continue
        sels = []
        while True:
            m = _PATH_SEL.search(seg)
            if not m:
                break
            kv = m.group(1)
            if "=" in kv:
                k, v = kv.split("=", 1)
                sels.append((k.strip(), v.strip()))
            seg = seg[:m.start()] + seg[m.end():]
        idxs = _PATH_IDX.findall(seg)
        name = _PATH_NAME.sub("", seg)
        if name:
            if not isinstance(cur, dict) or name not in cur:
                return _MISS
            cur = cur[name]
        for raw in idxs:
            if not isinstance(cur, list):
                return _MISS
            i = int(raw)
            if i >= len(cur):
                return _MISS
            cur = cur[i]
        for k, v in sels:
            if not isinstance(cur, list):
                return _MISS
            hit = None
            n = 0
            for e in cur:
                if isinstance(e, dict) and str(e.get(k)) == v:
                    if hit is None:
                        hit = e
                    n += 1
            if dup_out is not None and n > 1:
                dup_out.append((k, v, n))
            if hit is None:
                return _MISS
            cur = hit
    return cur

_IDX_ANY = re.compile(r"\[\d+\]")


def _sibling_values(cands, path):
    """同一容器里**其它记录**的同名字段值（只取"整串就是一个数"的标量）。

    用途只有一个：把「值对、定位偏」从「值真不在任何候选」里分出来。
    A1 引 groups[7] 想指 11-14（在 groups[6]）、M2 引 batch[9].rate 写了
    batch[8] 的 6.67%，两次都是**值确实出现在这份证据里，只是指错了那一行**。
    判据以前只有一个 value_mismatch，于是两者都按"编数"结算——值对也被判死。

    口径刻意比主路径 _value_match 更严：兄弟值必须整串可解析为数
    （"6.67%" 这类长文本不收）。放宽成"文本里含这个数"会把任何一段提到
    该数字的说明文字都算成"值对"，等于给编造留后门。

    取不到就返回空列表——空时调用方落回 value_mismatch，不会误放行。
    """
    segs = [s for s in _split_path(path) if s]
    ci = next((i for i, s in enumerate(segs) if _IDX_ANY.search(s)), None)
    if ci is None:
        return []
    name = _PATH_SEL.sub("", _IDX_ANY.sub("", segs[ci]))
    if not name:
        return []
    container = ".".join(segs[:ci] + [name])
    leaf = segs[ci + 1].split("[")[0] if ci + 1 < len(segs) else ""
    out = []
    for cand in cands:
        obj = _load_obj(cand)
        if obj is _MISS:
            continue
        got = _get_path(obj, container)
        if not isinstance(got, list):
            continue
        for e in got:
            g = e.get(leaf) if (leaf and isinstance(e, dict)) else (
                e if not leaf else _MISS)
            if isinstance(g, bool) or _as_num(g) is None:
                continue
            out.append(g)
    return out


# 记录的身份键候选，按"业务上最像主键"的顺序。
# 约束来源：本项目 6 个数组结构的实测字段（2026-12-03 从 replays/20261203_1955 数出来）——
#   defect.by_group.*、defect.groups → `key`
#   calibration.records、light.brightness_history → `ts`
#   defect.samples → `batch` / `station` / `ts`（复合）
#   work_order.orders → `order_id`
# 失效条件：新增数组用了别的字段名（如 `batch_no`、`sensor_id`），这里就拿不到身份，
#   只是少一句"正确写法"的提示，判档不受影响——所以它是提示表，不是判据。
#   2026-12-03（D3）：加 `section` / `source`，给 check_doc_conflict 的 conflicts 数组用——
#   它没有上面任何一个字段，T1 的 2 条引用只能退回 conflicts[2] / [3]。
#   section 排在 source 前面：T1 快照里 4 条记录的 section 各不相同，
#   而 source 有两条同为「现场调试记录 2026-09」；_record_id 只认唯一键，
#   所以先试 section 才给得出写法，先试 source 会被判重复而落到下一条。
#   失效条件：出现两条 section 相同的冲突记录时，这两条都拿不到身份键（回到旧行为，不影响判档）。
_ID_KEYS = ("key", "ts", "batch", "station", "order_id", "id", "wo_id", "device_id",
            "section", "source")


def _record_id(entry, array):
    """这条记录在所在数组里的身份键，返回 (字段, 值)；给不出唯一键时返回 None。

    为什么要"唯一"：`{key=污渍}` 若在数组里命中两条，写成这个选择器并不比下标更准。
    判据只在能唯一定位时才把它当身份键推荐给模型，否则宁可不提。
    """
    if not isinstance(entry, dict) or not isinstance(array, list):
        return None
    for k in _ID_KEYS:
        if k not in entry:
            continue
        val = entry.get(k)
        if val is None or isinstance(val, bool):
            continue
        same = sum(1 for e in array
                   if isinstance(e, dict) and str(e.get(k)) == str(val))
        if same == 1:
            return (k, val)
    return None


def path_with_id(path, rid):
    """把 path 里第一个 `[n]` 换成 `{字段=值}`，用于在 note 里给可复制的正确写法。

    只换第一处：一条 ref 里出现两个下标时，第二个多半是同一个容器内的嵌套数组
    （如 samples[0].items[1]），只有外层那条记录有身份键。换多了会给不出对的写法。
    """
    k, v = rid
    segs = [s for s in _split_path(path) if s]
    for i, s in enumerate(segs):
        m = _PATH_IDX.search(s)
        if m:
            segs[i] = s[:m.start()] + f"{{{k}={v}}}" + s[m.end():]
            break
    return ".".join(segs)


def _narrow_by_sig(cands, sig):
    """按参数指纹收窄候选：模型写出的 kv 必须全部对上；收窄不到就退回全部候选。

    只收窄、不排除（语义与 _verify_claims 原内联块一致）：匹配不上有两种可能——
    那次调用被裁出窗口（不该判死），或模型把参数抄错了（值比较会抓住）。
    抽成函数是因为 index_ref_fixes 与 _verify_claims 必须用同一套收窄：
    "检查建议的写法"和"判据认可的写法"一旦分家，模型照抄了还会被判错。
    """
    if not sig:
        return cands
    want = {p.strip() for p in sig.split(",") if p.strip()}
    keep = []
    for c in cands:
        cp = {p.strip() for p in str(c.get("sig") or "").split(",") if p.strip()}
        if want and want <= cp:
            keep.append(c)
    return keep or cands


def index_ref_fixes(doc, ev):
    """claims 里的下标引用 → 唯一身份键写法对照表 [(旧ref, 新ref)]（D-64）。

    用途：check 节点的回环。下标是位置不是身份，判据已经知道正确写法
    （_record_id + path_with_id），回喂让模型照抄，而不是让它自己找键。
    依据：Anthropic《Writing effective tools for AI agents》——报错返回要给出
    可执行的正确示例，不是只说"错了"。

    三条边界（与 _record_id 同一原则：宁可不提，不给会指到两条的写法）：
      - 给不出唯一键 → 不列。回喂一句没有改法的"别用下标"只会白跑一轮回环。
      - 引文型 claim（quote 非空、value 空）→ 跳过。它走 _verify_quote，
        不进 index_ref 计数；那个口径单独立项，本轮不动（D-64 范围决定）。
      - 路径解析不到 → 不列。那是 misquoted/path_miss 的硬问题，不归这里管。

    失效条件：选择器语法或 _ID_KEYS 变化时本函数自动跟随（同源函数）；
    若 _verify_claims 在解析前新增别的拦截（如 aspect 越界），本函数不做那些检查，
    可能多列几条对照——但那些引用已被硬问题拦下，回环轮不到本函数触发。
    """
    by_tool = {}
    for e in ev:
        t = e.get("tool")
        if t:
            by_tool.setdefault(t, []).append(e)
    fixes, seen = [], set()
    for c in (doc.get("claims") or []):
        if not isinstance(c, dict):
            continue
        if c.get("value") is None and str(c.get("quote") or "").strip():
            continue  # 引文型
        ref = str(c.get("ref") or "")
        m = _REF_PAT.match(ref)
        if not m:
            continue
        tool, sig_g, path = m.group(1), (m.group(2) or ""), m.group(3)
        if not _PATH_IDX.search(path) or ref in seen:
            continue
        sig = sig_g[1:-1] if sig_g else ""
        segs = _split_path(path)
        arr_p = ent_p = None
        for i, s in enumerate(segs):
            mm = _PATH_IDX.search(s)
            if mm:
                arr_p = ".".join(segs[:i] + [s[:mm.start()]])
                ent_p = ".".join(segs[:i] + [s[:mm.end()]])
                break
        if arr_p is None:
            continue
        for cand in _narrow_by_sig(by_tool.get(tool) or [], sig):
            obj = _load_obj(cand)
            if obj is _MISS:
                continue
            if _get_path(obj, path) is _MISS:
                continue
            rid = _record_id(_get_path(obj, ent_p), _get_path(obj, arr_p))
            if rid:
                fixes.append((ref, f"{tool}{sig_g}#{path_with_id(path, rid)}"))
                seen.add(ref)
                break
    return fixes


def _sibling_hits(cands, path, value, unit):
    """同一容器里**值命中的那几条记录**（不是值列表）。

    与 `_sibling_values` 同一套容器/字段解析，区别只在于它把记录本身带回来：
    cite_locate_off 的 note 要能告诉模型"该写成 `{key=B20261104}`"，
    光有值说不出正确写法；而"值出现在几条记录里"决定这一档是软还是硬。

    去重按 repr：同一个超集返回在多个候选里重复出现时，同一条记录只算一次。
    返回 [] 表示兄弟记录里没有这个值——调用方落回 value_mismatch。
    """
    segs = [s for s in _split_path(path) if s]
    ci = next((i for i, s in enumerate(segs) if _IDX_ANY.search(s)), None)
    if ci is None:
        return []
    name = _PATH_SEL.sub("", _IDX_ANY.sub("", segs[ci]))
    if not name:
        return []
    container = ".".join(segs[:ci] + [name])
    leaf = segs[ci + 1].split("[")[0] if ci + 1 < len(segs) else ""
    out, seen = [], set()
    for cand in cands:
        obj = _load_obj(cand)
        if obj is _MISS:
            continue
        arr = _get_path(obj, container)
        if not isinstance(arr, list):
            continue
        for e in arr:
            g = e.get(leaf) if (leaf and isinstance(e, dict)) else (
                e if not leaf else _MISS)
            if isinstance(g, bool) or _as_num(g) is None:
                continue
            if not _value_match(value, g, unit):
                continue
            r = repr(e)
            if r in seen:
                continue
            seen.add(r)
            out.append((e, arr))
    return out


def _deep_scalars(obj):
    """结构里所有标量值（含字符串、不含 bool）。

    用途：ref 写成 `#calibration.records`（数组/结构）时，claim 的值可能就在
    某一条记录的某个字段里。判据不进去找，就只能报"装不下"——那读起来像模型
    写错了，实际是判据不会核（D-59，T1：`最近 5 次标定结果均为通过`）。
    递归到标量后再走同一个 `_value_match`，判法没有放宽，只是把搜索范围
    从"所指那一个字段"扩到"所指的整棵结构"：值在 → 形状偏；值不在 → 仍是编数。
    """
    out, stack = [], [obj]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
        elif x is not None and not isinstance(x, bool):
            out.append(x)
    return out


def _unresolvable_refs(refs, state):
    """建单前核对每一条证据引用是否真的指得到东西。返回问题列表，空 = 全部可解析。

    为什么放在 act 层而不是 work_order(action=create) 里：工具实现拿不到 state，
    只看得到参数。而"这条 ref 指向的字段到底存不存在"必须对着本轮 evidence 才算得出来。
    放在工具里最多校验格式——格式写对、内容是编的，照样通过，工单就带着假证据发出去。
    那是唯一一个会离开本系统的产物，不能只验格式。

    为什么仍然用字符串、不改 schema 成 {tool,sig,path}：
      - 外发格式一变，mock QMS 与真实 QMS 都要跟着改；
      - 模型写对象比写字符串更容易崩（嵌套结构、漏 key）。
    先让"写错会被拒"生效，等模型稳定写出正确指针，再谈结构化。
    这一步的收益已经是全部收益的绝大部分：编造的引用进不了单。
    """
    problems = []
    by_tool = {}
    for e in list(state.get("evidence") or []):
        by_tool.setdefault(e.get("tool"), []).append(e)

    for raw in (refs or []):
        s = str(raw or "").strip()
        if not s:
            continue
        m = _REF_PAT.match(s)
        if not m:
            problems.append(
                f"证据引用「{s}」格式不对：应写「工具名#字段路径」"
                f"（例如 inspect_device#defect.groups[0].rate），不要写自然语言复述")
            continue
        tool, sig_g, path = m.group(1), (m.group(2) or ""), m.group(3)
        sig = sig_g[1:-1] if sig_g else ""

        cands = by_tool.get(tool)
        if not cands:
            if tool in TOOL_IMPLS:
                problems.append(f"证据引用「{s}」：{tool} 本轮没有调用记录")
            else:
                problems.append(f"证据引用「{s}」：没有名为 {tool} 的工具")
            continue

        # 指纹只收窄不判死，理由与 _verify_claims 一致：
        # 匹配不上可能是参数抄错（真错，后面的路径校验会抓住），也可能是被裁出窗口。
        if sig:
            narrowed = [c for c in cands if _sig_matches(sig, c.get("sig"))]
            if narrowed:
                cands = narrowed

        hit = False
        for c in cands:
            v = _get_path(_load_obj(c), path)
            if v is not _MISS and v not in (None, "", [], {}):
                hit = True
                break
        if not hit:
            problems.append(f"证据引用「{s}」：{tool} 的返回里没有字段 {path}")

    return problems


_CJK_OPEN = "「"
_CJK_CLOSE = "」"


def _fix_bare_quotes(body):
    """修 JSON 字符串值里未转义的英文双引号。修不动返回 None。

    模型在 text/advice 里想强调一个词时会写成 "夜班vs白班"，外层也是双引号，
    字符串提前闭合，整份 JSON 解析失败。内容一个字都没错，
    代价却是整条结论被判"引用无法核验、语义正确率 0"——
    把格式错误当成内容错误来罚，是最贵的一类误判。

    只动"值内部、不在结构分隔符位置"的那一种：
      在字符串内遇到双引号时，看它跳过空白后是不是 , : } ] 之一。
      是 → 它是收尾引号，原样保留。
      不是 → 说明它是模型手写进文案的，换成中文引号。
    结构一个字节都不动，所以修出来的语义和模型想表达的一致。

    修完仍然要走全部校验（ref 逐条对证据、值逐条比对），
    所以这条路不是放行通道，只是把"格式坏了"和"内容错了"分开。
    """
    out = []
    in_str = False
    opened = 0          # 已替换的开引号次数，用来决定这次用「还是」
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            out.append(body[i:i + 2])
            i += 2
            continue
        if ch != '"':
            out.append(ch)
            i += 1
            continue
        if not in_str:
            in_str = True
            out.append(ch)
            i += 1
            continue
        j = i + 1
        while j < n and body[j] in " \t\r\n":
            j += 1
        if j >= n or body[j] in ",:}]":
            in_str = False
            out.append(ch)
            i += 1
            continue
        out.append(_CJK_OPEN if opened % 2 == 0 else _CJK_CLOSE)
        opened += 1
        i += 1
    if opened % 2:
        return None     # 只配了一半，不敢猜它想包到哪
    return "".join(out)


def final_to_text(final):
    """把 final（可能是 dict，也可能是字符串）变成字符串。

    final 的形态在迁移期有两种：写入端已经解析成 dict 的，
    和历史 checkpoint 里仍是 JSON 字符串的。所有"需要字符串"的地方都走这里，
    不要各自取出来就切片或取 len：

      len(dict)    → 静默变成 key 的数量（3、4），报告上看着像个长度
      dict[:300]   → TypeError，节点崩

    前者最坏：它不报错，只是把"结论多长"变成了"结论有几个字段"。
    """
    if isinstance(final, dict):
        return json.dumps(final, ensure_ascii=False)
    return str(final or "")


# 解析三态（2026-11-20 G1）。契约迁移期只区分"解出来了"和"没解出来"是不夠的：
# 剥不掉围栏、JSON 解析失败、没有 claims 字段、引号修不出来，四种失败原来全塌成
# None，于是 verify 走"模型没按契约输出"那条分支——**判据自己的解析失败，
# 被记成了被测对象的沉默**。报告上它是 json_bad，读的人以为是模型没写结论。
PARSE_OK = "ok"
PARSE_BAD = "bad"
PARSE_NONE = "none"


def _parse_claims_why(text):
    """把结论解析成 claims 文档，返回 (kind, doc, why)。

    kind 三档，调用方要区别对待：
      PARSE_OK   —— 解出了 dict（可能带 _repaired），doc 是它
      PARSE_BAD  —— 有内容、且看起来在提交 JSON 契约，但解不出 claims。
                    四种失败都归这里，why 说明是哪一种。**必须记成解析失败**
      PARSE_NONE —— 压根没提交 JSON：空输出，或纯文本拒答（"台账里查不到"）。
                    只有这一档允许走"没按契约输出"的 pass 分支

    why 是短码，只进报告和日志，不给人当结论读。
    """
    if isinstance(text, dict):
        # 已经是解析好的。_repaired 标记只在字符串路径产生，
        # 这里返回的 dict 不该带它——带了会让 verify 把一次普通解析记成"修复"。
        if isinstance(text.get("claims"), list):
            return PARSE_OK, text, ""
        return PARSE_BAD, None, "no_claims_key"

    s = (text or "").strip()
    if not s:
        return PARSE_NONE, None, "empty"
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z]*\s*", "", s)
        s = re.sub(r"```\s*$", "", s).strip()
        if not s:
            return PARSE_NONE, None, "empty"

    # 2026-11-20：模型会先写一段推理（`<analysis>`），再给结论对象。
    # 旧逻辑取「第一个 { 到最后一个 }」，在这种形状下切出来的是
    # `<claims>[{...},{...}]</claims>` 里的**数组中间片段**——不是一个对象，
    # 必然解析失败，于是内容完全合法的 claims 被记成 json_bad、qty=0。
    #
    # 改成从后往前找第一个「能独立解析成 dict、且含 claims 列表」的对象：
    # 单条 claim 的 {...} 解析得动但没有 claims 键，会被跳过；分析段里的
    # JSON 片段同理。这与 Anthropic structured outputs 的 grammar scope 同构——
    # 语法只约束最终答案那一段，前面的自由推理不算违约。
    dec = json.JSONDecoder()
    for pos in range(len(s) - 1, -1, -1):
        if s[pos] != "{":
            continue
        try:
            obj, _end = dec.raw_decode(s, pos)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("claims"), list):
            return PARSE_OK, obj, ""

    # 兜底仍是旧路径：处理裸引号这类格式病，修完打 _repaired 留痕
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        # 一个花括号都没有。纯文本拒答是**合法**的（claims 契约只对"要下结论"的
        # 回答提要求），所以默认落 PARSE_NONE；只有文里出现 claims 这个词，
        # 才说明它想写契约却没写出对象。
        if "claims" in s:
            return PARSE_BAD, None, "no_json_object"
        return PARSE_NONE, None, "plain_text"
    body = s[i:j + 1]
    try:
        d = json.loads(body)
    except Exception:
        # 解析失败先试一次「引号修复」，只修格式不动内容。
        # 修出来的对象打上 _repaired，让 verify 能把"救回来几条"记进统计——
        # 静默修复最危险：模型越不守规矩，你越看不见。
        fixed = _fix_bare_quotes(body)
        if fixed is None:
            return PARSE_BAD, None, "quote_unfixable"
        try:
            d = json.loads(fixed)
        except Exception:
            return PARSE_BAD, None, "still_unparsable"
        if isinstance(d, dict):
            d["_repaired"] = True
    if not isinstance(d, dict) or not isinstance(d.get("claims"), list):
        return PARSE_BAD, None, "no_claims_key"
    return PARSE_OK, d, ""


def _parse_claims(text):
    """从结论里取出结构化断言。返回 dict 或 None（模型没按契约输出）。

    模型有时会把 JSON 包在 ```json ``` 里，先剥掉再解析。

    **判据侧不要用它判"模型有没有写"**——那要分三态，用 `_parse_claims_why`。
    这里保留两态，是为了写入点（finalize / lookup）不必关心失败原因：
    解出来就给，解不出就 None，行为与改造前完全一致。

    **两种输入都接受**：已经是 dict 的（写入端解析过一次，直接存进 final），
    和仍然是字符串的（模型原始输出、历史 checkpoint 里的旧格式）。
    这样 final 从"字符串"改成"dict"可以逐点推进，不必一次改完——
    每改一个写入点，读取端不用跟着动。
    """
    kind, doc, _why = _parse_claims_why(text)
    return doc if kind == PARSE_OK else None


def _finite(x):
    """非有限值（NaN / ±Inf）一律当"取不到数"，返回 None。

    为什么拦在取数这一层、而不是在 `_num_eq` 里补救（F-17）：

    - `_num_tol(t)` 取的是"绝对下限与 |t| 乘相对比例里的较大者"。t=inf 时
      容差本身也是 inf，于是 `abs(g - inf) <= inf` 恒成立——**任何一种数都会被判
      成"对得上"**。这不是判等，是判等失效，补救不了，只能不让 inf 走到那里。
    - t=nan 时 `abs(g - nan) <= lim` 恒为 False，于是抄对的数也被判"值不符"。
      把数据的问题记成模型的错，比放过一个错更伤——它教模型别说真数。

    两种都不是"相等/不相等"能表达的状态，所以出口只能是一个：None（没取到数）。
    调用方对 None 的处理是既有的"未溯源/值不符"分支，不需要新三态。

    `float("nan")` 和 `float("inf")` 都不抛异常，所以 `try/except ValueError`
    这一层挡不住它们——必须显式 isfinite，这是这条修复的全部理由。
    """
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _as_num(x):
    """把 claim 里的数值写法变成 float：45、"45、"45%、"45.0%"、"1,234.5"。

    为什么必须单独做：模型写百分比时习惯把 `%` 一起塞进 value（`"46.77%"`），
    原来直接 `float(v)` 抛 ValueError 就 return False，于是**每一个带百分号的
    claim 都被判成"值对不上"**，而证据里的数明明是对的（0.4677）。
    这条规则下模型写得越贴近人话，被判错越多。
    """
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return _finite(x)
    if not isinstance(x, str):
        return None
    s = x.strip().replace(",", "").replace("，", "")
    if s.endswith("%"):
        s = s[:-1].strip()
    try:
        return _finite(float(s))
    except (TypeError, ValueError):
        return None


# 数值判等的容差：绝对下限与相对比例，取更宽松的那个。
#
# 为什么"取更宽松"是对的：CPython math.isclose 的 docstring 写的是
# "the difference between them must be smaller than at least one of the
# tolerances"，即 max(rel, abs)——这是标准语义，不是我们的发明。
#
# 为什么要放大到 1% / 0.02：pytest.approx 的默认值是 rel=1e-6、abs=1e-12，
# 宽了四个数量级。我们放宽的理由不是"容错"，是要吸收"字段 4 位小数 →
# 结论 2 位百分数"的舍入差（0.588235 → 58.82% 不该算错）。这个理由必须
# 写在这里，否则下一个人只会看到"1% 挺松"，然后调到 5%。
#
# 失效条件：同一个工具返回里存在两个值、相对差 < 2% 时，这套容差区分不了
# 它们（58.82 vs 59.40 差 0.58，容差 0.5882，会判成同一个）。本项目实测
# 最小工位间距 4.4 个百分点（58.82 vs 10.64），当前安全；换一个工位差异小
# 的客户就不安全，届时要么收紧 _NUM_REL_TOL，要么调用方传更小的 abs_tol。
_NUM_ABS_TOL = 0.02
_NUM_REL_TOL = 0.01


def _num_tol(t, abs_tol=_NUM_ABS_TOL):
    """判等容差 = max(绝对下限, |t| * 相对比例)，同 math.isclose 语义。

    **唯一入口。** 此前这个表达式在 _num_eq 与 _verify_derived 各写一遍，
    改一处漏一处就是"同一个数两套判等标准"（D-24）。要比"差不多相等"
    一律走这里，不许在调用点再拼 max(...)。
    """
    return max(abs_tol, abs(t) * _NUM_REL_TOL)


def _num_eq(t, g, tol=_NUM_ABS_TOL):
    """claim 的数 t 和字段里的数 g 是否同一个值。

    只认一个方向：**字段是小数（0.6316）、claim 写百分数（63.16%）**。
    反方向（字段 63.16、claim 0.6316）不救——模型抄的总是百分数那一头，
    放宽反方向只会把"把 0.63 写成 0.0063"这种真错放过去。

    容差走 _num_tol()，于是同一个物理量写法不同、容差也不同：
      t=0.6316（小数写法）→ 0.02
      t=63.16（百分数写法）→ 0.6316   （宽 31.6 倍）
    这是已知代价，理由与失效条件写在 _NUM_REL_TOL 上方。彻底的做法是先
    把两边换到同一口径再比，而不是在容差上补偿——那一步牵动渲染层，未做。
    """
    lim = _num_tol(t, tol)
    if abs(g - t) <= lim:
        return True
    if 0 < g <= 1 and abs(g * 100 - t) <= lim:
        return True
    return False


def _as_num_claim(v):
    """claim 的 value 取数。比 `_as_num` 多认一种写法：**数字后面带单位**。

    模型会把单位一起写进 value（"90 天"、"0.3 mm"、"63.16%"），而 `_as_num`
    只剥 `%` 和千分位，于是 "90 天" 取不到数、整条判成"值不对"。
    抄对原文却判错，比放过一个错更伤——它会把正确的引用教学成不写单位。

    但日期不能这么取：`_as_num("2026-11-08")` 本来就该失败，若按开头取数会得到
    2026，于是每句带日期的断言都会"配上"。所以要求数字后面紧跟的不能是
    `-` 或 `/`（日期分隔符），其余的后缀（天、mm、℃、条…）一律允许。
    """
    n = _as_num(v)
    if n is not None:
        return n
    if isinstance(v, str):
        m = re.match(r"\s*(-?\d+(?:\.\d+)?)\s*(.*)$", v, re.S)
        if m:
            rest = (m.group(2) or "").strip()
            if not rest.startswith(("-", "/")):
                return _finite(float(m.group(1)))
    return None


def _value_match(v, got, unit, tol=_NUM_ABS_TOL):
    """claim 里写的数值和字段实际值是否一致。

    百分比字段通常存小数（0.1541），结论写的是 15.41%——
    这条换算必须在这里做，否则每个百分比都会被判成"引用写错"。
    容差按相对值给：58.82 和 0.588235 这种四舍五入差异不该算错。

    字段值是整段文字时（工具返回的评估说明常这样：{"assessment":
    "已超额定寿命 620 小时，上升 10%-25%"}），没法做等值比较，
    只能比"这段文字里有没有这个数"。这不比数值相等弱——模型引的字段里
    确实有这个数，是返回结构本身没有把它拆成独立字段。

    ⚠️ 字符串分支必须先试"整串就是一个数"。工具返回里 rate 常以字符串存
    （"0.6316"），旧代码把这种值直接丢进"文本里找数字"，找到 0.6316 却
    不做 ×100，于是 63.16% 必然对不上——同一个换算在两个分支里只做了一个，
    这就是那批"候选值 0.6316 都不是 63.16%"的来源。
    """
    t = _as_num_claim(v)
    if t is None:
        return False
    if isinstance(got, str):
        whole = _as_num(got)
        if whole is not None:
            return _num_eq(t, whole, tol)
        nums = [n for n in (_as_num(x) for x in re.findall(r"\d+(?:\.\d+)?", got))
                if n is not None]
        return any(_num_eq(t, n, tol) for n in nums)
    g = _as_num(got)
    if g is None:
        return False
    return _num_eq(t, g, tol)


# 十个浮点尾差以内算"同一个数"。用 1e-9 而不是 ==，是因为 claim 写的
# "0.588235" 与字段的 0.588235 经过 str→float 之后可能差最后一位。
_EXACT_EPS = 1e-9


def _match_exact(v, hits, unit):
    """这次单值匹配是"逐字/同口径相等"，还是"靠容差糊过去的"（D-26）。

    **只用于给 path_ok 分成色，不参与判定。** 判定仍由 _value_match 决定，
    所以这里判错最多让 exact/near 分错一档，不会改变引用成不成立。

    换口径也算 strict：字段 0.6316、claim 写 63.16% 是同一个数，不是近似。
    """
    t = _as_num_claim(v)
    for g in hits:
        if isinstance(g, bool):
            continue
        if t is None:
            if isinstance(g, str) and _norm_quote(v) == _norm_quote(g):
                return True
            continue
        if isinstance(g, (int, float)):
            if abs(g - t) <= _EXACT_EPS:
                return True
            if 0 < g <= 1 and abs(g * 100 - t) <= _EXACT_EPS:
                return True
        elif isinstance(g, str):
            gv = _as_num(g)
            if gv is not None and abs(gv - t) <= _EXACT_EPS:
                return True
    return False


# ---------------------------------------------------------------------------
# 派生值：模型自己算出来的数字
#
# 判据只认两种数：从工具返回里抄来的（要给 ref），和算出来的（要给算式）。
# 第三种"既没 ref 也没算式"才是编的。
#
# 为什么必须重算而不是一律放行：放行等于把"我算的"和"我编的"合并成一类，
# 模型很快学会用一句假算式洗白任意数字。
#
# 为什么必须而不是一律判死：判死等于告诉模型"别算"，而很多结论的核心
# 恰恰是比值（20/27 = 74%）。它会把算式删掉、数字照样留在结论里——
# 问题没消失，只是从"能查的"退化成"查不到的"。
#
# 所以：算式可求值 + 结果对得上 → 成立；算式给了但算错 → 判失败（derived_wrong）。
# 前者是能力，后者是错误，两者必须分开计，否则"会算"和"会编"在报表上长得一样。
# ---------------------------------------------------------------------------

_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub,
           ast.Mult: operator.mul, ast.Div: operator.truediv}

# 「（=20/27）」「(= 37 / 200 )」「（=0.5）」
_DERIVED_RE = re.compile(r"[（(]\s*=\s*([^）)]+?)\s*[）)]")
# 算式里只允许这些字符，别的一律当"不是算式"
_EXPR_CHARS = re.compile(r"^[\d\.\+\-\*\/\(\)\s%×÷％]+$")


def _safe_arith(expr):
    """只算 + - * / 和括号，绝不用 eval。

    expr 来自模型输出。在这里 eval 等于把"模型能不能写对 JSON"升级成
    "模型能不能在这台机器上执行任意代码"——一个烂算式就能变成一次入侵。
    白名单 AST 是唯一可接受的做法：认得哪些节点，其余直接拒绝。
    """
    e = (expr or "").replace("×", "*").replace("÷", "/")
    e = e.replace("％", "%").replace("%", "/100")   # 「20%」按 0.2 算
    try:
        node = ast.parse(e, mode="eval").body
    except (SyntaxError, ValueError, TypeError):
        return None

    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            x = ev(n.operand)
            return None if x is None else -x
        if isinstance(n, ast.BinOp) and type(n.op) in _BINOPS:
            a, b = ev(n.left), ev(n.right)
            if a is None or b is None:
                return None
            if isinstance(n.op, ast.Div):
                return None if b == 0 else a / b
            return _BINOPS[type(n.op)](a, b)
        raise ValueError("节点不在白名单")

    try:
        r = ev(node)
    except (ValueError, TypeError, ZeroDivisionError):
        return None
    # 溢出成 inf（`1e999`）或自相矛盾成 nan（`inf-inf`）时按"无法求值"处理，
    # 让它落到调用方既有的 `r is None` 分支去报"算式无法求值"。
    # 不这么兜的话，inf 会被拿去和 claim 的数比容差，而容差在 t 有限时也是有限的，
    # 于是 `abs(g - inf) <= lim` 恒 False——算式明明是对的，判成算错。
    return r if r is not None and math.isfinite(r) else None


def _derive_expr(c, text):
    """取算式：显式 expr 字段优先，其次 text 里形如（=20/27）的括号。

    两种都支持是故意的。prompt 改了，模型不一定立刻照做；而 text 里的算式
    它一直在写（prompt 本来就要求"在 text 里写算式"）。只认显式字段，
    等于把已经存在的那些算式全部作废——修 bug 顺手把旧数据打成错，是另一种 bug。
    """
    expr = str((c or {}).get("expr") or "").strip()
    if expr:
        return expr
    m = _DERIVED_RE.search(text or "")
    if not m:
        return ""
    inner = m.group(1).strip()
    return inner if _EXPR_CHARS.match(inner) else ""


def _verify_derived(c, text, v, unit):
    """派生值重算。返回 (是否成立, 判失败的理由)。

    理由为空  = 没给可用算式（不是错，是没给），调用方按"未溯源"标灰。
    理由非空  = 给了算式但对不上（这是错，判失败）。
    """
    expr = _derive_expr(c, text)
    if not expr:
        return False, ""
    r = _safe_arith(expr)
    if r is None:
        return False, f"算式「={expr}」无法求值"
    t = _as_num(v)
    if t is None:
        return False, ""
    # 百分比：结论写 74（unit=%），算式给 20/27 = 0.74 → 先换到同一口径再比
    if unit == "%" and 0 < r <= 1 and t > 1:
        r *= 100
    if abs(r - t) <= _num_tol(t):
        return True, ""
    # 「5 条中有 4 条（=4/5）」这种写法：value 是分子（计数），算式是比例，
    # 两者不同口径。判据不能拿 0.8 去比 4 ——2026-11-19 全量里 H2 就是这样被判
    # 「算式得 0.8，与写的 4 不符」，而模型那句本身没说错任何事。
    # 算式里能原样找到这个数，就当它是"计数的比例表达"，放过。
    #
    # 但百分比结论不享受这条放宽：算式 20/27 的操作数是 20 和 27，写"27%"
    # 时 27 是**分母**、不是结论值，放过就等于把 74% 的结论认成 27%。百分比
    # 语境下数字的语义已经确定，不存在"计数写法"的歧义空间（D-25）。
    if unit != "%" and _num_in_expr(expr, t):
        return True, ""
    return False, f"算式「={expr}」得 {r:g}，与写的 {t:g} 不符"


def _num_in_expr(expr, v):
    """算式里是否原样出现了这个数（作为独立操作数）。

    只做"是不是算式的一部分"这种粗判，不追求等价证明：目的是区分
    「value 本身就是算式的输入」与「value 和算式根本是两回事」。
    """
    for tok in re.findall(r"\d+(?:\.\d+)?", expr or ""):
        try:
            if abs(float(tok) - v) <= max(1e-9, abs(v) * 1e-9):
                return True
        except ValueError:
            continue
    return False


def _has_numeric_assert(text):
    """结论里是否存在"带单位的数值断言"。

    用来把「设备台账里查不到 CX-106」这类拒答，和「编了个没出处的数字」
    区分开：前者的数字只是编号/序号，没有量，本来就没有可核验的东西，
    硬要它交 claims 只会逼它在查无的情况下编一个数出来。
    """
    return bool(_NUM_ASSERT_RE.search(text or ""))


_NUM_ASSERT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|％|小时|毫秒|秒|分钟|天|周|月|年|件|条|次|台|个|批|倍|"
    r"mm|cm|μm|℃|dB|Hz|rpm)")


# items 之间的分隔符用中文分号：用「、」会和 key 里的顿号混在一起，
# 用「，」会让 "key=0.5，另一个" 读成一句话。
_ITEM_SEP = "；"


def _fmt_num(v):
    """数字原样转字符串，去掉浮点尾零（0.0667 不写成 0.06670000000000001）。

    %g 遇到 1e-05 这种会给科学计数法——那是模型该换写法的问题，
    渲染层不替它改口径，所以这里也不补别的格式。
    """
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def _fmt_items(items):
    """把多值 claim 的 items 排成一句：`污渍 rate=0.0667；尺寸超差 rate=0`。

    - key 与 field 都在时写 "key field=value"：读者得知道这个数是哪种口径
      （rate 是比例、count 是条数），不然 0.0667 到底是 6.67% 还是别的只能猜；
    - 只有 key 时写 "key=value"；值为空的项只写 key（例如 {"key": "光源"}）；
    - 非 dict 的项跳过：一条脏数据不该让整段渲染挂掉。
    """
    if not isinstance(items, list):
        return ""
    parts = []
    for it in items:
        if not isinstance(it, dict):
            continue
        key = str(it.get("key") or "").strip()
        field = str(it.get("field") or "").strip()
        val = it.get("value")
        head = f"{key} {field}".strip()
        if not head:
            if val is None:
                continue
            parts.append(_fmt_num(val))
        elif val is None:
            parts.append(head)
        else:
            parts.append(f"{head}={_fmt_num(val)}")
    return _ITEM_SEP.join(parts)


def _render_claims(doc):
    """把结构化结论渲染成人话，供 UI 显示和评测关键词匹配。

    ref 为空的数字后面补 [无出处]——这是"标灰"唯一真正落地的地方：
    标记必须跟着数字走，只记在报告里等于没标。
    """
    parts = []
    concl = str(doc.get("conclusion") or "").strip()
    if concl:
        parts.append(concl)
    for c in doc.get("claims") or []:
        if not isinstance(c, dict):
            continue
        t = str(c.get("text") or "").strip()
        if not t:
            continue
        # 出处标记要跟着这句话走。只记在报告里，用户看到的就是一个没有出处的数字——
        # 而"看得到出处"才是这套契约对用户的全部意义。
        # 标的是工具名不是编号：用户看到 [inspect_device] 能直接对上是哪次查询，
        # 看到 [7] 还得自己去数第七次调了哪个工具。
        ref = str(c.get("ref") or "")
        m = _REF_PAT.match(ref)
        if m:
            # 带指纹的连指纹一起显示：同一工具查了两次，光写工具名
            # 用户还是分不出这句话出自按工位那次还是按缺陷那次。
            mark = f"[{m.group(1)}{m.group(2) or ''}]"
        elif "ref" not in c:
            # 字段整个漏了。用户看到的字必须和「自己写了 null」不同：
            # 前者是他没按格式交代，后者是他明确说了「这个数没有出处」。
            # 判据层已经把两者分进两个桶（ref_absent 判死 / unsourced 标灰），
            # 渲染层再合并回去，等于报告和正文各说一套。
            mark = "[没写出处]"
        elif not ref:
            mark = "[无出处]"
        else:
            mark = "[出处格式错]"
        # items（多值 claim）也必须落进正文。2026-12-01 A4 第 2 轮实测：模型把
        # 「污渍 / 尺寸超差 / 凹坑」三个率写成一条 text + items，渲染后正文只剩
        # 「其余缺陷类型误判率明显低」——契约层（_verify_claims 的 multi_ok）
        # 全绿、fact_refs 14 条，用户和落点判据（req_miss）却都看不到这三个类型名。
        # 渲染层吞掉 items，等于系统内部有证据、对人却没有结论。
        # 值原样打印、不做单位换算：换算是模型的责任（它写在 text 里），
        # 渲染层只保证"结构里给了的，正文里也看得到"，不替模型解释。
        # 失效条件：items 里出现嵌套结构（区间、子数组）时这套 "key field=value"
        # 表达不了，届时要改成子行渲染，不能继续拼在一行。
        body = t
        items_txt = _fmt_items(c.get("items"))
        if items_txt:
            body = f"{body}（{items_txt}）"
        parts.append(f"- {body}{mark}")
    for a in doc.get("advice") or []:
        a = str(a).strip()
        if a:
            parts.append(f"* {a}")
    return "\n".join(parts)


def _new_stats():
    """校验统计的空壳。verify 正式判定用它，check 预判也用它。

    抽出来是因为 check 需要在**不落正式统计**的前提下跑一遍 _verify_claims：
    它只想知道"会不会失败"，判完就丢。两边各写一份默认键，迟早有一边少了
    某个 key，然后在某个分支里 KeyError——而那个分支恰好只在真跑时才进。
    """
    return {"qty": 0, "pct": 0,
            # 分母：值得核出处的 claim 条数。
            # 含数值型、多值型、区间型、引文型；不含纯定性断言（没有可核的值）。
            # 引文型以前不计入，导致它没给 ref 时 unsourced 涨而分母不动。
            "cited_ok": 0,          # 引用成立（= path_ok + 引文核对通过，保留旧名给汇总用）
            "cited_path": 0,        # 走的是字段路径
            # cite_oob  引的工具在本轮视野内没有返回（多为上下文裁剪所致）→ 标灰放行
            "cite_oob": 0,
            "path_ok": 0, "path_bad": 0, "path_miss": 0,
            # path_ok 的成色三分（D-26）。原来一个键同时装"逐字抄对"和"1% 容差内",
            # 于是"出处率 96.5%"说不清有多严。三分之后恒等式必须成立：
            #     path_ok == path_exact + path_near + path_other
            # 单测钉这条恒等式——它验的是"没漏",不是"分得对"。
            # path_exact  数值/文本与字段值同口径严格相等（浮点容 1e-9）
            # path_near   靠 1% 容差过的：差得动，但没超过 _num_tol
            # path_other  压根没有"值相等"这回事：定性 / 区间 / 多值配对
            "path_exact": 0, "path_near": 0, "path_other": 0,
            # json_bad  模型没按 claims 契约输出 → 整条无法核验，判失败
            # unsourced claim 的 ref 写了 null（有数字、没出处）→ 标灰放行
            # ref_absent claim 里**整个没有 ref 这个 key**（连 null 都没写）→ 判失败。
            #            和 unsourced 分开计：写 null 是模型承认「这个数没有出处」，
            #            缺 key 是没按契约输出；前者是诚实的空白，后者是违约。
            #            以前为什么看不见：`c.get("ref")` 把三种情况（缺 key / null /
            #            空串）压成同一个 None，于是「整条漏写字段」从来没被计过数，
            #            报告上既不红也不灰——洞就是这样藏住的。
            # ref_bad   ref 格式错，或引用的那条证据不是结构化返回
            # cite_cut  那条证据返回体过大被压缩，字段没保留 → 放行标灰
            # json_fixed 结论 JSON 里值内裸引号被修好了，校验照常进行
            "json_bad": 0, "unsourced": 0, "ref_bad": 0, "cite_cut": 0,
            "ref_absent": 0,
            "json_fixed": 0,
            # json_parse_fail  判据入口自己解析不出来（有内容、解不出 claims）。
            # 和 json_bad 分开：json_bad 是"模型没按契约写"，
            # 这条是"判据没读懂模型写的"。混成一个数，修错地方都不知道往哪修。
            "json_parse_fail": 0,
            # derived_ok   ref 为空但给了算式，重算对得上 —— 算出来的数，可验
            # derived_bad  ref 为空、给了算式，但算错了 —— 这是真错，判失败
            "derived_ok": 0, "derived_bad": 0,
            # range_ok   区间 claim，两端都能在 ref 指向的那段原文里找到
            # range_bad  区间 claim 但撑不住：ref 指着数值字段，或端点不在该原文里
            "range_ok": 0, "range_bad": 0,
            # ref_ambiguous  同一工具本轮按多种参数各调过，ref 又没写参数指纹，
            #                模型引的可能是另一组的同一个字段——判据不知道指哪次。
            #                这类仍计入失败（伪引用不能放行），但和"值对不上"分开计，
            #                否则报出来的数字会指向错误的地方（实测 A2：报 0.0667≠36.36%，
            #                看着像模型算错，实际是拿 defect_type 那次的候选去比 station）
            "ref_ambiguous": 0,
            # shape_off  ref 指向数组/结构，而 claim 是单值——**判据核不了**，
            #            不等于模型写错了。与 cite_locate_off 分开计（D-59）：
            #            前者是"形状装不下、无从核对"，后者是"值确实在、只是指偏一行"。
            #            两者都不否决 pass，但都要数出来（靠 cite_floor 兜底）。
            "shape_off": 0,
            # index_ref  ref 用 `[n]` 下标指到记录里，且**值核对了**（path_ok 那一支）。
            #            只计数、不判死：它记录的是"这份结论还在用位置当身份"。
            #            批 2 把契约改成内容键后，这个数应当往下掉——它是那条路
            #            有没有用的证据，不是罚单。若它掉不下来，说明模型换了写法
            #            但没学会，问题在 prompt 不在判据（D-60）。
            "index_ref": 0,
            # ref_dup_key  `{字段=值}` 命中多条记录：取第一条只是实现细节，
            #            不构成"模型指对了谁"。判硬，但单列——修法是换一个唯一的值
            #            或改用 items，不是去查数编没编（D-60 批 1）。
            "ref_dup_key": 0,
            # multi_ok   多值 claim（items 数组）：每条「标识+数值」都在返回里找到了对应记录
            # multi_bad  多值 claim 但至少一条配不上：值不在那条记录里，或记录里没这个 key
            "multi_ok": 0, "multi_bad": 0,
            # qual_ok        定性 claim（没有数字、没有 items、没有引文）：ref 指得到
            # qual_bad       定性 claim 但 ref 指不到——没有值可比时，ref 是唯一凭据
            # qual_unsourced 定性 claim 没写出处 → 标灰不判死（同"有数字没出处"）
            "qual_ok": 0, "qual_bad": 0, "qual_unsourced": 0,
            # quote_ok   引文型 claim：模型抄的原文确实在 ref 指向的那段里
            # quote_bad  引文型 claim 但抄错了：原文里找不到这句话
            # bare_conclusion  结论里写了数字、claims 为空 → 没有一个数字可核验
            # svc_fail   整理答案那步模型调用失败：形状合法但内容是半成品
            # ev_mismatch  check 预判用的证据条数 与 verify 终审时的不一致
            #              → check 是拿一批证据放行的、verify 是拿另一批判死的。
            #              程序口径自相矛盾，不是模型的问题，所以只记不判死。
            "quote_ok": 0, "quote_bad": 0, "bare_conclusion": 0,
            "svc_fail": 0, "ev_mismatch": 0}


def _norm_quote(s):
    """比对引文时抹掉排版差异，不抹内容。

    抹空白和全角半角是必须的：模型抄中文原文时，空格和标点全半角最容易漂，
    这类漂移不代表"这句话不在原文里"。但只到这一步——连用词、语序都能抹的话，
    那就不叫核对了。
    """
    s = re.sub(r"\s+", "", str(s))
    for a, b in (("，", ","), ("。", "."), ("；", ";"), ("：", ":"),
                 ("（", "("), ("）", ")"), ("“", '"'), ("”", '"'),
                 ("【", "["), ("】", "]")):
        s = s.replace(a, b)
    return s


def _verify_quote(c, text, quote, by_tool, stats, blocked, misquoted, fails=None):
    """引文型 claim：模型说"这段原文在这个片段里"，程序回原文核对。

    数字型 claim 问的是"这个数在不在这个字段"，引文型问的是"这句话在不在这份原文"。
    后者才是 knowledge 类结论的主要风险：不是数字编了，而是「手册规定 X」这句话
    手册根本没写——它连数字都可能是对的，只是出处是假的。

    允许引多段：Anthropic 的做法是模型只给位置、程序去文档里切，所以 cited_text
    永远正确；我们让模型自己抄，就必须接受它引两处的情况。按省略号/换行拆开，
    每一段都必须真是原文——引多段可以，编一段不行。

    fails：失败明细列表。misquoted 里那条是"给人看的句子"，fails 里那条是
    "给程序分类的记录"。两处必须是同一次决定——所以统一走 _fail()，
    而不是在两个地方各写一遍。
    """
    def _fail(code, msg, soft=False):
        """记一条失败。soft=True 只进明细（fails），不进 misquoted。

        分工：misquoted 是"会否决 pass"的那一栏，只装硬类（值真不在任何候选、
        字段取不到、格式错）。软类（值对、定位偏）必须能被读到，但不能否决——
        否则同一个正确答案，多写一句出处就红、不写就绿（M2 的 2255/2333 两轮就是这么分的）。
        软类走 fails 明细，由 eval 端单列成 cite_locate_off，不进 semantic_ok。
        """
        if not soft:
            misquoted.append(msg)
        if fails is not None:
            fails.append({"code": code, "note": msg})

    # 缺 key 与写了 null 是两件事（口径见 _new_stats 里 ref_absent 那段）。
    # 引文型也必须显式写 ref：没有它，这段原文根本没法定位，「引用」只剩一句自称。
    if "ref" not in c:
        stats["ref_absent"] += 1
        _fail("ref_absent",
              f"{text or quote[:40]}（这条 claim 没有 ref 字段：没有出处要显式写 null，"
              f"漏写等于没按契约输出）")
        return
    ref = c.get("ref")
    if not ref:
        stats["unsourced"] += 1
        blocked.append(text or quote[:40])
        return
    m = _REF_PAT.match(str(ref))
    if not m:
        stats["ref_bad"] += 1
        _fail("ref_format", f"{text}（出处格式错:{ref}，应写 工具名#字段路径）")
        return
    tool, sig_g, path = m.group(1), (m.group(2) or ""), m.group(3)
    sig = sig_g[1:-1] if sig_g else ""
    cands = by_tool.get(tool)
    if not cands:
        if tool in TOOL_IMPLS:
            stats["cite_oob"] += 1
            blocked.append(f"{text}（{tool} 的返回不在本轮可见范围）")
        else:
            stats["ref_bad"] += 1
            _fail("tool_unknown", f"{text}（出处写了不存在的工具名 {tool}）")
        return

    # 指纹只收窄不排除：匹配不上可能是被裁，可能是抄错参数，
    # 两种情况都不该在这里判死；抄错参数的那条，下面的"原文必须在里面"会抓住它。
    if sig:
        narrowed = [c for c in cands if _sig_matches(sig, c.get("sig"))]
        if narrowed:
            cands = narrowed

    # 引文可以在该工具的任一条返回里出现——同一工具多次调用时，
    # 模型记不住"是第几次"，但它抄的那段原文只可能来自其中一次。
    # 所以收集所有候选，逐条试"整段引文都在里面"，任一命中即成立。
    # 只取第一条含该字段的返回就 break，会把"搜了两次手册"变成必然误判。
    hits = []
    any_truncated = False
    for cand in cands:
        obj = _load_obj(cand)
        if obj is _MISS:
            continue
        g = _get_path(obj, path)
        if g is _MISS:
            if cand.get("truncated"):
                any_truncated = True
            continue
        hits.append(g)

    if not hits:
        if any_truncated:
            stats["cite_cut"] += 1
            blocked.append(f"{text}（{tool} 返回体过大已压缩，该字段未保留）")
        else:
            stats["path_miss"] += 1
            _fail("path_missing", f"{text}（{tool} 的返回里没有字段 {path}）")
        return
    if not any(isinstance(g, str) for g in hits):
        # 引文必须有原文可核。ref 指到一个数值，就没有"原文"这东西可引。
        stats["quote_bad"] += 1
        _fail("ref_not_text", f"{text}（ref 指向的不是原文，撑不住一句引文）")
        return
    segs = [s for s in re.split(r"…+|\.{3,}|\n", quote) if s.strip()]
    for g in hits:
        if not isinstance(g, str):
            continue
        if not [s for s in segs if _norm_quote(s) not in _norm_quote(g)]:
            stats["quote_ok"] += 1
            # 引文核对通过也是"可核验"，和数值型指到字段等价，必须进分子。
            # 不进分子的话，引文型只在失败时才动分母，覆盖率会被单边拉低。
            stats["cited_ok"] += 1
            return
    stats["quote_bad"] += 1
    first = next(g for g in hits if isinstance(g, str))
    bad = [s for s in segs if _norm_quote(s) not in _norm_quote(first)]
    _fail("quote_not_found", f"{text}（引文在 {tool}#{path} 里找不到：{bad[0][:28]}）")


def _match_item(item, arr, unit):
    """一条「标识 + 数值」是否能在数组的某条记录里对上。

    这不是"值在数组里出现过"，是"这个值属于这条记录"。差别在 H1 那种形状下是决定性的：
    三个日期三个亮度值 —— 85/80/65 可能各自都在数组里，但配错日期就说明模型没在读数据，
    只是在凑数字。子串匹配 key 是因为模型通常只写日期（"2025-03-12"），
    而 ts 是完整时间（"2025-03-12 09:00:00"）。

    field 省略时，在记录里找任一数值字段等于 value——用于模型不确定字段名的场景；
    指定了 field 就只比那一个，避免"漂移 0.064 对上了 px 也 0.064 的另一条"这种串位。
    """
    if not isinstance(item, dict):
        return False
    val = item.get("value")
    if val is None:
        return False
    key = str(item.get("key") or "").strip()
    field = str(item.get("field") or "").strip()

    def _key_hit(e):
        """这条记录是不是 item 说的那条。

        模型常把章节号一起写进 key（"厂商手册 4.1"），而记录里只有 doc_type
        "厂商手册"。原来只做整串子串匹配，于是对不上就报"这条记录不存在"——
        读起来像编造，实际是它抄多了一个小节号。折中：整串先试，不行再按空白
        切段、要求每一段都落在同一个字段里。既不放过真错配，也不因为多写一节判死。
        """
        if not key:
            return True
        if any(isinstance(v, str) and key in v for v in e.values()):
            return True
        parts = [p for p in key.split() if p]
        if len(parts) > 1:
            # 片段常落在不同字段：机构名在 doc_type、章节号在 section。
            # 要求"每一段都能在这一条记录里找到"，但不必挤在同一个字段。
            strs = [v for v in e.values() if isinstance(v, str)]
            return all(any(p in v for v in strs) for p in parts)
        return False

    for e in arr:
        if not isinstance(e, dict):
            continue
        if not _key_hit(e):
            continue
        if field:
            g = e.get(field)
            if g is not None and _value_match(val, g, unit):
                return True
            continue
        if any(isinstance(v, (int, float)) and not isinstance(v, bool)
               and _value_match(val, v, unit) for v in e.values()):
            return True
        # 文本值（"通过"/"告警"）：items 不是只能配数字。
        # 原来只比数值字段，模型写「六次标定结果均为通过」就 6/6 全判错——
        # 它抄的是原文，只是那一位不是数。
        if isinstance(val, str) and _as_num_claim(val) is None:
            if any(isinstance(v, str) and _norm_quote(val) == _norm_quote(v)
                   for v in e.values()):
                return True
    return False


def _verify_claims(doc, ev, stats, blocked, misquoted, fails=None):
    """按 claim 逐条校验：一个数字一条，各自带 ref。

    这条路把「引用」从文本解析搬到结构字段，所以三类老毛病结构性消失：
      span      一句三个数字共用一个锚点 —— 想写三个就必须写三条 claim
      写错/没写 混在同一个解析失败里 —— ref 空是没写，ref 指不到是写错
      标灰看不见 只能记在报告里     —— 渲染时把标记跟在数字后面

    fails：失败明细。stats 是 33 个计数字段，半年后加一类失败就得再加一个 key，
    而 key 加完没有人会回头去改 eval / 报告 / UI 的读数——它就慢慢变成第二个 state。
    明细列表不一样：每项 {code, note}，加一类失败只是多一种 code，读的人不用改。
    两处必须同一次决定，所以走 _fail()，不在两个地方各写一遍。
    """
    def _fail(code, msg, soft=False):
        """记一条失败。soft=True 只进明细（fails），不进 misquoted。

        分工：misquoted 是"会否决 pass"的那一栏，只装硬类（值真不在任何候选、
        字段取不到、格式错）。软类（值对、定位偏）必须能被读到，但不能否决——
        否则同一个正确答案，多写一句出处就红、不写就绿（M2 的 2255/2333 两轮就是这么分的）。
        软类走 fails 明细，由 eval 端单列成 cite_locate_off，不进 semantic_ok。
        """
        if not soft:
            misquoted.append(msg)
        if fails is not None:
            fails.append({"code": code, "note": msg})

    # 证据按工具名建索引。档 C 之后 ref 是"工具名#字段路径"，
    # 同一个工具在一轮里可能调两次，所以每个工具对应一个列表而不是单条。
    # 校验时逐条尝试，任一命中即算引用成立——模型引的是"那次返回里的这个字段"，
    # 不要求它同时记得是第几次调用。
    by_tool = {}
    for e in ev:
        t = e.get("tool")
        if t:
            by_tool.setdefault(t, []).append(e)

    # 把数字全塞进 conclusion、claims 给空数组——这条通道刚被发现。
    # 后果不是判错，是"什么都不判"：qty=0，报告上既不红也不绿，和刚撤掉的豁免
    # 属于同一类洞，只是这次是从另一侧开的。结论里写了数字，就必须有一条 claim
    # 去认领它；claims 为空而 conclusion 干净（如 lookup 的"不做根因判断"）不算。
    claims = doc.get("claims") or []
    if not claims:
        bare = re.findall(r"\d+(?:\.\d+)?",
                          _IDENT_RE.sub(" ", str(doc.get("conclusion") or "")))
        if bare:
            stats["bare_conclusion"] = 1
            _fail(
                "bare_conclusion",
                f"结论里写了数字（{'、'.join(bare[:5])}）但 claims 为空，没有一个能被核验"
            )

    for c in claims:
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "").strip()
        unit = str(c.get("unit") or "").strip()
        v = c.get("value")
        quote = str(c.get("quote") or "").strip()
        if v is None and quote:
            # 引文型：没有数字，但有它声称抄来的原文，回原文核对。
            # 先计 qty 再判——引文型也是"一条需要出处的断言"。
            # 以前 qty 只在下面累加，导致引文没 ref 时 unsourced 涨而分母不动，
            # unsourced/qty 能算出超过 100% 的数。
            stats["qty"] += 1
            _verify_quote(c, text, quote, by_tool, stats, blocked, misquoted, fails)
            continue
        # 多值型：`value` 为空但有 items，交给下面的 items 分支逐条配对
        items = c.get("items")
        has_items = isinstance(items, list) and bool(items)
        # 定性型：没有数字、没有 items、没有引文。
        # 以前这里直接 continue —— 等于这句话判据完全不看，连 ref 都不校验。
        # 可没有值可以核的时候，ref 恰恰是唯一凭据：这句话说的是哪个工位、
        # 哪条记录、哪次标定，全在 ref 里。所以它要往下走完整的路径检查，
        # 只是到了比值那一步停下（没有值可比）。
        qual = (v is None and not has_items)
        if not qual:
            stats["qty"] += 1
            if unit == "%":
                stats["pct"] += 1

        # 同一道关，数值型 / 多值型 / 区间型 / 算式型都过：
        # 判「字段在不在」而不是「值是什么」，所以必须放在下面所有分支之前——
        # 只写在 derived 分支里就只覆盖算式型，漏写的声明会顺着「没 ref」这条路
        # 静默滑进 unsourced，等于这条闸只关了一半。
        if "ref" not in c:
            stats["ref_absent"] += 1
            _fail("ref_absent",
                  f"{text or '（空）'}（这条 claim 没有 ref 字段：没有出处要显式写 null，"
                  f"漏写等于没按契约输出）")
            continue
        ref = c.get("ref")
        if not ref:
            if qual:
                # 定性断言没写出处：和"有数字没出处"同性质——提供了无法核验的
                # 断言，但没说假话。标灰不判死，否则纯推理型 claim 就没法写了。
                stats["qual_unsourced"] += 1
                blocked.append(text or "（空）")
            else:
                # 没有 ref 不等于编的：模型自己算的比值/差值本来就没有字段可指。
                # 给它一条"交算式就能验"的路。否则它只会学会不写算式、
                # 把数字留在结论里——问题没消失，只是从"可查"退化成"查不到"。
                # D-68：区间是两个数，一条算式只能重算下界，上界无人核
                # （实测探针 d67_probe2：上界编造 99% 也曾通过）。给了算式却只核一半 =
                # 把未核验的断言当已核验放行，判死；正路是 D-67 P2⑤ 拆两条端点标量，
                # 各带各的 ref 或算式。完全没算式仍走 unsourced 标灰（预测区间老路不变）。
                # 失效条件：_verify_derived 将来支持多值重算时，本禁令应同步解除。
                if c.get("value_max") is not None and _derive_expr(c, text):
                    stats["range_bad"] += 1
                    _fail("range_derived_single",
                          f"{text}（区间 ref null 加单算式：算式只核下界 {v}，"
                          f"上界 {c.get('value_max')} 无人核；拆成两条端点标量 claim，"
                          f"各带 ref 选择器或各自的算式）")
                    continue
                d_ok, d_why = _verify_derived(c, text, v, unit)
                if d_ok:
                    stats["derived_ok"] += 1
                elif d_why:
                    stats["derived_bad"] += 1
                    _fail("derived_wrong", f"{text}（{d_why}）")
                else:
                    stats["unsourced"] += 1
                    blocked.append(text or str(v))
            continue

        m = _REF_PAT.match(str(ref))
        if not m:
            stats["ref_bad"] += 1
            _fail("ref_format",
                  f"{text}（出处格式错:{ref}，应写 工具名#字段路径，如 inspect_device#profile.maintenance_cycle_days）")
            continue
        tool, sig_g, path = m.group(1), (m.group(2) or ""), m.group(3)
        sig = sig_g[1:-1] if sig_g else ""

        # 按工具名找，不按编号找。编号是位置：_ctx_window 裁掉前几轮之后，
        # 同一份证据的编号不变，但模型看不见它了——然后它会自己补一个"第 1 条"。
        # 工具名是身份，第几轮调都叫同一个名字，裁剪不影响它。
        cands = by_tool.get(tool)
        if not cands:
            if tool in TOOL_IMPLS:
                # 工具真实存在，只是它的返回被裁出了本轮视野
                stats["cite_oob"] += 1
                blocked.append(f"{text}（{tool} 的返回不在本轮可见范围）")
            else:
                # 工具名根本不存在：这是编的出处，和"裁剪"不是一回事
                stats["ref_bad"] += 1
                _fail("tool_unknown", f"{text}（出处写了不存在的工具名 {tool}）")
            continue

        # 合并成一个工具之后，"这一面本轮没查"与"字段名写错"必须分开：
        # 只查了 profile、claim 却引 light.brightness_history，那是本轮视野里
        # 根本没有这块返回（标灰放行），不是模型编了字段（判死）。
        aspect = path.split(".", 1)[0] if "." in path else ""
        if aspect in _ASPECTS and not any(
                isinstance(_load_obj(x), dict) and aspect in _load_obj(x)
                for x in cands):
            stats["cite_oob"] += 1
            blocked.append(f"{text}（{tool} 本轮没查 {aspect} 这一面）")
            continue

        # 参数指纹优先：模型写了 `inspect_device{group_by=defect}#defect...`，
        # 就只在"按缺陷分组那次"的返回里找，不再和"按工位那次"混着比。
        #
        # 注意这里**只收窄、不排除**：指纹匹配不上时退回全部候选，按值继续判。
        # 因为匹配不上有两种可能——那次调用被裁出窗口（不该判死），
        # 或者模型把参数抄错了（真错，但值对不上照样会被下面的值比较抓住）。
        # 若在这里直接判 cite_oob，第二种会被当成第一种放过，反而开了条新口子。
        # 收窄逻辑抽到 _narrow_by_sig：index_ref_fixes 推荐写法时要用同一套。
        cands = _narrow_by_sig(cands, sig)

        # 同一工具多次调用：把所有取得到该字段的返回都收集起来，
        # **再逐个比 value**。只在"取得到"这一步 break，等于拿第一条返回的值
        # 去比模型引的第二条（实测：手册搜了两次，第一条讲标定周期、
        # 第二条讲漂移上限，ref 写一次 search_manual#chunks[0].text 就比错了）。
        hits = []
        any_truncated = False
        # dups 收集"选择器命中多条"的证据。判据在这里只充当记录员：
        # `{key=污渍}` 落在两条记录上时，_get_path 取第一条，值可能恰好对——
        # 但"对"是运气，不是模型指对了。这类必须当场判，不能等到比值那一步。
        dups = []
        for cand in cands:
            obj = _load_obj(cand)
            if obj is _MISS:
                # 不该发生：_payload 已保证输出永远是合法 JSON（超限时降级成
                # _payload_overflow 包装对象）。真到了这里说明有别处写坏了证据。
                continue
            g = _get_path(obj, path, dup_out=dups)
            if g is _MISS:
                if cand.get("truncated"):
                    any_truncated = True
                continue
            hits.append(g)

        if not hits:
            # 证据被压缩装不下时，字段本身可能就没送进来。这时模型写的路径
            # 也许完全正确，只是那条证据里已经没有它 —— 判模型写错是误判。
            # 和"字段真不存在"分开：前者放行标灰，后者判失败。
            if any_truncated:
                stats["cite_cut"] += 1
                blocked.append(f"{text}（{tool} 返回体过大已压缩，该字段未保留）")
            elif qual:
                # 定性 claim 的 ref 取不到：这句断言就悬空了，没有东西能说明
                # 它针对哪条记录。单独计数——数值路径缺失和定性出处缺失，
                # 一个是"数字没出处"，一个是"结论没落点"，修法完全不同。
                stats["qual_bad"] += 1
                _fail(
                    "qual_ref_missing",
                    f"{text}（定性结论的出处 {tool}#{path} 取不到，"
                    f"无法核对这句话针对哪条记录）")
            else:
                stats["path_miss"] += 1
                # 必须带上工具名。只写"字段不存在:xxx"，读起来就是"模型编了个
                # 不存在的字段"，第一反应会去改 prompt；但这一类的成因可能是
                # 引错了工具，也可能真是字段名错——两种修法完全不同，
                # 文案里必须能分开。
                _fail("path_missing", f"{text}（{tool} 的返回里没有字段 {path}）")
            continue

        # 选择器重复指认：`{key=污渍}` 在数组里命中 N>1 条，取第一条只是实现细节，
        # 不是"模型指对了那一条"。判硬——和"值不在任何候选里"同级，
        # 因为判据确实核不了它指的是谁（这正是内容键要解决的问题本身，D-60）。
        if dups:
            k, v, n = dups[0]
            stats["ref_dup_key"] += 1
            _fail(
                "ref_dup_key",
                f"{text}（ref 的选择器 {{{k}={v}}} 在 {tool}#{path} 命中 {n} 条记录，"
                f"不构成唯一指认：换一个在这个数组里唯一的值，或改用 items 逐条配对）")
            continue

        # 下标占比的计数只在"引用站住了"的两支里加（qual 分支、值比对成功分支）——
        # 取到字段但值对不上（A6 那种指错行）不算"身份用对了"，计在这里会虚高。
        if qual:
            # 定性 claim：ref 指得到就算站住，不比较值。
            # 计入 path_ok 是刻意的——它的语义是"引用路径成立"，
            # 定性也在引用，只是没有值可比。不记进去，报告上"可追溯"的比例
            # 就只覆盖数字部分，定性那半截是隐形的。
            stats["qual_ok"] += 1
            stats["path_ok"] += 1
            stats["path_other"] += 1   # 没有值可比，不算 exact 也不算 near
            if _PATH_IDX.search(path):
                stats["index_ref"] += 1
            continue

        # ---- 多值 claim：一条 claim 装 N 个「标识 + 数值」对 ----
        # H1/H3 的形状：三个日期三个亮度值、四次标定四个漂移值，塞进一条 claim，
        # ref 指整个数组。旧结构只能装一个 value，模型只好把数组当 ref、把值写在文本里，
        # 判据拿 list 跟 float 比，一律 path_bad——可模型并不总是编数，
        # 它只是没有地方放"这个值属于哪条记录"。
        #
        # 这里要求的是**配对成立**，不是"值在数组里出现过"。区别在 H1 上很具体：
        # 85/80/65 可能都在数组里，但配错日期就说明没在读数据，只是在凑数字。
        if has_items:
            arrs = [g for g in hits if isinstance(g, list)]
            if not arrs:
                stats["multi_bad"] += 1
                _fail("items_not_array",
                      f"{text}（items 要求 ref 指向数组，实际指向 {hits[0]}，不是多值字段）")
                continue
            # 多个候选数组逐个试，取对得最多的那个。模型引的是"那次返回里的这条记录"，
            # 不是"第几个数组"；指纹收窄不到时是判据自己分不清是哪次调用，
            # 不能让"分不清"变成"模型编数"。
            best_bad, arr = None, None
            for a in arrs:
                b = [it for it in items if not _match_item(it, a, unit)]
                if best_bad is None or len(b) < len(best_bad):
                    best_bad, arr = b, a
            bad = best_bad
            if not bad:
                stats["multi_ok"] += 1
                stats["path_ok"] += 1
                stats["path_other"] += 1   # 多值配对成立，但不是"一个值相等"
                stats["cited_path"] += 1
                stats["cited_ok"] += 1
            else:
                stats["multi_bad"] += 1
                first = bad[0]
                k = first.get("key") if isinstance(first, dict) else first
                vv = first.get("value") if isinstance(first, dict) else None
                _fail(
                    "items_mismatch",
                    f"{text}（items 有 {len(bad)}/{len(items)} 条对不上："
                    f"{k} 对应的值不是 {vv}{unit}，或返回里没有这条记录）")
            continue

        vmax = c.get("value_max")
        if vmax is not None:
            # ---- 区间 claim：合法性完全取决于 ref 指向什么 ----
            # 这是"引用单位"那条设计在代码里的落点：
            #   ref 指文本字段（原文里就有「上升 10%-25%」）→ 这是一段可引的原文，
            #     两端都能在里面找到，属于合法引用
            #   ref 指数值字段（如 0.15）→ 这个位置只担保一个精确值。拿它担保
            #     一个区间，等于让精确位置为不精确断言背书，判失败
            # 改之前没有 value_max 这个字段，区间只能把下界塞进 value，
            # 上界根本不参与校验——"预计降到 6%~99%" 配 value=6 能全过。
            try:
                lo = float(v)
                hi = float(vmax)
            except (TypeError, ValueError):
                stats["ref_bad"] += 1
                _fail("range_endpoint", f"{text}（区间端点不是数字:{v}/{vmax}）")
                continue
            if hi < lo:
                stats["range_bad"] += 1
                _fail("range_inverted", f"{text}（区间上下界写反:{lo}>{hi}）")
                continue
            # 文本字段：两端必须同时出现。只找到一端不算——
            # 那说明另一端是模型自己补的，不是原文里的。
            # 多条候选里任一条两端都对上即成立。
            ok = any(isinstance(g, str) and _value_match(lo, g, unit)
                     and _value_match(hi, g, unit) for g in hits)
            if ok:
                stats["path_ok"] += 1
                stats["path_other"] += 1   # 区间两端都成立，没有单值可比
                stats["cited_path"] += 1
                stats["cited_ok"] += 1
                stats["range_ok"] += 1
            elif not any(isinstance(g, str) for g in hits):
                stats["range_bad"] += 1
                _fail("range_ref_numeric",
                      f"{text}（ref 指向数值字段 {hits[0]}，撑不住区间 {lo}~{hi}）")
            else:
                stats["range_bad"] += 1
                _fail("range_mismatch", f"{text}（区间 {lo}~{hi} 与该字段原文对不上）")
            continue

        if any(_value_match(v, g, unit) for g in hits):
            stats["path_ok"] += 1
            # 成色：逐字相等 / 靠容差 / 其它。恒等式 path_ok == 三个细分之和
            # 由单测钉住——它保证"拆的时候没漏"，不保证"分得对"。
            if _match_exact(v, hits, unit):
                stats["path_exact"] += 1
            else:
                stats["path_near"] += 1
            stats["cited_path"] += 1
            stats["cited_ok"] += 1
            if _PATH_IDX.search(path):
                stats["index_ref"] += 1
        else:
            # ---- 结构不匹配：ref 指着数组，claim 却是单值 ----
            # A4 就是这样：模型想把"78 属于 2024-11-08 那条记录"塞进一个 value 字段，
            # 判据只能取到整个数组，float(list) 必然失败，于是报
            # 「候选值 [{'ts': ..., 'value': 78}] 都不是 78」——读起来像编数。
            # 但判据自己知道真相：ref 是数组、claim 是单值。这句话该它说，不该让读数的人反推。
            if hits and all(isinstance(g, (list, dict)) for g in hits):
                stats["path_bad"] += 1
                n = len(hits[0]) if isinstance(hits[0], list) else 1
                # 2026-12-03（D-59）：先核"值到底在不在这个结构里"，再决定档位。
                #
                # 起因：T1 的 claim 是「最近 5 次标定结果均为通过」，value=5（次数），
                # ref 指 `calibration.records`（5 条记录）。旧代码在这一步不看值，
                # 一律报「单值 claim 装不下」并硬否决——可 5 恰好等于记录条数，
                # 那 5 条 result 也确实都是"通过"，这句话是真的。
                # 判据核不了 ≠ 模型编数，这两件事必须在报告上是两个数。
                #
                # 但也不能一律放过：如果值真的不在结构里（编了一个数），那就是
                # value_mismatch，照旧判死。所以这里递归进结构里找一遍。
                scal = _deep_scalars(hits[0])
                in_struct = any(_value_match(v, g, unit) for g in scal)
                # 聚合 claim（"最近 N 次…"）：value 是条数，与数组长度对得上。
                cnt_match = (isinstance(hits[0], list) and not isinstance(v, bool)
                             and isinstance(v, (int, float)) and len(hits[0]) == v)
                if in_struct or cnt_match:
                    stats["shape_off"] += 1
                    # 留痕：shape_off / path_bad 照加，cite_rate 照样掉。
                    # 靠"把每条 ref 都写成数组"逃避核验会让出处率跌破地板，
                    # 那时红的是 cite_floor——归因才对，不是"某一条装不下"。
                    _fail(
                        "ref_is_collection",
                        f"{text}（ref 指向数组/结构：{tool}#{path} 返回 {n} 条记录，"
                        f"值在结构里、只是 ref 指到了整体。"
                        f"这种配对请改用 items: [{{\"key\": \"<标识>\", \"value\": {v}}}])",
                        soft=True)
                else:
                    _fail(
                        "value_mismatch",
                        f"{text}（ref 指向 {tool}#{path} 的 {n} 条记录，"
                        f"没有任何一条含 {v}{unit}）")
                continue

            # "值对不上"有两种成因，修法完全不同：
            #   ① 模型真编了数               → 改 prompt / 换模型
            #   ② 它引的是另一组的同一个字段 → 让它补参数指纹
            # 判据拿得到多个候选却不知道指哪次时，报出来的是"字段值 0.0667 ≠ 36.36%"，
            # 读起来像①，实际是②。A2 就栽在这：模型查过 group_by=station 却把
            # defect_type 那次的 rate 拿去比，人得翻三个脚本才知道该改哪。
            # 条件只认"没写指纹 + 候选来自多种参数"，两种情况都不占时仍按值判。
            sigs = {cand.get("sig") for cand in cands if cand.get("sig")}
            if not sig and len(sigs) > 1:
                stats["ref_ambiguous"] += 1
                shown = ", ".join(str(g) for g in hits[:3])
                if len(hits) > 3:
                    shown += f" 等 {len(hits)} 个"
                _fail(
                    "ref_ambiguous",
                    f"{text}（引用歧义：{tool} 本轮按 {len(sigs)} 组参数各调过一次，"
                    f"ref 没写参数指纹，候选值 {shown} 都不是 {v}{unit}。"
                    f"要么补指纹指清那一次，要么这个数确实不在任何一次返回里）"
                )
            else:
                stats["path_bad"] += 1
                # 先问一句：这个值是不是就在同一容器的**别的记录**里？
                # 是的话，它不是编的，是下标指错了行——M2 写 batch[9].rate 指
                # batch[8] 的 6.67%、A1 写 groups[7] 指 groups[6]，都是这一形状。
                # 判据以前把两者压成同一个 value_mismatch（"候选值 0.1667 都不是 6.67%"），
                # 于是"答对了但出处差一格"和"凭空编一个数"在报告上是同一行。
                # 拆开的依据是 Anthropic 的 grader 分层（partial credit）：一个组件
                # 的部分失误不该把整条判成 0，但必须留下痕迹，不能消失。
                recs = _sibling_hits(cands, path, v, unit)
                # 同一条记录可能在多个候选返回里重复出现，按内容去重。
                uniq = {repr(e) for e, _arr in recs}
                if len(uniq) == 1:
                    # 不设 stats 键（cite_stats 有 key 预算，读方按 cite_fail 的
                    # code 数）；path_bad 照旧 +1，所以 cite_rate 会跟着掉。
                    # D-60 补的一层：既然值能唯一定位到一条记录，就把那条记录的
                    # 身份键写出来，让 note 能直接照着改，而不是只说"指偏了"。
                    e, arr = recs[0]
                    rid = _record_id(e, arr)
                    where = (f"它在那条记录里的 {rid[0]} 是 {rid[1]}，"
                             f"写 {tool}#{path_with_id(path, rid)} 才是唯一指认"
                             if rid else "那条记录没有能唯一定位的字段，只能按位置引")
                    _fail(
                        "cite_locate_off",
                        f"{text}（值 {v}{unit} 出现在 {tool}#{path} 的同级记录里，"
                        f"但不在所指那一行；{where}）：值对、定位偏，不计入否决",
                        soft=True)
                    continue
                if len(uniq) > 1:
                    # 值在两条以上同级记录里都出现，等于没有身份可言：
                    # 这时把任一条算作"指对了"都是运气，判软会掩盖真正的缺陷。
                    _fail(
                        "value_mismatch",
                        f"{text}（值 {v}{unit} 在 {tool}#{path} 的 "
                        f"{len(uniq)} 条同级记录里都出现，无法唯一定位到所指那一行；"
                        f"补一个能唯一定位的字段（如 key/ts），或改用 items 逐条配对）")
                    continue
                # 只报 hits[0] 会把"下标写错"读成"编数"：A1 引 groups[7] 想指 11-14
                # （那个在 groups[6]），但第一个候选数组的第 7 项恰好是另一天的 0.0，
                # 报出来就是"字段值 0.0 ≠ 17.65%"——看起来像无中生有。
                # 把候选列全，人才能看出是"指着 0.1875 说 17.65"，即下标错一位。
                shown = "、".join(str(g) for g in hits[:3])
                if len(hits) > 3:
                    shown += f" 等 {len(hits)} 个"
                _fail("value_mismatch", f"{text}（候选值 {shown} 都不是 {v}{unit}）")

    stats["cited"] = stats["cited_ok"]
    stats["ev"] = len(ev)


# ---------------------------------------------------------------------------
# 对外唯一入口
# ---------------------------------------------------------------------------
def verify_final(final_raw, final_str, ev, *, tool_names=(), svc_fail="",
                 preset_text="", check_notes=None, check_ev=None):
    """判一份结论。返回 dict，形状与 `nodes.verify` 原先返回的完全一致。

    参数刻意做成"显式输入"而不是 state：
      final_raw   结论原始形态（dict 或字符串），原样带回，不在这里改形态
      final_str   结论的字符串形态，校验与渲染都用它
      ev          本轮可见证据（调用方负责取，口径在 nodes._visible_evidence）
      tool_names  步数用尽、压根没形成结论时，兜底文案要列已执行的工具
      svc_fail    整理答案那次模型调用失败的原因，非空即"半成品"
      preset_text 节点自己排好版的文案（lookup 的表格），不要被列表渲染覆盖
      check_notes check 回环留下的提醒，并进 misquoted —— 那是"用 ref=null 换通过"这类绕法
      check_ev    check 里算过的证据条数，与 ev 不等说明两边口径错开了

    为什么 cite_oob 不判死：模型引的工具确实被调过、返回也确实存在，
    只是那一轮已经滑出可见窗口。它没编，只是引了一段自己现在读不到的东西。
    判死等于要求它记住一个程序已经从上下文里删掉的段落。
    """
    text = final_str
    no_final = False
    if not text:
        final = f"（已达取证步数上限，已执行工具：{', '.join(tool_names)}，未能形成完整结论）"
        text = final
        no_final = True
    out_final = final_raw if isinstance(final_raw, dict) else text

    blocked = []
    # 未溯源 ≠ 伪引用：前者模型明说"这个数没有直接出处"，后者是声称了出处又对不上。
    misquoted = list(check_notes or [])
    cite_fail = []
    stats = _new_stats()

    if isinstance(check_ev, int) and check_ev != len(ev):
        stats["ev_mismatch"] = 1

    parse_kind, doc, parse_why = _parse_claims_why(text)
    preset_text = str(preset_text or "").strip()
    if doc is not None:
        if doc.pop("_repaired", False):
            stats["json_fixed"] = 1
        _verify_claims(doc, ev, stats, blocked, misquoted, cite_fail)
        # 半成品只进 svc_fail，不进 misquoted：基础设施故障与"引用写错"不能混成一类，
        # 否则一次 429 会被记成模型违规（归属错，报表失真）。
        svc = str(svc_fail or "").strip()
        if svc:
            stats["svc_fail"] = 1
            cite_fail.append({
                "code": "svc_fail",
                "note": f"整理答案的模型调用失败（{svc}），这一条是半成品，不能当结论用",
            })
        rendered = preset_text or _render_claims(doc)
        return {"final": doc, "final_text": rendered, "blocked": blocked,
                "misquoted": misquoted, "cite_stats": stats, "cite_fail": cite_fail,
                "final_len": len(text)}

    # 没按契约输出：不放行。放行等于"这条没校验"，而没校验的结论被当成通过才最危险。
    stats["json_bad"] = 1
    if parse_kind == PARSE_BAD:
        # 判据入口自己坏了，不许落成"模型没写结论"，否则让模型替解析器背锅。
        stats["json_parse_fail"] = 1
        cite_fail.append({
            "code": "json_parse_fail",
            "note": f"判据解析失败（{parse_why}）：有内容但解不出 claims，这不是模型没写结论",
        })
    elif not no_final and _has_numeric_assert(text):
        msg = "结论未按 claims 契约输出，引用无法核验"
        misquoted.append(msg)
        cite_fail.append({"code": "json_bad", "note": msg})
    elif not no_final:
        # 纯文本且没有任何带单位的数值断言（典型是"台账里查不到"）：claims 为空是合理的。
        # 仍记 json_bad（契约确实没守），但不进 misquoted。
        stats["json_bad_plain"] = 1
    return {"final": out_final, "final_text": text, "blocked": blocked,
            "misquoted": misquoted, "cite_stats": stats, "cite_fail": cite_fail,
            "final_len": len(text)}
