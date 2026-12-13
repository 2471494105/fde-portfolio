"""闸：登记为「永红 / 外部」的条目**转绿**了，就是登记过期。

为什么（S3，2026-12-13）
-----------------------
`gate_states.json` 里 `permanent` 的意思是「在这份样本上它就该红」、`external` 是
「等别人」。这两种登记一旦对应的判据最近一行变成 `ok`，有两种可能：数据真修好了
（该把登记撤掉），或判据被改坏了（该把它修回来）。**两边都不该静默通过**——登记
本身成了新的「没人看的绿灯」。

一手对照：pytest 的 skip/xfail。文档说 xfail 是 "you expect a test to fail"，
并且 "Both `XFAIL` and `XPASS` don't fail the test suite by default"，
而 `xfail_strict = true` 让 XPASS（本该失败却通过了）变成失败。我们这里取它的
**反向监视**，不取它的严格模式：登记项转绿只 `[warn]`，因为「真修好」与「判据被
写坏」在数据上长得一样，机器分不开，只能请人看一眼。

局限（写明白，不假装解决）
------------------------
- 只看最近一行。一次偶发绿（例如换语料跑了一轮）也会触发提醒——这是提醒不是红，
  可以接受；若要压掉，加「连续 N 轮绿」，代价是信号慢 N 轮。
- 只读台账，不读判据代码。「判据被写坏」它看不出来，只能给出「你该看这条」。
- 登记表里没有的 `check_id` 不扫：它属于 `unregistered` 的事，归 `check_schema` 管。

ring=2 / deps=db-optional：要读 `gov_check_run`，没库退 2（不是 0——「没看成」不等于
「没问题」）。budget_s=300 取 Bazel medium→moderate 档：一条登记一次查询，几十条也在
秒级，留大余量是给慢库；失效条件见上（条目涨到几百条时改一次取齐）。
severity=warn + promotion=informing：它分不清「真修好」和「判据坏了」，不配拦人。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ds import gate_states  # noqa: E402
from app.ds import runlog  # noqa: E402

#: 需要反向监视的状态：登记时说「它会红」或「它红着不是我们的错」
WATCHED = gate_states.ABORT_STATES

#: 绿 = 不是红。`warn` 仍算「没修好」，不算转绿（它自己就是「有违约但不拦」）。
GREEN = ("ok",)


def stale_entries(registry: dict, status_of) -> list[dict]:
    """`status_of(check_id) -> (status, run_id, ran_at) | None`。

    返回「登记过、但最近一行是绿」的条目。`status_of` 由调用方传，测试给假函数；
    这样这条判据本身不需要库（需库的只是它的默认取值方式）。
    """
    out: list[dict] = []
    for name, ent in sorted((registry.get("states") or {}).items()):
        state = (ent.get("state") or "").strip()
        if state not in WATCHED:
            continue
        got = status_of(name)
        if not got:
            continue  # 没跑过：不是「转绿」，是「没观测」，归 check_schema 的未测成
        status, run_id, ran_at = got
        if status in GREEN:
            out.append({"section": name, "state": state, "status": status,
                        "run_id": run_id, "ran_at": ran_at, "why": ent.get("why") or ""})
    return out


def _db_status(dsn: str):
    def status_of(check_id: str):
        row = runlog.latest(check_id, dsn)
        if not row:
            return None
        return (row.get("status"), row.get("run_id"), row.get("ran_at"))
    return status_of


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    dsn = runlog.RO_DSN
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
    registry = gate_states.load()
    try:
        status_of = _db_status(dsn)
        rows = stale_entries(registry, status_of)
    except Exception as exc:  # 连不上库 = 没看成，不是没问题
        print(f"[没看成本节] 读不到台账：{type(exc).__name__}: {exc}")
        return 2
    watched = [n for n, e in (registry.get("states") or {}).items()
               if (e.get("state") or "").strip() in WATCHED]
    if not rows:
        print(f"[OK] {len(watched)} 条登记（permanent/external）都还没转绿")
        return 0
    print("[warn] 以下登记最近一行是绿——要么数据真修好了（撤登记），要么判据被改坏了：")
    for r in rows:
        print(f"  · {r['section']:22s} 登记 {r['state']} → 最近 {r['status']} "
              f"(run_id={r['run_id']}, {r['ran_at']})  原登记理由：{r['why'][:50]}")
    # 返回 1：runner 会按门籍的 `severity=warn` 记成「黄」——不拦人但看得见。
    # 若这里返回 0，这条判据就永远绿，而它存在的唯一目的就是「让人看一眼」。
    return 1


GATE = {
    "label": "登记项转绿要复核",
    "judges": "ledger:registry_liveness",
    "ring": 2,
    "deps": "db-optional",
    "severity": "warn",
    "owner": "data/mapping/",
    "promotion": "informing",
    "budget_s": 300,
}


if __name__ == "__main__":
    sys.exit(main())
