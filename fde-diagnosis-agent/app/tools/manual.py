"""工具 5-6：手册检索（向量）/ 文档参数冲突检测。

search_manual 查的是 device_manual_chunks（设备手册），不是项目一的 doc_chunks（IQC 文档）。
check_doc_conflict 依赖 params 字段精确比对，不做正则抽数字——否则"由 85 下调至 80"会抽错。
"""

import json
import re

from ollama import embed

from app.tools.db import connect

EMBED_MODEL = "nomic-embed-text"

# 相似度下限。低于它的结果不返回，让「查不到」成为可判定的输出。
#
# 依据：2026-12-02 用 4 个 query 实测 score 分布——
#   相关问句   0.8529 / 0.8164 / 0.8127 / 0.7906 / 0.7819 / 0.7332
#   无关问句   0.6930 / 0.6841 / 0.6782 / 0.6925 / 0.6890 / 0.6662
# 两段只隔 0.04，取 0.72：略偏相关侧（宁可多给一条，也不漏），
# 但仍高于所有无关样本。相关组最低的 0.7332 是"告警码对照表 E-101"，
# 已经压到无关区间上沿——这个数不宽裕。
#
# 不加这个界时，任何问题（包括"红烧肉怎么做"）都返回满 top_k，
# 于是 `if not rows` 那个"未命中"分支在业务上从未触发过：
# 工具没有"查不到"这个状态，模型也就没有理由拒答。
# 依据 Anthropic《Writing effective tools for agents》关于错误响应的要求：
# 让调用方拿到"具体、可据以行动"的信息，而不是一个看起来成功的空壳。
#
# 失效条件（任一成立都要重测，不能沿用 0.72）：
#   换 embedding 模型（现为 nomic-embed-text）、换语料、改 chunk 切分长度。
# 这个阈值只对当前 33 个 chunk 的分布成立。
_MIN_SCORE = 0.72

# 冲突时给出参考权威顺序，但结论必须由人确认，不替用户裁定
DOC_PRIORITY = {"厂商手册": 1, "质量目标": 2, "厂内SOP": 3, "保养计划": 4, "调试记录": 5}


