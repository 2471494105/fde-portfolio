"""三态覆盖：一列判据到底判了几条。

为什么要有这个模块
------------------
`tool_rate = 1.0` / `gb_rate = 1.0` 这种写法有两个毛病（C-1 与 C-3）：

1. **未判被读成满分。** `gb_rate=1.0` 的分母只有设了 `expect_group_by` 的 15 条，
   另外 12 条根本没设期望。指标名读起来像"27 条全中"，实际是"没设期望的那些不算"。
2. **部分命中被抹平。** `tool_rate=0.6` 和 `0.9` 在同一个 1.0 里没有位置，
   读的人只能看到一个平均值，看不到"有几条一条都没走对"。

所以这里不产出"率"，只产出四档计数 + 分母：满分 / 部分 / 全缺 / 未判。

四档的定义只此一份（改这里就是改全部报表口径）
------------------------------------------------
- **未判**：值为 `None`。含义是**用例没设期望**，不是"判了没判出来"。
- **全缺**：值等于 0。设了期望，一个都没命中。
- **部分**：0 < 值 < 1。设了期望，命中一部分（`tool_rate` 是命中比例，所以这档真实存在）。
- **满分**：值 >= 1.0。

恒等式：`满分 + 部分 + 全缺 + 未判 == 总数`。不成立就抛 AssertionError——
分母对不上时不许打印，这类错一旦印出去就会被当成结论引用（AGENTS 十六节：
`compared == 0` 是空转，不是"没问题"）。

失效条件（什么时候这套口径会瞎）
--------------------------------
1. 某列的值域被改成非 `[0,1]` 的比例（例如换成绝对条数）——那时"部分"这一档失去意义，
   必须同步改 `_bucket()`，否则 3 条会落进"满分"。
2. 用例把"未设期望"写成 `0` 而不是 `None`——这一档会被读成"全缺"，
   报告立刻变红。这是**故意不救**的：`0` 与 `None` 语义不同，救它等于让
   "没设条件"和"设了条件但没做到"再次混成一个数。
3. 只适用于**按用例一行**的列（`results[i][key]`）。指标在别处做过聚合的列不适用。

这个模块只回答"判了几条"。它不判"判据口径对不对"——口径错仍然只能靠评审与评测。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

#: 报表里要分档的列。加列先想清楚：它是不是"按用例一行、值域 [0,1] 或 None"。
DIMENSIONS: Tuple[Tuple[str, str], ...] = (
    ("tool_rate", "工具轴"),
    ("gb_rate", "维度轴"),
    ("kw_rate", "关键词轴"),
)


def _bucket(v: Optional[float]) -> str:
    """一行值落进哪一档。None 与 0 不许合并，见模块 docstring 失效条件 2。

    非数字直接抛：报告里的列被写成字符串（例如 `"1.0"`）时，静默按 0 或满分
    处理都会让覆盖率悄悄地错一档。宁可整轮报错——这条口径存在的意义就是
    "别让缺失伪装成通过"，那就不能对类型网开一面。
    """
    if v is None:
        return "not_judged"
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"覆盖分档只认数字或 None，收到 {v!r}（{type(v).__name__}）")
    if v >= 1.0:
        return "full"
    if v <= 0.0:
        return "zero"
    return "partial"


def coverage_3state(results: Iterable[Dict[str, Any]], key: str) -> Dict[str, Any]:
    """一列判据的四档计数。返回的字典直接进报告 JSON。

    参数
    ----
    results : 报告里的 `results` 列表
    key     : 列名，取值见 `DIMENSIONS`

    返回
    ----
    `{"key", "n", "full", "partial", "zero", "not_judged",
       "judged_n", "full_rate_on_judged"}`
    `full_rate_on_judged` 的分母是**判过的条数**，不是总数——它回答
    "在真的判过的那些里，满分占多少"，与"27 条全中"是两句话。
    """
    rows = list(results)
    counts = {"full": 0, "partial": 0, "zero": 0, "not_judged": 0}
    for r in rows:
        counts[_bucket(r.get(key))] += 1
    n = len(rows)
    total = sum(counts.values())
    assert total == n, f"覆盖分档不闭合：{key} 四档合计 {total} ≠ 总数 {n}"
    judged = n - counts["not_judged"]
    detail: Dict[str, Any] = {"key": key, "n": n, **counts, "judged_n": judged}
    detail["full_rate_on_judged"] = (
        round(counts["full"] / judged, 4) if judged else None
    )
    return detail


def coverage_all(results: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """一次算完 `DIMENSIONS` 里所有列，给 `summary["coverage_3state"]` 用。"""
    rows = list(results)
    return {key: coverage_3state(rows, key) for key, _ in DIMENSIONS}


def render_line(label: str, d: Dict[str, Any]) -> str:
    """打印一行。**不打印平均值**——平均值正是被这四档取代的那个东西。

    未判为 0 时也照印，`未判 0` 本身是有信息的（说明这批用例都设了期望）。
    """
    n = d["n"]
    judged = d["judged_n"]
    head = (f"{label:<8}{d['full']} 满分 / {d['partial']} 部分 / "
            f"{d['zero']} 全缺 / {d['not_judged']} 未判   （共 {n} 条，判过 {judged} 条")
    if not judged:
        return head + "；一条都没判，满分率不适用）"
    return head + f"；满分率 {d['full_rate_on_judged']:.1%} 只在判过的那 {judged} 条里算）"


def render_lines(results: Iterable[Dict[str, Any]]) -> List[str]:
    """三行报表，顺序与 `DIMENSIONS` 一致。"""
    rows = list(results)
    return [
        render_line(label, coverage_3state(rows, key)) for key, label in DIMENSIONS
    ]


def _main(argv: List[str]) -> int:
    """对**已存在的报告**重算三态覆盖。

    这是本模块存在的第二个理由：不改判据、不重跑模型，就能证明新口径与旧数据对得上。
    用法：`python eval/coverage3.py eval/report_eval.json`
    """
    import json
    import sys
    from pathlib import Path

    path = Path(argv[1]) if len(argv) > 1 else Path("eval/report_eval.json")
    if not path.exists():
        print(f"找不到报告：{path}")
        return 2
    report = json.loads(path.read_text(encoding="utf-8"))
    results = report.get("results") or []
    print(f"报告 {path.name}   用例 {len(results)} 条   "
          f"code_hash={((report.get('meta') or {}).get('code_hash'))}")
    for line in render_lines(results):
        print(line)
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv))
