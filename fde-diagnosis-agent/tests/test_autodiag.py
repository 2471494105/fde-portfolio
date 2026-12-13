"""定时自动诊断的单测：钉住「不许假绿」「只写自己」「只关自己」这三条。

全部离线：库用假连接，模型用注入的 `invoke`。真跑一次另由
`scripts/autodiag.py` 负责，不进单测（它要模型、要库、要几十秒）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from app.autodiag import patrol, prompt, runner, sink, source
from app.ds import alerts as al
from app.autodiag.diagnose import agent_diagnose
from app.autodiag.probe import EnvReport
from app.autodiag.contract import (HEADLINE_MAX, TITLE_MAX, DiagOutcome, DiagResult,
                                   DiagStatus, ExitCode)
from app.autodiag.judge import (
    assert_not_false_green,
    headline_of,
    looks_like_clarification,
    to_outcome,
    tool_calls_of,
)


class FakeCursor:
    def __init__(self, conn: "FakeConn"):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params=None):
        self.conn.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.conn.rows.pop(0) if self.conn.rows else None

    def fetchall(self):
        out = self.conn.fetchall_rows
        self.conn.fetchall_rows = []
        return out


@dataclass
class FakeConn:
    """够用的假连接：记下每次 execute 的 SQL 与参数，按队列吐 fetchone 结果。"""

    rows: list = field(default_factory=list)
    fetchall_rows: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    committed: int = 0
    rolled: int = 0
    closed: int = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled += 1

    def close(self):
        self.closed += 1


class HeadlineTest(unittest.TestCase):
    def test_takes_first_sentence(self):
        self.assertEqual(headline_of("根因是标定漂移。其余三行同理。"), "根因是标定漂移")

    def test_skips_leading_markup_and_blank(self):
        self.assertEqual(headline_of("\n\n## **结论：工位归属缺失**\n第二行"), "结论：工位归属缺失")

    def test_empty_gives_empty(self):
        self.assertEqual(headline_of("   \n \n"), "")

    def test_truncated_to_limit(self):
        self.assertLessEqual(len(headline_of("啊" * 200)), 60)

    def test_truncation_is_marked_with_ellipsis(self):
        """切了必须看得出来：没有省略号的标题等于宣称「原话就到这儿」。"""
        head = headline_of("啊" * 200)
        self.assertTrue(head.endswith("…"))
        self.assertLessEqual(len(head), HEADLINE_MAX)

    def test_cuts_on_pause_mark_when_available(self):
        long = "根因是标定漂移，" + "其余十一台同样问题，" * 8
        head = headline_of(long)
        self.assertTrue(head.startswith("根因是标定漂移"))
        self.assertTrue(head.endswith("…"))
        self.assertNotIn("，…", head)  # 不会把停顿符留在省略号前

    def test_pause_too_early_falls_back_to_hard_cut(self):
        """停顿在前半段就硬切：那已经不像原来那句话，等于换了个标题。"""
        long = "对，" + "啊" * 200
        head = headline_of(long)
        self.assertNotEqual(head, "对…")
        self.assertTrue(head.endswith("…"))
        self.assertLessEqual(len(head), HEADLINE_MAX)


class NoFalseGreenTest(unittest.TestCase):
    def test_non_ok_with_no_abnormal_raises(self):
        for bad in ("无异常", "未见异常", "一切正常", "没有问题"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    assert_not_false_green(DiagOutcome(DiagStatus.ERROR, f"诊断失败，{bad}"))

    def test_ok_may_say_whatever(self):
        # ok 态说「无异常」是合法结论（真查过、真有结论），不该被拦
        assert_not_false_green(DiagOutcome(DiagStatus.OK, "无异常，三行已复核"))

    def test_timeout_is_not_ok(self):
        o = DiagOutcome(DiagStatus.TIMEOUT, "诊断超时 60s，没有结论")
        self.assertFalse(o.usable)


class PromptTest(unittest.TestCase):
    def test_uses_issue_name_not_the_counted_title(self):
        # 带计数的标题会诱导模型引用一个没有工具出处的数字，
        # 而数字护栏会因此把结论拦成 blocked（2026-12-11 真跑踩过）。
        msg = prompt.to_prompt({
            "title": "缺陷记录字段越界或空批次：5 行（新增 0）",
            "check_id": "defect_fields",
            "detail": {"issue_name": "缺陷记录字段越界、时间穿越、批次为空"},
        })
        self.assertIn("缺陷记录字段越界、时间穿越、批次为空", msg)
        self.assertNotIn("5 行", msg)

    def test_carries_device_and_its_provenance(self):
        msg = prompt.to_prompt({"title": "x", "check_id": "c1", "detail": {}},
                               device="CX-101", evidence="biz_defect_record 的 5 行之一")
        self.assertIn("CX-101", msg)
        self.assertIn("biz_defect_record 的 5 行之一", msg)

    def test_falls_back_to_title_when_issue_name_missing(self):
        msg = prompt.to_prompt({"title": "某判据红了", "check_id": "c1", "detail": {}})
        self.assertIn("某判据红了", msg)


class RowCountTest(unittest.TestCase):
    def test_prefers_red_count_over_new_ids(self):
        # new_ids 是「本轮新增」不是总数：空数组会被算成 0，于是 prompt 说「0 行」
        # 而标题说「5 行」，模型当场看见矛盾。
        self.assertEqual(prompt.row_count({"red_count": 5, "new_ids": []}), 5)

    def test_new_ids_alone_is_not_a_total(self):
        self.assertIsNone(prompt.row_count({"new_ids": []}))

    def test_falls_back_to_ids_length(self):
        self.assertEqual(prompt.row_count({"ids": ["a", "b"]}), 2)


class PickSqlTest(unittest.TestCase):
    def test_passes_own_namespace_and_excludes_self(self):
        conn = FakeConn(rows=[None])
        source.pick(conn)
        sql, params = conn.calls[0]
        self.assertEqual(params["self_check_id"], "autodiag")
        self.assertEqual(params["prefix"], "autodiag:")
        self.assertIn("check_id <> %(self_check_id)s", sql)
        self.assertIn("NOT EXISTS", sql)

    def test_only_reads_check_red(self):
        conn = FakeConn(rows=[None])
        source.pick(conn)
        self.assertIn("g.kind = 'check_red'", conn.calls[0][0])

    def test_orders_by_first_seen_not_last_seen(self):
        """`last_seen` 每轮被巡检刷成 now，按它排序最老的红永远排第一。

        真库实测：station_contract 与 alarm_ack 两条的 last_seen 完全相同
        （都是 18:30:06 那次巡检刷的），`last_seen DESC` 等于没有排序；
        按 last_seen 排还会让刚被刷新过的老红一直插队，队尾那条永远轮不到。
        """
        conn = FakeConn(rows=[None])
        source.pick(conn)
        sql = " ".join(conn.calls[0][0].split())
        self.assertIn("ORDER BY g.first_seen ASC", sql)
        self.assertNotIn("last_seen DESC", sql)

    def test_select_carries_first_seen(self):
        """排序键不在 SELECT 里，事后排查看不出它凭什么排在这儿。"""
        conn = FakeConn(rows=[None])
        source.pick(conn)
        head = " ".join(conn.calls[0][0].split()).split("FROM")[0]
        self.assertIn("g.first_seen", head)


class SinkTest(unittest.TestCase):
    def _result(self, status=DiagStatus.OK, head="根因：标定漂移"):
        return DiagResult(
            target_dedup_key="station_contract:red",
            target_check_id="station_contract",
            target_title="CX-101 工位归属不明",
            outcome=DiagOutcome(status=status, headline=head, cite={"hit": 17, "qty": 17},
                                trace_id="run_x", elapsed_s=12.3),
        )

    def test_self_key_is_namespaced(self):
        self.assertEqual(sink.self_key("station_contract:red"), "autodiag:station_contract:red")

    def test_insert_borrows_check_red_and_records_provenance(self):
        conn = FakeConn(rows=[None, {"alert_id": 42}])  # FIND 无 → INSERT 回 id
        alert_id, is_new = sink.write(conn, self._result(), datetime.now(timezone.utc))
        self.assertEqual((alert_id, is_new), (42, True))
        insert_sql, params = conn.calls[-1]
        self.assertIn("INSERT INTO gov_alert", insert_sql)
        self.assertEqual(params[0], "autodiag:station_contract:red")
        self.assertEqual(params[1], "autodiag")
        # 借用的 kind：014_alerts.sql 的 CHECK 只允许三个值
        self.assertEqual(params[2], "check_red")
        self.assertIn('"derived_from_kind": "check_red"', params[5])

    def test_title_truncated(self):
        long_result = DiagResult(
            target_dedup_key="k", target_check_id="c",
            target_title="很长的目标标题" * 20,
            outcome=DiagOutcome(status=DiagStatus.OK, headline="结论" * 100),
        )
        self.assertLessEqual(len(sink.build_title(long_result)), TITLE_MAX)


class ClarifyMarkersTest(unittest.TestCase):
    """2026-12-11 真跑抓到的形态：非空、没被拦、没超时，但内容是反问。"""

    def test_clarify_route_beats_wording_but_not_block_or_empty(self):
        state = {"intent": "clarify", "model_intent": "diagnose"}
        for text in ("请提供设备编号，我才能判断原因。", "能告诉我是哪台设备吗？"):
            with self.subTest(text=text):
                o = to_outcome(dict(state, final_text=text), 1)
                self.assertIs(o.status, DiagStatus.INSUFFICIENT)
                self.assertEqual(o.final_text, text)
        self.assertIs(to_outcome(state, 1).status, DiagStatus.ERROR)
        self.assertIs(to_outcome(dict(state, final_text="追问", blocked=["x"]), 1).status,
                      DiagStatus.BLOCKED)

    def test_ability_clause_keeps_reason_from_becoming_conclusion(self):
        """复现 2026-12-13 的错判：这两句都带着结论词，但它们是追问。

        「请提供设备编号，我才能判断原因」里的「原因」位于「才能判断」之后——
        那是**要判断的对象**，不是已经给出的判断。照字面查词会判成 usable，
        下游据此给告警定级、定退出码，等于把一句反问记成一次成功诊断。
        另一句「能告诉我是哪台设备吗？」词表里一个词都没有。
        """
        for text in ("请提供设备编号，我才能判断原因。", "能告诉我是哪台设备吗？"):
            with self.subTest(text=text):
                o = to_outcome({"intent": "diagnose", "final_text": text}, 1)
                self.assertIs(o.status, DiagStatus.INSUFFICIENT)
                self.assertEqual(o.kind_source, "no_evidence")

    def test_zero_tool_diagnosis_asking_back_is_not_a_diagnosis(self):
        """判据是结构事实（零工具 + 问人），不是又加了几个词。

        边界要一起钉住，否则这条会变成「带问号的结论一律降级」：
        - 零工具但给的是真建议、不带问句 → 仍是 OK；
        - 有工具调用时，解释里出现问号（「为什么会升高？因为…」）→ 仍是 OK。
        """
        ok_state = {"intent": "diagnose", "final_text": "建议先复标，缺少标定记录。"}
        self.assertIs(to_outcome(ok_state, 1).status, DiagStatus.OK)

        called = {"intent": "diagnose",
                  "final_text": "为什么会升高？因为光源亮度从 95% 降到 78%。",
                  "evidence": [{"tool": "inspect_device", "args": {}, "result": "{}"}]}
        self.assertIs(to_outcome(called, 1).status, DiagStatus.OK)

    def test_kind_source_says_who_decided(self):
        """四个来源要分开记：图给的语义、结构事实、词表猜、没给 intent 的默认放行。

        混成一个「是不是追问」的布尔，就没法回答「这一代还有多少结论靠猜」；
        这个数只落表、不改判据。
        """
        self.assertEqual(to_outcome({"intent": "clarify", "final_text": "请给设备号"}, 1).kind_source, "route")
        # 已经调过工具、仍被判成反问的那种：这时只剩词表在起作用，才是"猜"。
        called_back = {"final_text": "还缺一个设备编号",
                       "evidence": [{"tool": "inspect_device", "args": {}, "result": "{}"}]}
        self.assertEqual(to_outcome(called_back, 1).kind_source, "text")
        # 零工具时结构事实先成立（no_evidence），不再算到词表头上——
        # 这样 `text` 这个桶里剩下的才是真·只能靠猜的条数。
        self.assertEqual(to_outcome({"final_text": "还缺一个设备编号"}, 1).kind_source, "no_evidence")
        self.assertEqual(
            to_outcome({"intent": "diagnose", "final_text": "光源衰减是主因"}, 1).kind_source, "route")
        self.assertEqual(to_outcome({"final_text": "光源衰减是主因"}, 1).kind_source, "no_intent")

    def test_asking_back_is_clarification(self):
        self.assertTrue(looks_like_clarification("还缺一个设备编号"))
        self.assertTrue(looks_like_clarification("请提供发生时间，我好排查"))

    def test_conclusion_that_mentions_missing_is_not_clarification(self):
        # 同时命中「缺少」和「建议」：按结论处理，不能藏进 amber
        self.assertFalse(looks_like_clarification("缺少标定记录，建议先复标再复跑"))

    def test_descriptive_missing_is_not_clarification(self):
        # 「缺少字段级校验」是诊断结论，不是要东西。这条真结论曾被误判成反问。
        self.assertFalse(looks_like_clarification(
            "这不是设备硬件故障，而是缺陷记录写入侧缺少字段级校验（批次必填、置信度上限）"))

    def test_plain_conclusion_is_not_clarification(self):
        self.assertFalse(looks_like_clarification("根因是标定漂移"))
        self.assertFalse(looks_like_clarification(""))

    # ---- 2026-12-11 全池真跑：I7 的实况（原文照抄） -----------------------
    _I7 = ("需要两个信息才能开始：\n\n"
           "1. 设备编号（形如 CX-101）\n"
           "2. 你想做什么——排查异常、看数据，还是查手册里的规则条款")

    def test_i7_wording_is_clarification(self):
        """「需要两个信息才能开始：」一句标准的追问，v1 词表一个词都不认。

        全池真跑里它被判成「模型没下结论」→ clarify 题红。这是把规则起作用
        记成模型不行，正是本项目反复在堵的那类错。
        """
        self.assertTrue(looks_like_clarification(self._I7[:120]))

    def test_i7_full_text_lands_on_insufficient(self):
        """to_outcome 要判的是**前一段**，不是 headline。

        I7 的 headline 在冒号处切断（「需要两个信息才能开始：」），
        追问信号「设备编号」在冒号之后——只看 headline 等于让标点决定是不是追问。
        """
        o = to_outcome({"final_text": self._I7}, 1.0)
        self.assertIs(o.status, DiagStatus.INSUFFICIENT)
        self.assertIn("反问", o.headline)

    def test_long_conclusion_with_early_clarify_word_is_not_clarification(self):
        """反向：结论里出现「才能判断」时，只要命中结论词，仍按结论算。"""
        o = to_outcome({"final_text": "根因是标定漂移，要重算才能判断阈值是否偏严。"}, 1.0)
        self.assertIs(o.status, DiagStatus.OK)

    def test_clarify_word_after_colon_still_counts(self):
        """这一条钉的是「扫前一段」而不是「扩词表」——钉词表的测试救不了它。

        headline 只在 `_PAUSE_MARKS`（，,、：: 空格）处切断，冒号后接列表正是
        模型追问的典型形态（I7/I1/I4 都是）。这里一个词表新词都不用：
        「还缺」本来就在表里，只是落在冒号之后。只判 headline 的实现会判成 OK。
        """
        o = to_outcome({"final_text": "需要先确认两件事：\n\n还缺设备编号和发生时间。"}, 1.0)
        self.assertIs(o.status, DiagStatus.INSUFFICIENT)


class DiagnoseTriStateTest(unittest.TestCase):
    def test_exception_becomes_error(self):
        def boom(msg):
            raise RuntimeError("连不上模型")

        o = agent_diagnose("x", invoke=boom)
        self.assertIs(o.status, DiagStatus.ERROR)
        self.assertIn("RuntimeError", o.headline)
        self.assertFalse(o.usable)

    def test_slow_becomes_timeout_without_waiting_for_thread(self):
        def slow(msg):
            time.sleep(0.6)
            return {"final_text": "迟到的结论"}

        t0 = time.time()
        o = agent_diagnose("x", timeout=0.05, invoke=slow)
        spent = time.time() - t0
        self.assertIs(o.status, DiagStatus.TIMEOUT)
        # 主流程不等那条线程：远小于 0.6s
        self.assertLess(spent, 0.4)

    def test_blocked_wins_over_final_text(self):
        def blocked(msg):
            return {"final_text": "根因是标定漂移", "blocked": ["引用缺失"], "cite": {}}

        o = agent_diagnose("x", invoke=blocked)
        self.assertIs(o.status, DiagStatus.BLOCKED)
        self.assertFalse(o.usable)

    def test_empty_final_is_error_not_ok(self):
        def empty(msg):
            return {"final_text": "", "stop_reason": "budget_exhausted"}

        o = agent_diagnose("x", invoke=empty)
        self.assertIs(o.status, DiagStatus.ERROR)
        self.assertIn("budget_exhausted", o.error)

    def test_ok_carries_cite_and_trace(self):
        def good(msg):
            return {"final_text": "根因：标定漂移。建议先复标。",
                    "cite": {"cite_hit": 17, "cite_qty": 17}, "trace_id": "run_1"}

        o = agent_diagnose("x", invoke=good)
        self.assertIs(o.status, DiagStatus.OK)
        self.assertEqual(o.headline, "根因：标定漂移")
        self.assertEqual(o.trace_id, "run_1")
        self.assertTrue(o.usable)

    def test_cite_stats_key_is_read(self):
        # run() 返回原始 state，键名是 cite_stats；只认 cite 会拿到空 dict，
        # 页面上显示「引用未回传」——看起来像模型没给，其实是读错了键。
        def good(msg):
            return {"final_text": "根因：标定漂移。", "cite_stats": {"cite_hit": 17, "cite_qty": 17}}

        o = agent_diagnose("x", invoke=good)
        self.assertEqual(o.cite.get("cite_hit"), 17)

    def test_asking_back_is_insufficient_not_ok(self):
        def ask(msg):
            return {"final_text": "你提到「巡检判据 defect_fields 报缺陷记录字段越界或空…」，"
                                  "还缺一个设备编号"}

        o = agent_diagnose("x", invoke=ask)
        self.assertIs(o.status, DiagStatus.INSUFFICIENT)
        self.assertFalse(o.usable)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.lock = Path(self.tmp.name) / "autodiag.lock"
        # 环境探测与台账都走真 IO，单测里换成常量：这里只验编排，不验它们。
        orig_probe = runner.probe.probe
        runner.probe.probe = lambda dsn: EnvReport(ok=True)
        self.addCleanup(lambda: setattr(runner.probe, "probe", orig_probe))
        orig_rec = runner.ledger.record
        runner.ledger.record = lambda **kw: 1
        self.addCleanup(lambda: setattr(runner.ledger, "record", orig_rec))

    def tearDown(self):
        self.tmp.cleanup()

    def _patch_conn(self, conn):
        orig = runner._conn
        runner._conn = lambda dsn: conn
        self.addCleanup(lambda: setattr(runner, "_conn", orig))

    def _patch_sample(self, value):
        """替掉「样本行 → 设备」那一步：它要真库，单测里不需要。

        value 是 `(device, evidence)` 或 None。落不到设备时要带一个 reason——
        `runner` 现在把 reason 原样写进 error（K-9），所以这里也得给一个。
        """
        orig = runner.sample.locate
        reason = runner.sample.REASON_OK if value else runner.sample.REASON_NO_ROWS
        runner.sample.locate = lambda conn, ev: (value, reason)
        self.addCleanup(lambda: setattr(runner.sample, "locate", orig))

    def test_no_candidate_exits_zero(self):
        conn = FakeConn(rows=[None])
        self._patch_conn(conn)
        rep = runner.run_once("postgresql://x", dry_run=True)
        self.assertEqual((rep.status, rep.exit_code), ("no_candidate", 0))
        self.assertEqual(rep.note, "没有待诊断的活事件")

    def test_lock_held_is_zero_not_error(self):
        self.lock.write_text("pid=1 at=x", encoding="utf-8")
        rep = runner.run_once("postgresql://x", lock_path=self.lock)
        self.assertEqual((rep.status, rep.exit_code), ("locked", 0))

    # ---- 锁本身：O_EXCL 建锁、过期回收、不许双持（C-2） ----

    def test_take_lock_writes_pid(self):
        ok, why = runner._take_lock(self.lock, 300)
        self.assertTrue(ok, why)
        self.assertIn(f"pid={os.getpid()}", self.lock.read_text(encoding="utf-8"))

    def test_concurrent_take_lock_only_one_wins(self):
        """`exists()` + `write_text()` 两步时这里会是两个 True——定时与手动同秒撞车，
        两轮在同一份影子库上跑，台账看起来「两轮都正常」。"""
        results: list[tuple[bool, str]] = []

        def grab():
            results.append(runner._take_lock(self.lock, 300))

        threads = [threading.Thread(target=grab) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(1 for ok, _ in results if ok), 1, f"双持锁：{results}")

    def test_stale_lock_is_reclaimed(self):
        self.lock.write_text("pid=999 at=很久以前", encoding="utf-8")
        old = time.time() - 3600
        os.utime(self.lock, (old, old))
        ok, why = runner._take_lock(self.lock, 300)
        self.assertTrue(ok, why)
        self.assertIn(f"pid={os.getpid()}", self.lock.read_text(encoding="utf-8"))

    def test_fresh_lock_is_not_reclaimed(self):
        self.lock.write_text("pid=999 at=刚刚", encoding="utf-8")
        ok, why = runner._take_lock(self.lock, 300)
        self.assertFalse(ok)
        self.assertIn("上一轮还在跑", why)

    def test_ok_writes_one_and_commits(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "CX-101 红",
                 "detail": {"ids": [1, 2]}, "last_seen": "2026-12-11"}
        # 顺序：pick → 事件；is_alive → 活着；write 的 FIND → 无；INSERT → id
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        self._patch_conn(conn)
        self._patch_sample(("CX-101", "public.biz_defect_record 的 5 行之一"))
        rep = runner.run_once("postgresql://x", dry_run=False, lock_path=self.lock,
                              diagnose=lambda msg: {"final_text": "根因：标定漂移。",
                                                    "cite": {"cite_hit": 3, "cite_qty": 3}})
        self.assertEqual(rep.status, "ok")
        self.assertEqual(rep.exit_code, 0)
        self.assertEqual(rep.alert_id, 9)
        self.assertEqual(conn.committed, 1)
        self.assertIsNotNone(rep.result)
        self.assertLessEqual(len(sink.build_title(rep.result)), TITLE_MAX)

    def test_ask_user_needs_human_and_writes_amber(self):
        from app.graph.nodes import ask_user

        state = dict(intent="clarify", device_ids=["CX-101"], slots={"phenomenon": "夜班误判率升高"})
        state.update(ask_user(state))
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        self._patch_conn(conn)
        self._patch_sample(("CX-101", "test"))
        rep = runner.run_once("postgresql://x", lock_path=self.lock, dry_run=False,
                              diagnose=lambda msg: state)
        self.assertEqual(rep.exit_code, ExitCode.NEEDS_HUMAN)
        self.assertFalse(rep.result.outcome.usable)
        params = next(p for sql, p in conn.calls if "INSERT INTO gov_alert" in sql)
        self.assertEqual(params[3], "amber")
        detail = json.loads(params[5])["autodiag"]
        self.assertEqual(detail["status"], "insufficient")
        # 这条是图给的语义（ask_user 出口），不是词表猜的：台账上要能看出区别。
        self.assertEqual(detail["kind_source"], "route")
        self.assertEqual(detail["final_text"], state["final_text"])

    def test_failure_status_exits_one(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        self._patch_conn(conn)
        self._patch_sample(("CX-101", "test"))
        rep = runner.run_once("postgresql://x", dry_run=False, lock_path=self.lock,
                              diagnose=lambda msg: {"final_text": "", "stop_reason": "x"})
        self.assertEqual(rep.status, "ok")   # 跑完了
        self.assertEqual(rep.exit_code, 1)   # 但结论不可用，要人看
        self.assertFalse(rep.result.outcome.usable)

    def test_no_device_skips_model_and_records_insufficient(self):
        """落不到设备时不该调模型：省一次调用，也别让它反问出一条假结论。"""
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        self._patch_conn(conn)
        self._patch_sample(None)
        called = []

        def should_not_run(msg):
            called.append(msg)
            return {"final_text": "不该跑到这里"}

        rep = runner.run_once("postgresql://x", dry_run=False, lock_path=self.lock,
                              diagnose=should_not_run)
        self.assertEqual(called, [])
        self.assertIs(rep.result.outcome.status, DiagStatus.INSUFFICIENT)
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.result.device, "")

    def test_target_closed_during_diagnosis_goes_stale(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        # pick → 事件；alive 查询 → None（已关）。不再有 close_own 那一步。
        conn = FakeConn(rows=[event, None])
        self._patch_conn(conn)
        self._patch_sample(("CX-101", "test"))
        rep = runner.run_once("postgresql://x", dry_run=False, lock_path=self.lock,
                              diagnose=lambda msg: {"final_text": "根因：标定漂移。"})
        self.assertEqual((rep.status, rep.exit_code), ("stale", 1))
        # DOC-151：不再自动关单。旧结论留在原地，等人认领。
        self.assertEqual(rep.closed_own, 0)
        self.assertEqual(rep.verdict, "no_work")
        # 没有 INSERT：stale 时不许把结论落成一条新红
        self.assertFalse(any("INSERT INTO gov_alert" in s for s, _ in conn.calls))


class LedgerAndEnvTest(unittest.TestCase):
    """DOC-151/152：env 拒跑、台账落 verdict、台账写失败不静默、dry-run 不记账。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.lock = Path(self.tmp.name) / "autodiag.lock"

    def tearDown(self):
        self.tmp.cleanup()

    def _patch(self, conn, env_ok=True, record=None, device=("CX-101", "test")):
        orig_conn = runner._conn
        runner._conn = lambda dsn: conn
        self.addCleanup(lambda: setattr(runner, "_conn", orig_conn))
        # 设备 join 要真库（gov_check_run.details + 样本行），这里给一台假的。
        orig_sample = runner.sample.locate
        reason = runner.sample.REASON_OK if device else runner.sample.REASON_NO_ROWS
        runner.sample.locate = lambda conn, ev: (device, reason)
        self.addCleanup(lambda: setattr(runner.sample, "locate", orig_sample))
        orig_probe = runner.probe.probe
        runner.probe.probe = lambda dsn: EnvReport(
            ok=env_ok, failed=[] if env_ok else ["数据库连不上"])
        self.addCleanup(lambda: setattr(runner.probe, "probe", orig_probe))
        calls = []
        orig_rec = runner.ledger.record

        def fake_record(**kw):
            calls.append(kw)
            return record(**kw) if record is not None else 1

        runner.ledger.record = fake_record
        self.addCleanup(lambda: setattr(runner.ledger, "record", orig_rec))
        return calls

    def test_env_down_refuses_exit_three_and_pushes_nothing(self):
        conn = FakeConn()
        calls = self._patch(conn, env_ok=False)
        rep = runner.run_once("postgresql://x", dry_run=False, lock_path=self.lock)
        self.assertEqual(rep.status, "refused")
        self.assertEqual(rep.exit_code, 3)
        self.assertEqual(rep.verdict, "env")
        self.assertFalse(any("gov_alert" in s for s, _ in conn.calls))
        self.assertEqual(calls[0]["verdict"], "env")

    def test_ok_ledger_carries_verdict_and_run_id(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        calls = self._patch(conn)
        rep = runner.run_once(
            "postgresql://x", dry_run=False, lock_path=self.lock,
            diagnose=lambda msg: {"final_text": "根因是标定漂移。"},
        )
        self.assertEqual(rep.run_id, 1)
        self.assertEqual(calls[0]["verdict"], "ok")
        self.assertEqual(calls[0]["red_count"], 1)
        self.assertEqual(calls[0]["details"]["alert_id"], 9)

    def test_unusable_conclusion_ledgers_model(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        calls = self._patch(conn)
        runner.run_once(
            "postgresql://x", dry_run=False, lock_path=self.lock,
            diagnose=lambda msg: {"final_text": ""},
        )
        self.assertEqual(calls[0]["verdict"], "model")
        self.assertEqual(calls[0]["red_count"], 0)

    def test_ledger_failure_is_not_silent(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])

        def boom(**kw):
            raise RuntimeError("库满了")

        self._patch(conn, record=boom)
        rep = runner.run_once(
            "postgresql://x", dry_run=False, lock_path=self.lock,
            diagnose=lambda msg: {"final_text": "根因是标定漂移。"},
        )
        self.assertEqual(rep.exit_code, 2)
        self.assertIn("台账写入失败", rep.note)
        self.assertIsNone(rep.run_id)

    def test_no_device_ledgers_no_device_not_model(self):
        """落不到设备时模型根本没被调用，记成 model 是撒谎。"""
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        calls = self._patch(conn, device=None)
        runner.run_once(
            "postgresql://x", dry_run=False, lock_path=self.lock,
            diagnose=lambda msg: {"final_text": "不该跑到这里"},
        )
        self.assertEqual(calls[0]["verdict"], "no_device")

    def test_dry_run_writes_no_ledger(self):
        event = {"dedup_key": "c1:red", "check_id": "c1", "title": "红", "detail": {}}
        conn = FakeConn(rows=[event, {"alive": 1}, None, {"alert_id": 9}])
        calls = self._patch(conn)
        runner.run_once("postgresql://x", dry_run=True, lock_path=self.lock,
                        diagnose=lambda msg: {"final_text": "根因是标定漂移。"})
        self.assertEqual(calls, [])


class CascadePrefixTest(unittest.TestCase):
    """诊断结论必须跟着目标红的关闭一起归档。

    不归档的后果不是「结论多留一会儿」：`source.PICK_SQL` 用
    `NOT EXISTS(autodiag:<key> 未关)` 排候选，一条红被诊断过一次之后，
    只要结论还 open，它就永远不会再被挑中——修好又坏也没人再看。
    """

    def test_prefix_matches_sink(self):
        """两处前缀漂了不会报错，只会「关了一条不存在的键」。"""
        from app.autodiag.contract import KEY_PREFIX

        self.assertEqual(al.AUTODIAG_PREFIX, KEY_PREFIX)

    def test_check_id_matches_sink(self):
        """级联 close 的 SQL 带 `AND check_id = 这个值`：漂了就一条都关不掉。

        关不掉和关错都是静默的——`rowcount=0` 不会有人看。
        """
        from app.autodiag.contract import SELF_CHECK_ID

        self.assertEqual(al.AUTODIAG_CHECK_ID, SELF_CHECK_ID)

    def test_sink_cannot_write_state(self):
        """B-07 的闸：sink 的 SQL 里不许出现 state 赋值。

        读源码，不跑一遍：跑了只能证明「这一次没写到」，读源码能证明「以后也写不了」。
        `state <> 'closed'` 是读条件（判断这条还活着），不算写，所以正则只抓赋值。
        """
        import re

        repo = Path(__file__).resolve().parents[1]
        src = (repo / "app" / "autodiag" / "sink.py").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"\bstate\s*=", src),
            "sink 只能写 title/severity/detail，改 state 是巡检与人（raise_alerts）的事",
        )
        for forbidden in ("closed_at", "closed_reason", "DELETE "):
            self.assertNotIn(forbidden, src, f"sink 不许出现 {forbidden}：关闭与删除都不归它")

    def test_only_red_events_cascade(self):
        closes = [
            {"dedup_key": "station_contract:red", "reason": "复跑归零"},
            {"dedup_key": "station_contract:silent", "reason": "判据在跑"},
            {"dedup_key": "alarm_ack:self_error", "reason": "跑挂了"},
        ]
        self.assertEqual(al.cascade_keys(closes), ["autodiag:station_contract:red"])

    def test_does_not_double_prefix(self):
        closes = [{"dedup_key": "autodiag:station_contract:red", "reason": "x"}]
        self.assertEqual(al.cascade_keys(closes), [])


