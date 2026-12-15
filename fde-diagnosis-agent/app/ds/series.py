"""台账行的身份：`SeriesKey(check_id, dataset)` 只在**这一处**推导。

为什么单成一个模块（S1，2026-12-13）
--------------------------------------
`dataset` 在 2026-12-13 之前是「读侧可以传、也可以不传的一个参数」，于是每个消费者
都要自己拼一次身份：中控台拼窗口分区、告警拼 `setdefault(r["check_id"])`、
`runlog.latest()` 拼 `coalesce(dataset,'')`。同一天只修了中控台，告警侧原样留着——
这不是「谁懒」，是**同一件事有四个实现**。把身份收成一个值对象后，消费者只许调用
`key_of()` / `group_rows()`；自己再拼分组键的写法由 `scripts/check_series_identity.py`
扫出来判红（那道闸守的是本模块的**唯一性**，不是本模块的代码对不对）。

空语料叫什么
------------
空串**不是一个语料名**。一手对照：OpenTelemetry Resource Semantic Conventions 规定
未设置 `service.name` 的 SDK "MUST fallback to `unknown_service`"——「不知道」要有
一个显式的值，不能靠空串冒充。所以 `None` / `""` / 全空白一律归一成
`UNKNOWN_DATASET`，且它出现在告警 key 里时保持与旧写法一致（见 `key_label()`），
免得一次改造把已经开着的事件全切断。

一手对照（Prometheus 数据模型）
-----------------------------
"Every time series is uniquely identified by its metric name and optional key-value
pairs called labels." 以及 "The change of any label's value, including adding or
removing labels, will create a new time series." —— `dataset` 就是那个 label：
它的值一变，身份就变了，历史比对必须跟着换身份。
"""

from __future__ import annotations

from typing import Iterable, NamedTuple


UNKNOWN_DATASET = "unknown"


class SeriesKey(NamedTuple):
    """一条台账序列的身份。`check_id` 是判据名，`dataset` 是语料身份。"""

    check_id: str
    dataset: str

    def label(self) -> str:
        """给告警 key / 日志用的稳定短标：未知语料保持旧写法 `check_id`。"""
        return key_label(self)


def key_of(row: dict) -> SeriesKey:
    """从一行台账取出身份。空 `check_id` 会得到空串——调用方自己决定丢不丢。"""
    cid = str(row.get("check_id") or "").strip()
    ds = str(row.get("dataset") or "").strip() or UNKNOWN_DATASET
    return SeriesKey(cid, ds)


def key_label(key: SeriesKey) -> str:
    """`未知语料 → check_id`（与改前逐字相同），其余 `check_id@dataset`。

    为什么未知语料不加后缀：改前所有 dedup_key 都是 `check_id:red`；单语料期间若
    给它加后缀，已经开着的事件会与新一轮计划对不上，关闭与新建各来一次。
    依据同 pytest 的 `xfail_strict` 思路：「登记/既有状态变了」要能被看见，
    但**这次改造本身不该制造一批假关闭**。
    """
    if key.dataset == UNKNOWN_DATASET:
        return key.check_id
    return f"{key.check_id}@{key.dataset}"


def group_rows(rows: Iterable[dict]) -> dict[SeriesKey, list[dict]]:
    """按身份分桶；空 `check_id` 的行丢掉（它与「没跑过」无法区分，见 board 模块注释）。"""
    out: dict[SeriesKey, list[dict]] = {}
    for row in rows:
        key = key_of(row)
        if not key.check_id:
            continue
        out.setdefault(key, []).append(row)
    return out