def _vec_literal(vec):
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def search_manual(query: str, top_k: int = 3) -> dict:
    top_k = max(1, min(int(top_k), 8))
    try:
        resp = embed(model=EMBED_MODEL, input=[query])
    except Exception as exc:
        return {"error": f"embedding 服务不可用：{exc}"}

    vlit = _vec_literal(resp["embeddings"][0])
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT source, doc_type, section, content,
                   doc_version, effective_from,
                   1 - (embedding <=> %s::vector) AS score
            FROM device_manual_chunks
            WHERE embedding IS NOT NULL
              AND 1 - (embedding <=> %s::vector) >= %s
            ORDER BY embedding <=> %s::vector
            LIMIT %s
        """, (vlit, vlit, _MIN_SCORE, vlit, top_k))
        rows = cur.fetchall()
        if not rows:
            # 区分"库是空的"和"库里有货但都不够像"。两者对模型的动作完全不同：
            # 前者是环境没准备好，后者是本题在手册里没有依据、应当明说查不到。
            cur.execute("""SELECT count(*) AS n FROM device_manual_chunks
                           WHERE embedding IS NOT NULL""")
            indexed = cur.fetchone()["n"]

    if not rows:
        if not indexed:
            return {"query": query, "chunks": [], "min_score": _MIN_SCORE,
                    "state": "index_empty",
                    "message": "手册库为空（没有已建索引的片段），不是没命中"}
        return {
            "query": query, "chunks": [], "min_score": _MIN_SCORE,
            "state": "no_match",
            "message": (
                f"未命中：{indexed} 个片段里没有一条相似度达到 {_MIN_SCORE}。"
                "这表示手册里没有能支撑这个问题的条款——"
                "不要用主题相近但说的不是一回事的条款顶替，直接说明查不到。"
            ),
        }

    return {
        "query": query,
        "chunks": [
            {
                "text": r["content"],
                "source_doc": r["source"],
                "doc_type": r["doc_type"],
                "section": r["section"],
                # NULL 表示未登记，不是"没有版本"。读的人要能区分"旧文档"
                # 和"不知道是哪版"——把后者当后者处理，比编一个版本号安全。
                "doc_version": r["doc_version"],
                "effective_from": str(r["effective_from"]) if r["effective_from"] else None,
                "score": round(r["score"], 4),
            }
            for r in rows
        ],
        # 门槛一起给出去：0.73 这个分数离 0.72 只差一点，模型该知道它勉强过线，
        # 而不是把"刚够门槛"读成"高度相关"。
        "min_score": _MIN_SCORE,
    }


def _norm_param(name):
    """参数名归一：只抹格式差，不抹语义差。

    抹空白、全角转半角、去掉尾部括号备注（"光源亮度设定（%）" → "光源亮度设定"）。
    不做同义词替换、不做拼音匹配——那一步一旦出错，会把"两个不同的参数"当成一个，
    错得比不归一化更隐蔽。
    """
    s = re.sub(r"\s+", "", str(name or ""))
    for a, b in (("（", "("), ("）", ")"), ("，", ","), ("：", ":")):
        s = s.replace(a, b)
    s = re.sub(r"\(.*?\)", "", s)
    return s


def _match_params(query, keys):
    """按"归一后相等 → 互相包含"两级找候选。

    返回 (exact, near)：
      exact  归一后完全相同（只差空格/全半角）
      near   一方是另一方的子串（"光源亮度" vs "光源亮度设定"）

    包含关系只做单向判断不够：模型既可能省略后缀（"光源亮度"），
    也可能多带限定（"产线光源亮度设定"），两边都要看。
    """
    q = _norm_param(query)
    if not q:
        return [], []
    exact = [k for k in keys if _norm_param(k) == q]
    if exact:
        return exact, []
    near = [k for k in keys
            if q in _norm_param(k) or _norm_param(k) in q]
    return [], near


def _resolve_param(query, keys):
    """决定这次该用哪个参数名去查。

    返回 (chosen, status, candidates)：

      exact       库里本来就有这个名                → 直接用
      normalized  只有一个相近名                    → 自动用它
      ambiguous   有多个相近名                      → 不猜，列出来让调用方选
      missing     一个都不像                        → 按原名查，返回可用清单

    **只在唯一候选时自动归一化。** 两个以上还自动挑一个，等于把"猜"从模型
    转移到程序——错得更隐蔽，而且调用方看不到猜的过程。
    """
    if query in keys:
        return query, "exact", []

    exact, near = _match_params(query, keys)
    if len(exact) == 1:
        return exact[0], "normalized", []
    if len(near) == 1:
        return near[0], "normalized", []
    if len(near) > 1:
        return query, "ambiguous", near
    return query, "missing", []


def _conflict_for_one(param_name, keys, cur):
    """单个参数的冲突检测。

    返回形状与单参数时代逐字段一致——旧调用方读的是 has_conflict / conflicts，
    多参数入口在只传一个名字时直接把它返回出去，对外契约不变。
    """
    chosen, status, candidates = _resolve_param(param_name, keys)

    cur.execute("""
        SELECT source, doc_type, section, params, doc_version, effective_from
        FROM device_manual_chunks
        WHERE params ? %s
        ORDER BY source
    """, (chosen,))
    rows = cur.fetchall()

    if not rows:
        # 参数名没命中时把可用参数列出来，让模型能改名重查，而不是直接放弃
        if status == "ambiguous":
            message = ("该参数名有几个相近的候选，请用其中一个重查"
                       f"：{'、'.join(candidates)}")
        else:
            message = "该参数名未在任何文档中出现，请改用可用参数名重查"
        return {
            "param_name": param_name,
            "has_conflict": False,
            "message": message,
            "available_params": keys,
            "suggestions": candidates if status == "ambiguous" else [],
        }

    values = [
        {
            "source": r["source"],
            "doc_type": r["doc_type"],
            "section": r["section"],
            "value": (r["params"] or {}).get(chosen),
            # 版本与生效日跟着取值一起走。少了它们，"哪个新"这个问题
            # 只能靠 doc_type 的权威顺序代替回答，而那是另一回事。
            "doc_version": r["doc_version"],
            "effective_from": str(r["effective_from"]) if r["effective_from"] else None,
        }
        for r in rows
    ]

    distinct = {v["value"] for v in values if v["value"] is not None}
    has_conflict = len(distinct) > 1

    authoritative = None
    if has_conflict:
        authoritative = min(values, key=lambda v: DOC_PRIORITY.get(v["doc_type"], 9))["doc_type"]

    # 按生效日排出的"最新那份"，独立于按类型的排序。
    # 全为 NULL 时给 None——不是"并列最新"，是"这件事没法判"。
    dated = [v for v in values if v["effective_from"]]
    latest_by_date = None
    if dated:
        latest_by_date = max(dated, key=lambda v: v["effective_from"])["doc_type"]

    # 冲突说明按实际取值分组来写。
    # 原来这里写死"两类文档取值不同"，而 values 可能来自四份文档
    # （厂商手册 / 厂内SOP / 保养计划 / 质量目标）——四行摆在那里、句子却说"两类"，
    # 模型读到的冲突规模就是错的。依据 Anthropic《Writing effective tools for
    # agents》的 "return only high signal information"：不给低信息的枚举，
    # 也不给与实际数据不符的固定措辞。
    conflict_note = "各文档取值一致"
    if has_conflict:
        by_value = {}
        for v in values:
            if v["value"] is None:
                continue
            by_value.setdefault(str(v["value"]), []).append(v["doc_type"])
        missing_docs = [v["doc_type"] for v in values if v["value"] is None]
        detail = "；".join(
            f"{val}（{'、'.join(types)}）" for val, types in by_value.items()
        )
        conflict_note = (
            f"存在冲突：{len(by_value)} 种取值——{detail}。"
            "取证时不要自行挑选一个继续用，须说明冲突并请人工确认以哪份为准。"
        )
        if missing_docs:
            # 没给出该参数的文档同样影响判断：它意味着"以哪份为准"这件事
            # 在文档层面上并不完整，模型不该默认剩下那份就是对的。
            conflict_note += (
                f"另有 {len(missing_docs)} 份文档未给出该参数"
                f"（{'、'.join(missing_docs)}）。"
            )
        # 时间维度必须单独交代，不能并进上面那句"请人工确认"就算完：
        # 读者要知道的下一件事是"凭什么判"——按类型排还是按日期排。
        undated = [v["doc_type"] for v in values if not v["effective_from"]]
        if undated:
            # 同一类型可能有多条记录（两条调试记录各说一个值），
            # 列名字去重、说数量说条数——否则句子会写"4 份（…、调试记录、调试记录）"。
            names = list(dict.fromkeys(undated))
            conflict_note += (
                f"其中 {len(undated)} 条记录未登记生效日（{'、'.join(names)}），"
                "这部分无法按新旧比较；"
            )
        if latest_by_date and authoritative and latest_by_date != authoritative:
            conflict_note += (
                f"按类型最权威的是「{authoritative}」，按生效日最新的是「{latest_by_date}」——"
                "两者指向不同文档。这不是笔误：类型权威性与时间权威性在这里冲突，"
                "必须人工确认以哪份为准，不能默认新的或旧的。"
            )
        elif not latest_by_date:
            conflict_note += (
                "全部相关文档都没有生效日，因此没有任何时间依据可判新旧；"
                "likely_authoritative 只按文档类型排序，不代表它更新。"
            )

    out = {
        "param_name": chosen,
        "has_conflict": has_conflict,
        "value_count": len(distinct),
        "conflicts": values,
        "likely_authoritative": authoritative,
        # 独立于类型排序的第二个答案；None 表示"判不了"，不是"没有更晚的"。
        "latest_by_date": latest_by_date,
        "note": conflict_note,
    }
    # 归一化过就明说，否则引用时会拿"光源亮度"去写 ref，而库里只有"光源亮度设定"——
    # 引用失败又被判成模型编造，其实是工具悄悄换了个名。
    if status == "normalized":
        out["normalized_from"] = param_name
        out["note"] = f"参数名「{param_name}」已按「{chosen}」归一化后查询。" + out["note"]
    return out


def check_doc_conflict(param_name: str) -> dict:
    """参数冲突检测。param_name 可用英文逗号连接多个参数，一次查完。

    为什么支持一次多值：一次诊断若涉亮度、标定周期、判定阈值，单参数版本要
    跑三轮，每轮占一格预算、算一次工具调用——而这三轮在语义上是同一个问题
    （"两份文档对得上吗"）。拆开跑把一个判断变成三次噪声，还容易被预算掐断。

    单参数时返回结构不变，多参数时额外给 by_param 与 conflict_params。
    """
    names = [p.strip() for p in str(param_name or "")
             .replace("，", ",").split(",") if p.strip()]
    if not names:
        return {"state": "bad_args", "error": "param_name 不能为空",
                "hint": "给一个参数名；多个参数用英文逗号连接，例如「光源亮度,标定周期」"}

    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT jsonb_object_keys(params) AS k
            FROM device_manual_chunks WHERE params IS NOT NULL
        """)
        keys = sorted({r["k"] for r in cur.fetchall()})

        if len(names) == 1:
            # 单参数也补一份 by_param（内容与扁平字段相同）。
            # 原来返回结构随参数个数分叉：一个参数给扁平 conflicts，多个参数收进
            # by_param。模型没法预知这次是哪种，于是同一个工具在结论里被引成两种
            # 路径，必有一种判 miss——实测 5 条用例就是这么被判"引用写错"的
            # （模型写 by_param，而那次只查了一个参数）。扁平字段全部保留，
            # 旧引用照常成立；这里只是多开一个同形的入口。
            one = _conflict_for_one(names[0], keys, cur)
            # by_param 的键必须是归一化后的名字。模型读到的就是 one["param_name"]，
            # 引用时自然照抄；用原始名做键会让「照 param_name 写路径」全部报 miss
            # （实测：光源亮度→光源亮度设定、标定周期→标定周期(天)、
            #  判定置信度→判定置信度阈值，三条都是 key 与 param_name 不一致）。
            canon = one.get("param_name") or names[0]
            one["by_param"] = {canon: dict(one)}
            if names[0] != canon:
                # 原始名也留一份，按旧写法引用的仍然成立；两者内容相同。
                one["by_param"][names[0]] = one["by_param"][canon]
            return one

        by_param = {}
        for n in names:
            r = _conflict_for_one(n, keys, cur)
            canon = r.get("param_name") or n
            by_param.setdefault(canon, r)
            if n != canon:
                by_param.setdefault(n, r)

    conflict_params = [n for n, r in by_param.items() if r.get("has_conflict")]
    missing = [n for n, r in by_param.items() if "message" in r]
    out = {
        "param_name": param_name,
        "has_conflict": bool(conflict_params),
        "checked": names,
        "conflict_params": conflict_params,
        "by_param": by_param,
        "note": (
            f"共查 {len(names)} 个参数，其中 {len(conflict_params)} 个存在冲突："
            + "、".join(conflict_params)
            + "。取证时不要自行挑选，须说明冲突并请人工确认以哪份为准。"
        ) if conflict_params else f"共查 {len(names)} 个参数，取值均一致",
    }
    if missing:
        out["unresolved_params"] = missing
    return out