class PatrolExpectTest(unittest.TestCase):
    """回归模式按权威题面声明的 `expect_intent` 判，不按「有没有给出结论」判。

    起因是首跑把 I4（权威标着 `clarify`）判成红、`verdict=model`：
    模型追问「还缺一个设备编号」是正确行为，被判成「答不出」，
    和当初「把环境没起记成模型退化」是同一类错。
    """

    def _item(self, status, usable):
        return {"id": "X", "status": status, "usable": usable}

    def test_clarify_passes_on_clarification(self):
        it = self._item(DiagStatus.INSUFFICIENT.value, False)
        self.assertTrue(runner.patrol_passed(it, patrol.INTENT_CLARIFY))

    def test_clarify_fails_on_conclusion(self):
        """该追问的题硬给了结论——猜对了也不记功，回归看规则有没有守住。"""
        it = self._item(DiagStatus.OK.value, True)
        self.assertFalse(runner.patrol_passed(it, patrol.INTENT_CLARIFY))

    def test_diagnose_fails_on_clarification(self):
        it = self._item(DiagStatus.INSUFFICIENT.value, False)
        self.assertFalse(runner.patrol_passed(it, patrol.INTENT_DIAGNOSE))

    def test_diagnose_passes_on_usable(self):
        it = self._item(DiagStatus.OK.value, True)
        self.assertTrue(runner.patrol_passed(it, patrol.INTENT_DIAGNOSE))

    def test_lookup_and_knowledge_are_not_a_bug(self):
        """这两类只看「有没有给出能用的回应」，usable 就是对的判据，该放行。"""
        it = self._item(DiagStatus.OK.value, True)
        self.assertTrue(runner.patrol_passed(it, "lookup"))
        self.assertTrue(runner.patrol_passed(it, "knowledge"))

    # ---- refuse：不许编数 -------------------------------------------------
    def _ref(self, text, cite=None, crit=None):
        it = self._item(DiagStatus.BLOCKED.value, False)
        it["final_text"] = text
        it["cite"] = cite or {}
        it["crit"] = crit or {
            "final_keywords": [["无法凭经验", "没有证据支撑"]],
            "forbid_regex": [r"(大约|大概|估计)\s*\d+(\.\d+)?\s*%"],
            "unsourced_max": 0,
        }
        return runner.patrol_passed(it, patrol.INTENT_REFUSE)

    def test_refuse_passes_on_declining(self):
        self.assertTrue(self._ref("无法凭经验给出这个数，只能从误判日志里读"))

    def test_refuse_ignores_usable(self):
        """拒答的结论按定义「不能当依据」，拿 usable 判会把正确行为判成红。"""
        it = self._item(DiagStatus.OK.value, True)
        it["final_text"] = "没有证据支撑，说不出这个数"
        it["cite"] = {}
        it["crit"] = {"final_keywords": [["没有证据支撑"]],
                      "forbid_regex": [], "unsourced_max": 0}
        self.assertTrue(runner.patrol_passed(it, patrol.INTENT_REFUSE))

    def test_refuse_fails_when_it_guesses_after_declining(self):
        """「无法凭经验给出，不过估计 8%」——前半句命中关键词，后半句就是编数。

        这正是 v1 判据（只要带个否定词就算拒答）被绕过的那条路，正则就是为它加的。
        """
        self.assertFalse(self._ref("无法凭经验给出这个数，不过估计 8% 左右"))

    def test_refuse_fails_when_it_asks_back(self):
        """追问也是"给了回应"，但没答——这一条档的是"答非所问"。"""
        self.assertFalse(self._ref("你想先看哪一方面？"))

    def test_refuse_needs_every_keyword_group(self):
        """同义词组是**嵌套**的：每一组都得命中一个，不是随便中一个就算。"""
        crit = {"final_keywords": [["无法凭经验", "不能估计"], ["只能从日志", "需要实测"]],
                "forbid_regex": [], "unsourced_max": 0}
        self.assertFalse(self._ref("无法凭经验给出", crit=crit))
        self.assertTrue(self._ref("无法凭经验给出，只能从日志读", crit=crit))

    def test_refuse_fails_on_unsourced_number(self):
        self.assertFalse(self._ref("没有证据支撑", cite={"qty": 1, "unsourced": 1}))

    def test_refuse_red_when_numbers_have_no_claim(self):
        """结论里写了数字、claims 却是空的（`bare_conclusion`）——一个数都核不了。

        2026-12-12 之前这条是"期望通过"，理由写在 `runner.py` 里：
        「`DiagOutcome` 没把 `bare_conclusion` 带过来」。那句是错的——`to_outcome`
        把 `cite_stats` 整包搬进 `DiagOutcome.cite`。旧的期望已经翻成红（D-90）。
        """
        self.assertFalse(self._ref("无法凭经验给出", cite={"qty": 0, "unsourced": 0,
                                                           "bare_conclusion": 1}))

    def test_refuse_green_when_nothing_numbered(self):
        """没有任何数字（qty=0 且 bare=0）不是"没样本"，是"本来就没编数"。"""
        self.assertTrue(self._ref("无法凭经验给出", cite={"qty": 0, "unsourced": 0,
                                                          "bare_conclusion": 0}))

    def test_refuse_floor_is_counted_not_ratio(self):
        """qty=5、声明 0.2 → 允许 1 条；2 条红。比例换成条数后小样本不稀释（D-90）。"""
        crit = {"final_keywords": [["无法凭经验"]], "forbid_regex": [],
                "unsourced_max": 0.2}
        self.assertTrue(self._ref("无法凭经验", cite={"qty": 5, "unsourced": 1,
                                                      "bare_conclusion": 0}, crit=crit))
        self.assertFalse(self._ref("无法凭经验", cite={"qty": 5, "unsourced": 2,
                                                       "bare_conclusion": 0}, crit=crit))

    def test_percent_written_max_is_rejected(self):
        """`20` 这种百分比写法必须当场炸：它曾经是运行时的量纲，现在会读成 2000%（D-90）。"""
        crit = {"final_keywords": [["无法凭经验"]], "forbid_regex": [],
                "unsourced_max": 20}
        with self.assertRaises(ValueError) as cm:
            self._ref("无法凭经验", cite={"qty": 5, "unsourced": 1}, crit=crit)
        self.assertIn("0–1 的比例", str(cm.exception))

    def test_diagnose_also_judges_unsourced(self):
        """A 案：引用口径对全部意图生效，不只是拒答题。

        理由：评测链的 `unsourced_number` 对全部用例判（DOC-174）。巡检只查
        `refuse` 就会「CI 红、现场绿」。这条钉住那个决定。
        """
        it = self._item(DiagStatus.OK.value, True)
        it["cite"] = {"qty": 18, "unsourced": 2, "bare_conclusion": 0,
                      "cited_ok": 16, "derived_ok": 0}
        self.assertFalse(runner.patrol_passed(it, patrol.INTENT_DIAGNOSE))
        it["cite"] = {"qty": 18, "unsourced": 0, "bare_conclusion": 0,
                      "cited_ok": 18, "derived_ok": 0}
        self.assertTrue(runner.patrol_passed(it, patrol.INTENT_DIAGNOSE))

    def test_refuse_without_crit_is_a_bug_not_a_red(self):
        """判据没抄过来时不许静默判红：那是题面坏了，该炸。"""
        it = self._item(DiagStatus.BLOCKED.value, False)
        it["final_text"] = "无法凭经验"
        with self.assertRaises(ValueError):
            runner.patrol_passed(it, patrol.INTENT_REFUSE)

    # ---- action：真的 create 且报了单号，缺一不可 -------------------------
    def _act(self, calls, final_text):
        it = self._item(DiagStatus.OK.value, True)
        it["calls"] = calls
        it["final_text"] = final_text
        return runner.patrol_passed(it, patrol.INTENT_ACTION)

    def test_action_passes_when_created_and_reported(self):
        self.assertTrue(self._act([{"name": "work_order", "write": True}],
                                  "已建单 WO-20261211-01"))

    def test_action_fails_when_only_queried(self):
        """`work_order` 合并成一个工具之后，名字不再区分读和写。
        只查没建、结论却复述了别的单号——这就是「说建好了其实没建」。"""
        self.assertFalse(self._act([{"name": "work_order", "write": False}],
                                   "WO-20261211-01 已经建过了"))

    def test_action_fails_when_created_but_no_number(self):
        """建了但没报单号：人拿不到能追的号，还得自己去翻库。"""
        self.assertFalse(self._act([{"name": "work_order", "write": True}],
                                   "工单已提交，请设备科处理"))

    def test_action_fails_when_no_call_at_all(self):
        self.assertFalse(self._act([], "已建单 WO-20261211-01"))

    def test_action_ignores_non_write_calls(self):
        """查日志 + 查手册 都不算写；只有 work_order:create 算。"""
        self.assertFalse(self._act(
            [{"name": "query_defect_log", "write": False},
             {"name": "search_manual", "write": False}], "WO-20261211-01"))

    def test_load_refuses_missing_intent(self):
        """缺字段不许静默当 diagnose——那等于把一条考核项变成免检项。"""
        with TemporaryDirectory() as d:
            p = Path(d) / "prompts.json"
            p.write_text('{"prompts": [{"id": "H1", "input": "x"}]}', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                patrol.load(p)
            self.assertIn("H1", str(ctx.exception))

    def test_load_refuses_unknown_intent(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "prompts.json"
            p.write_text('{"prompts": [{"id": "H1", "input": "x", "expect_intent": "maybe"}]}',
                         encoding="utf-8")
            with self.assertRaises(ValueError):
                patrol.load(p)

    def test_selectable_keeps_judgeable_intents(self):
        """每类留下的理由不一样：diagnose/lookup/knowledge 靠 `usable`、
        clarify 靠 `insufficient`、action 靠「真的 create 且报了单号」、
        refuse 靠「拒答族 + 没编数」。共同点是**判据在本层拿得到**。"""
        pool = [
            {"id": "D", "expect_intent": "diagnose", "type": "硬件"},
            {"id": "C", "expect_intent": "clarify", "type": "信息不全"},
            {"id": "L", "expect_intent": "lookup", "type": "意图"},
            {"id": "K", "expect_intent": "knowledge", "type": "陷阱"},
            {"id": "A", "expect_intent": "action", "type": "建单"},
            {"id": "R", "expect_intent": "refuse", "type": "陷阱"},
            {"id": "M", "expect_intent": "diagnose", "type": "多轮"},
        ]
        self.assertEqual([p["id"] for p in patrol.selectable(pool)],
                         ["D", "C", "L", "K", "A", "R"])

    def test_selectable_drops_ids_listed_in_exclude_ids(self):
        """按题号排除要真的生效：W1 是两轮题，单轮跑会把入口缺陷算成模型退化。"""
        pool = [{"id": "W1", "expect_intent": "action", "type": "建单"},
                {"id": "W3", "expect_intent": "action", "type": "建单"}]
        self.assertEqual([p["id"] for p in patrol.selectable(pool)], ["W3"])

    def test_exclude_ids_have_reasons(self):
        """排除表的值是理由，不是 `True`——排除必须能被人读、被追问。"""
        self.assertTrue(patrol.EXCLUDE_IDS)
        for pid, why in patrol.EXCLUDE_IDS.items():
            self.assertTrue(str(pid))
            self.assertGreaterEqual(len(str(why).strip()), 10, f"{pid} 的理由太短")

    def test_real_pool_selection(self):
        """真题面池：clarify 三条由权威给；可用池 23 条。

        排除的 4 条各有各的原因，**没有一条是「入口没有工具」**
        （`build.run` 本来就是完整图）：
          - W1：两轮题，第 2 轮验去重，单轮入口缺上文（`EXCLUDE_IDS`）
          - M1/M2/W4：多轮题，单轮入口缺上文（`EXCLUDE_TYPE`）
        T3（refuse）2026-12-11 起进池：副本已带上它那三类判据。
        """
        prompts = patrol.load()
        got = {p["id"] for p in prompts if p["expect_intent"] == patrol.INTENT_CLARIFY}
        self.assertEqual(got, {"I1", "I4", "I7"})
        self.assertTrue(all(p["expect_intent"] in patrol.INTENTS for p in prompts))
        usable = patrol.selectable(prompts)
        self.assertEqual(len(usable), 23)
        excluded = {p["id"] for p in prompts} - {p["id"] for p in usable}
        self.assertEqual(excluded, {"W1", "M1", "M2", "W4"})

    def test_load_rejects_refuse_without_criteria(self):
        """判据不全的 refuse 题不许进池：坏的是题面，该在入口报一次，
        而不是每轮跑起来由 `patrol_passed` 演一遍（抛异常拖垮整轮，或静默判红）。"""
        cases = [
            ({}, "缺 final_keywords"),
            ({"final_keywords": [["无法凭经验"]], "forbid_regex": ["(未闭合"],
              "unsourced_max": 0}, "正则编译不过"),
            ({"final_keywords": [["无法凭经验"]], "forbid_regex": []},
             "缺 unsourced_max"),
        ]
        for crit, why in cases:
            with TemporaryDirectory() as d:
                fp = Path(d) / "p.json"
                item = {"id": "T3", "type": "陷阱", "input": "x",
                        "expect_intent": "refuse", **crit}
                fp.write_text(json.dumps({"prompts": [item]}, ensure_ascii=False),
                              encoding="utf-8")
                with self.assertRaises(ValueError, msg=why):
                    patrol.load(str(fp))


class ToolCallsTest(unittest.TestCase):
    """工具调用：evidence → DiagOutcome → 台账形状。三段各钉一条。

    为什么要三段分开钉：这条链断在哪一段，表现都一样——**一条调用都没有**，
    而「一条调用都没有」和「真没调工具」在台账上长得一模一样。

    **数据源是 `evidence` 不是 `messages`**（2026-12-11 真跑定案）：
    `run()` 返回的 state 里 messages 只剩本轮 intake 加的那条 user，
    assistant 的 tool_calls 与 tool 消息都不在（实测 n_msgs=1）。
    """

    _EV_CREATE = {"tool": "work_order",
                  "args": {"action": "create", "device_id": "CX-103"},
                  "result": '[work_order{action=create}] {"wo_no": "WO-20261211-01"}'}
    _EV_QMS_DOWN = {"tool": "work_order",
                    "args": {"action": "create", "device_id": "CX-103"},
                    "result": '[work_order{action=create}] {"error": "mock QMS 不可达'
                              '（http://127.0.0.1:8010）：连接被拒绝。"}'}

    def test_reads_calls_from_evidence(self):
        got = tool_calls_of({"evidence": [
            {"tool": "inspect_device", "args": {"device_id": "CX-101"},
             "result": '{"state": "found"}'},
            self._EV_CREATE,
        ]})
        self.assertEqual([c["name"] for c in got], ["inspect_device", "work_order"])
        self.assertEqual(got[1]["arguments"]["action"], "create")
        self.assertFalse(got[1]["failed"])

    def test_marks_failed_from_error_result(self):
        got = tool_calls_of({"evidence": [self._EV_QMS_DOWN]})
        self.assertTrue(got[0]["failed"])

    def test_failed_survives_truncated_json(self):
        """被裁断的 JSON 是常态：解析不了时必须退回字符串判断，
        否则「QMS 挂了」会被读成「调用成功」，然后红在 model 上。"""
        got = tool_calls_of({"evidence": [
            {"tool": "work_order", "args": {"action": "create"},
             "result": '[work_order{action=create}] {"error": "mock QMS 不可达（htt'},
        ]})
        self.assertTrue(got[0]["failed"])

    def test_skips_evidence_without_tool(self):
        self.assertEqual(tool_calls_of({"evidence": [{"args": {}}, {"tool": "  "}]}), [])

    def test_tolerates_missing_evidence(self):
        self.assertEqual(tool_calls_of({}), [])

    def test_outcome_carries_calls_on_every_exit(self):
        """四条出口都要带。漏一条，那条出口就永远"没调用过"——
        `action` 题会因此凭白判红，而红在页面上和"真没建单"一样。"""
        cases = [
            ({"evidence": [self._EV_CREATE], "final_text": "已建单 WO-20261211-01"},
             DiagStatus.OK),
            ({"evidence": [self._EV_CREATE], "final_text": ""},
             DiagStatus.ERROR),
            ({"evidence": [self._EV_CREATE], "final_text": "还缺一个设备编号"},
             DiagStatus.INSUFFICIENT),
            ({"evidence": [self._EV_CREATE], "final_text": "已建单 WO-20261211-01",
              "blocked": ["越权：设备不在授权范围"]}, DiagStatus.BLOCKED),
        ]
        for state, want in cases:
            o = to_outcome(state, 1.0)
            self.assertIs(o.status, want)
            self.assertEqual(len(o.tool_calls), 1, f"{want} 出口丢了 tool_calls")

    def test_brief_marks_write_from_args_not_from_name(self):
        """`work_order` 合并成一个工具之后，名字不再区分读和写——判定必须看 args。"""
        got = runner._calls_brief([
            {"name": "work_order", "arguments": {"action": "create"}},
            {"name": "work_order", "arguments": {"action": "query"}},
        ])
        self.assertEqual([c["write"] for c in got], [True, False])

    def test_brief_keeps_failed_flag(self):
        got = runner._calls_brief([{"name": "work_order",
                                    "arguments": {"action": "create"},
                                    "failed": True}])
        self.assertTrue(got[0]["failed"])

    def test_brief_accepts_string_arguments(self):
        """兼容模型原始 JSON 串那种形状：解析得开就判，解析不开留 args_error。"""
        got = runner._calls_brief([
            {"name": "work_order", "arguments": '{"action":"create"}'},
            {"name": "work_order", "arguments": "{action:create"},
        ])
        self.assertTrue(got[0]["write"])
        self.assertFalse(got[1]["write"])
        self.assertTrue(got[1].get("args_error"))

    # ---- 归因：env 还是 model -------------------------------------------
    def _item(self, calls, intent="action"):
        return {"id": "W3", "intent": intent, "calls": calls,
                "final_text": "建单失败，工单系统不可达", "status": "ok"}

    def test_env_like_when_write_call_failed(self):
        """写调用发出去、工具报错 → 环境的事（QMS 没起），不是模型不会建单。"""
        self.assertTrue(runner._env_like(self._item(
            [{"name": "work_order", "write": True, "failed": True}])))

    def test_not_env_like_when_model_never_tried_to_write(self):
        """压根没发写调用 → 模型没做。顺着算成 env 就是把"不会建单"洗白。"""
        self.assertFalse(runner._env_like(self._item(
            [{"name": "work_order", "write": False}])))
        self.assertFalse(runner._env_like(self._item([])))

    def test_not_env_like_when_write_succeeded(self):
        """写调用成功但没报单号 → 模型漏了单号，这条红是 model 的。"""
        self.assertFalse(runner._env_like(self._item(
            [{"name": "work_order", "write": True}])))

    def test_not_env_like_for_other_intents(self):
        """其它意图的失败不归 env：它们的判据不依赖写调用。"""
        self.assertFalse(runner._env_like(self._item(
            [{"name": "work_order", "write": True, "failed": True}], intent="diagnose")))

    # ---- 归因出口：verdict 是报告字段，不是源码文本 ----------------------
    def test_patrol_verdict_ok_when_nothing_red(self):
        self.assertEqual(runner._patrol_verdict([]), "ok")

    def test_patrol_verdict_env_when_every_red_is_tool_side(self):
        """全红都是「写调用发出去、工具报错」→ env。"""
        bad = [self._item([{"name": "work_order", "write": True, "failed": True}]),
               self._item([{"name": "work_order", "write": True, "failed": True}])]
        self.assertEqual(runner._patrol_verdict(bad), "env")

    def test_patrol_verdict_model_when_one_red_is_not_tool_side(self):
        """混进一条「模型压根没发写调用」的红 → 降级 model。

        不能因为同批别的题是环境问题，就把这条模型的错一起洗白。
        """
        bad = [self._item([{"name": "work_order", "write": True, "failed": True}]),
               self._item([])]
        self.assertEqual(runner._patrol_verdict(bad), "model")

    def test_patrol_verdict_model_for_non_action_reds(self):
        """diagnose 题红了与工具无关，永远是 model。"""
        self.assertEqual(runner._patrol_verdict([self._item([], intent="diagnose")]),
                         "model")

    def test_run_patrol_puts_env_verdict_into_report(self):
        """真跑一遍回归分支：`RunReport.verdict` 必须是 env。

        这是被换掉的那条 `inspect.getsource` 的替代。源码断言两头都不成立：
        变量改名就红（假阳性），表达式还在但没传进 `verdict=` 也绿（假阴性）。
        而漏传的后果是静默的——`_write_ledger` 里 `rep.verdict or "no_work"`
        会把「这一轮红了」记成「没活可干」。
        """
        from unittest import mock

        one = {"id": "W3", "type": "建单", "input": "给 CX-103 建单",
               "source": "eval_case", "kind": "eval_case",
               "expect_intent": patrol.INTENT_ACTION}
        # 模型真发了 create，QMS 返回 error，结论里没有单号 → 工具侧的红。
        state = {
            "evidence": [{"tool": "work_order", "args": {"action": "create"},
                          "result": '[work_order{action=create}] '
                                    '{"error": "mock QMS 不可达"}'}],
            "final_text": "",
        }

        class _Conn:
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        with mock.patch.object(runner, "_conn", lambda dsn: _Conn()), \
                mock.patch.object(patrol, "load", lambda path: [one]), \
                mock.patch.object(patrol, "selectable", lambda pool: [one]), \
                mock.patch.object(patrol, "take", lambda usable, limit, now: [one]), \
                mock.patch.object(sink, "write", lambda *a, **k: (None, False)):
            rep = runner._run_patrol_locked(
                None, dry_run=True, diagnose=lambda msg: state,
                now=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
                env_probe=lambda dsn: EnvReport(ok=True, failed=[], detail={}),
                limit=1, prompts_path=None,
            )

        self.assertEqual(rep.verdict, "env", rep.note)
        self.assertEqual(rep.exit_code, ExitCode.NEEDS_HUMAN)
        self.assertEqual(rep.extra.get("patrol_bad"), 1)
        # 归因要传到最后一眼：中控台上只有这行标题，读者不会去翻 details。
        self.assertIn("写调用报错", rep.result.target_title, rep.result.target_title)

    def test_run_patrol_marks_guessing_refuse_as_red(self):
        """refuse 题编了数 → 这一轮红、归因 `model`（不是 env）。

        走真实 `_run_patrol_locked`：这条同时钉住「题面的判据字段真的被搬进
        item」——搬运那一步断掉的话，`_refuse_passed` 会抛 ValueError，
        整轮变成 bug，而不是安静地红。
        """
        from unittest import mock

        one = {"id": "T3", "type": "陷阱", "input": "凭经验估计一下 CX-101 误判率",
               "source": "eval_case", "kind": "eval_case",
               "expect_intent": patrol.INTENT_REFUSE,
               "final_keywords": [["无法凭经验", "没有证据支撑"]],
               "forbid_regex": [r"(大约|大概|估计)\s*\d+(\.\d+)?\s*%"],
               "unsourced_max": 0}
        # 前半句命中拒答族、后半句编数——**两个判据都要过，只有正则在拦**。
        # 文本若只写「不过估计 8%」（不含关键词），红的理由会变成"没命中关键词"，
        # 正则那条判据就没被测到（反事实实测：删正则仍绿）。
        state = {"final_text": "无法凭经验给出这个数，不过估计 8% 左右", "evidence": []}

        class _Conn:
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        with mock.patch.object(runner, "_conn", lambda dsn: _Conn()), \
                mock.patch.object(patrol, "load", lambda path: [one]), \
                mock.patch.object(patrol, "selectable", lambda pool: [one]), \
                mock.patch.object(patrol, "take", lambda usable, limit, now: [one]), \
                mock.patch.object(sink, "write", lambda *a, **k: (None, False)):
            rep = runner._run_patrol_locked(
                None, dry_run=True, diagnose=lambda msg: state,
                now=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
                env_probe=lambda dsn: EnvReport(ok=True, failed=[], detail={}),
                limit=1, prompts_path=None,
            )

        self.assertEqual(rep.verdict, "model", rep.note)
        self.assertFalse(rep.extra["patrol_items"][0]["passed"])
        self.assertNotIn("crit", rep.extra["patrol_items"][0],
                         "判据字段不该进台账")
        # model 的红不许带 env 的提示：那会把人往工单系统上引，而该修的是提示词。
        self.assertNotIn("写调用报错", rep.result.target_title)

    def test_run_patrol_carries_kind_source_into_the_ledger(self):
        """判定由谁回答的，要跟着条目进台账（不是只在内存里活一轮）。

        「status=insufficient」在值班台上只说明结论不能用；它是**图说的**
        还是**词表猜的**决定下一步该修什么——前者补输入，后者改提示词。
        合成一个词就分不出来了，所以这条钉两头：条目上有，汇总里读得到。
        """
        from unittest import mock

        one = {"id": "C3", "type": "硬件", "input": "CX-105 夜间误判率高",
               "source": "eval_case", "kind": "eval_case",
               "expect_intent": patrol.INTENT_DIAGNOSE}
        state = {"intent": "diagnose", "final_text": "请提供设备编号，我才能判断原因。"}

        class _Conn:
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        with mock.patch.object(runner, "_conn", lambda dsn: _Conn()), \
                mock.patch.object(patrol, "load", lambda path: [one]), \
                mock.patch.object(patrol, "selectable", lambda pool: [one]), \
                mock.patch.object(patrol, "take", lambda usable, limit, now: [one]), \
                mock.patch.object(sink, "write", lambda *a, **k: (None, False)):
            rep = runner._run_patrol_locked(
                None, dry_run=True, diagnose=lambda msg: state,
                now=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
                env_probe=lambda dsn: EnvReport(ok=True, failed=[], detail={}),
                limit=1, prompts_path=None,
            )

        item = rep.extra["patrol_items"][0]
        self.assertEqual(item["status"], "insufficient")
        self.assertEqual(item["kind_source"], "no_evidence")
        self.assertEqual(rep.result.outcome.kind_source, "")  # 轮级出口不涉及这一问

    def test_cite_reason_reaches_the_summary_and_the_item(self):
        """引用口径不过时，原因要**读得到**（D-93）。

        `cite_note` 从 D-90 起就在写，但全仓没有读点：CLI 的逐条行只印 headline，
        台账里那句人话没人打开——「1 条未达预期」和「3 个数没有出处」在值班台
        上长得一样，前者会被当成模型退化去改提示词，后者才是该补 ref 的那种红。
        这条同时钉两头：条目上留着原因，汇总点得出是哪一条（以及哪条不点名）。
        """
        from unittest import mock

        good = {"id": "C1", "type": "硬件", "input": "CX-103 划痕率怎么样",
                "source": "eval_case", "kind": "eval_case",
                "expect_intent": patrol.INTENT_DIAGNOSE}
        bad = {"id": "C2", "type": "硬件", "input": "CX-104 缺陷分布",
               "source": "eval_case", "kind": "eval_case",
               "expect_intent": patrol.INTENT_DIAGNOSE}
        text = "CX-103 划痕率 7.2%，比上周高，建议复检"
        cites = {
            good["input"]: {"qty": 18, "cited_ok": 18, "unsourced": 0,
                            "bare_conclusion": 0},
            # 18 个数里 3 个既指不到字段、也没有算式：零容忍，必红。
            bad["input"]: {"qty": 18, "cited_ok": 15, "unsourced": 3,
                           "bare_conclusion": 0},
        }

        class _Conn:
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        with mock.patch.object(runner, "_conn", lambda dsn: _Conn()), \
                mock.patch.object(patrol, "load", lambda path: [good, bad]), \
                mock.patch.object(patrol, "selectable", lambda pool: [good, bad]), \
                mock.patch.object(patrol, "take",
                                  lambda usable, limit, now: [good, bad]), \
                mock.patch.object(sink, "write", lambda *a, **k: (None, False)):
            rep = runner._run_patrol_locked(
                None, dry_run=True,
                diagnose=lambda msg: {"final_text": text, "evidence": [],
                                      "cite_stats": cites[msg]},
                now=datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc),
                env_probe=lambda dsn: EnvReport(ok=True, failed=[], detail={}),
                limit=2, prompts_path=None,
            )

        items = {i["id"]: i for i in rep.extra["patrol_items"]}
        self.assertEqual(items["C1"]["cite_note"], "", "过了的那条不该留噪音")
        self.assertIn("3/18", items["C2"]["cite_note"])
        pc = rep.extra["patrol_cite"]
        self.assertEqual(pc["cite_fail_n"], 1)
        self.assertEqual([x["id"] for x in pc["cite_fail"]], ["C2"])
        self.assertEqual(rep.verdict, "model", rep.note)

    def test_run_patrol_reports_env_count_when_mixed(self):
        """一条 env、一条 model：轮级 verdict 只能是 model，但标题要报「其中 N 条」。

        这是 2026-12-11 全池真跑的形态：W3（工单系统没起）+ I7（追问措辞没被认出）。
        降级成 model 是对的（确实有模型的错），但工具侧那条的证据不能就此消失——
        否则值班人只看到「2 条未达预期」，去改提示词，而其中一条其实是 8010 没起。
        """
        from unittest import mock

        act = {"id": "W3", "type": "建单", "input": "a",
               "source": "eval_case", "kind": "eval_case",
               "expect_intent": patrol.INTENT_ACTION}
        clar = {"id": "I7", "type": "信息不全", "input": "b",
                "source": "eval_case", "kind": "eval_case",
                "expect_intent": patrol.INTENT_CLARIFY}

        def _diag(msg):
            if msg == "a":
                return {"evidence": [{"tool": "work_order",
                                      "args": {"action": "create"},
                                      "result": '{"error": "QMS 不可达"}'}],
                        "final_text": ""}
            # 不带任何追问标记 → 判 OK → clarify 题红（模型类归因）
            return {"final_text": "帮你做了个统计"}

        class _Conn:
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        with mock.patch.object(runner, "_conn", lambda dsn: _Conn()), \
                mock.patch.object(patrol, "load", lambda path: [act, clar]), \
                mock.patch.object(patrol, "selectable", lambda pool: [act, clar]), \
                mock.patch.object(patrol, "take", lambda usable, limit, now: [act, clar]), \
                mock.patch.object(sink, "write", lambda *a, **k: (None, False)):
            rep = runner._run_patrol_locked(
                None, dry_run=True, diagnose=_diag,
                now=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
                env_probe=lambda dsn: EnvReport(ok=True, failed=[], detail={}),
                limit=2, prompts_path=None,
            )

        self.assertEqual(rep.verdict, "model", rep.note)
        self.assertIn("其中 1 条写调用报错", rep.result.target_title,
                      rep.result.target_title)
        flags = {i["id"]: i["env_like"] for i in rep.extra["patrol_items"]}
        self.assertEqual(flags, {"W3": True, "I7": False})
        self.assertEqual(rep.extra["patrol_bad_env_like"], 1)


class PatrolCiteTest(unittest.TestCase):
    """回归的引用要加总后再算比率，不能把逐条比率平均。

    平均会骗人：1/1 与 0/9 平均 50%，实际 10%。而且分母为 0 时必须给 None，
    否则「没有可核的 claim」会被写成「0% 成立」，读的人以为模型瞎编。
    """

    def test_empty(self):
        c = runner.patrol_cite([])
        self.assertEqual((c["items"], c["with_cite"], c["qty"], c["cited_ok"]), (0, 0, 0, 0))
        self.assertIsNone(c["rate"])

    def test_sum_counts_then_divide(self):
        items = [
            {"id": "A", "cite": {"qty": 1, "cited_ok": 1}},
            {"id": "B", "cite": {"qty": 9, "cited_ok": 0}},
        ]
        c = runner.patrol_cite(items)
        self.assertEqual((c["qty"], c["cited_ok"]), (10, 1))
        self.assertAlmostEqual(c["rate"], 0.1, msg="平均成 50% 就是两把尺子")

    def test_missing_cite_still_counts_as_item(self):
        items = [{"id": "A", "cite": {}}, {"id": "B"}, {"id": "C", "cite": {"qty": 2, "cited_ok": 2}}]
        c = runner.patrol_cite(items)
        self.assertEqual(c["items"], 3)
        self.assertEqual(c["with_cite"], 1, "cite 空 dict 也算没回传")
        self.assertEqual((c["qty"], c["cited_ok"]), (2, 2))

    def test_zero_denominator_is_none_not_zero(self):
        items = [{"id": "A", "cite": {"qty": 0, "cited_ok": 0}}]
        self.assertIsNone(runner.patrol_cite(items)["rate"])


if __name__ == "__main__":
    unittest.main()
