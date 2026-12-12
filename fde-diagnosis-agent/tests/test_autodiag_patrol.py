"""定期回归模式：题面轮转、全绿也写事件、坏题面不许静默。

三条要钉的东西：
1. **轮转由时间算**，不存游标——同一时间槽重跑必须拿到同一批（幂等）。
2. **全绿也要写事件**，severity 落 amber；不写的话中控台永远停在最后一次红。
3. **题面读不了 / 池子空**，分别是 bug 与「没活可干」，不许混成一个码。
"""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from app.autodiag import patrol, runner
from app.autodiag.probe import EnvReport
from tests.test_autodiag import FakeConn

OK_TEXT = "根因是标定漂移，光源已到末期，先换灯再复标。"


def _prompts_file(tmp: Path, n: int = 3, intent: str = "diagnose") -> Path:
    """造一份题面夹具。`expect_intent` 是必填项——不填 `load()` 会拒读（那是有意的）。"""
    p = tmp / "p.json"
    p.write_text(json.dumps({
        "n": n,
        "prompts": [{"id": f"X{i}", "input": f"问题 {i}", "source": "eval_case",
                     "kind": "eval_case", "type": "硬件", "expect_intent": intent}
                    for i in range(n)],
    }, ensure_ascii=False), encoding="utf-8")
    return p


class TakeTest(unittest.TestCase):
    def setUp(self):
        self.ps = [{"id": str(i)} for i in range(6)]
        self.t1 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    def test_same_slot_is_idempotent(self):
        """同一小时槽内重跑，必须拿到同一批——这是「不存游标」的代价换来的确定性。"""
        a = [p["id"] for p in patrol.take(self.ps, 3, self.t1)]
        b = [p["id"] for p in patrol.take(self.ps, 3, self.t1.replace(minute=59))]
        self.assertEqual(a, b)

    def test_next_slot_moves_on(self):
        a = [p["id"] for p in patrol.take(self.ps, 3, self.t1)]
        b = [p["id"] for p in patrol.take(self.ps, 3, self.t1.replace(hour=11))]
        self.assertNotEqual(a, b)
        self.assertEqual(len(set(a) | set(b)), 6, "两个槽应覆盖不同的 3 条")

    def test_wraps_around(self):
        """取到尾部要环绕，不能短给。"""
        got = []
        for h in range(0, 6):
            got.extend(p["id"] for p in patrol.take(self.ps, 3, self.t1.replace(hour=h)))
        self.assertEqual(sorted(set(got)), sorted(p["id"] for p in self.ps))

    def test_limit_over_pool_returns_all(self):
        self.assertEqual(len(patrol.take(self.ps, 99, self.t1)), len(self.ps))

    def test_empty_pool(self):
        self.assertEqual(patrol.take([], 3, self.t1), [])


class PatrolRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.lock = self.dir / "a.lock"
        self.prompts = _prompts_file(self.dir, 3)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, conn, diagnose, record=None, dry_run=False, prompts=None):
        orig = runner._conn
        fake = FakeConn(rows=conn)
        runner._conn = lambda dsn: fake
        self.addCleanup(lambda: setattr(runner, "_conn", orig))
        calls = []

        def rec(**kw):
            calls.append(kw)
            return 1

        rep = runner.run_once(
            "postgresql://x", dry_run=dry_run, lock_path=self.lock,
            env_probe=lambda dsn: EnvReport(ok=True),
            from_prompts=True, limit=3,
            prompts_path=prompts or self.prompts,
            diagnose=diagnose, record=record or rec,
        )
        return rep, fake, calls

    def test_all_ok_is_amber_not_red(self):
        rep, conn, calls = self._run([None, {"alert_id": 9}],
                                     lambda msg: {"final_text": OK_TEXT})
        self.assertEqual(rep.exit_code, 0)
        self.assertEqual(rep.verdict, "ok")
        self.assertEqual(rep.red_count, 0)
        self.assertEqual(len(rep.extra["patrol_items"]), 3)
        insert = [c for c in conn.calls if "INSERT INTO gov_alert" in c[0]]
        self.assertEqual(len(insert), 1)
        self.assertEqual(insert[0][1][3], "amber", "全绿必须落 amber，不是 red")

    def test_bad_one_is_red_and_counts(self):
        rep, conn, calls = self._run([None, {"alert_id": 9}],
                                     lambda msg: {"final_text": ""})
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.verdict, "model")
        self.assertEqual(rep.red_count, 3, "三条都没结论，红数是 3，不是 1")
        insert = [c for c in conn.calls if "INSERT INTO gov_alert" in c[0]]
        self.assertEqual(insert[0][1][3], "red")

    def test_ledger_uses_own_check_id(self):
        _, _, calls = self._run([None, {"alert_id": 9}],
                                lambda msg: {"final_text": OK_TEXT})
        self.assertEqual(calls[0]["check_id"], patrol.CHECK_ID)
        self.assertNotEqual(patrol.CHECK_ID, "autodiag")
        self.assertEqual(calls[0]["red_count"], 0)

    def test_dry_run_rolls_back_and_skips_ledger(self):
        rep, conn, calls = self._run([None, {"alert_id": 9}],
                                     lambda msg: {"final_text": OK_TEXT},
                                     dry_run=True)
        self.assertEqual(calls, [], "dry-run 不许记账")
        self.assertEqual(conn.rolled, 1)
        self.assertEqual(conn.committed, 0)

    def test_clarify_prompt_asking_back_is_not_red(self):
        """端到端：同一次运行里，clarify 题追问算过、diagnose 题追问算红。

        这是 E-1 的回归钉子——纯函数测过了，还得证明 `runner` 真的用的是
        `passed` 而不是 `usable`（改错了纯函数测试照样绿）。
        """
        p = self.dir / "mixed.json"
        p.write_text(json.dumps({"n": 2, "prompts": [
            {"id": "I1", "input": "线体误判率突然飙升", "expect_intent": "clarify",
             "type": "信息不全"},
            {"id": "I2", "input": "CX-101 有点问题，你查一下", "expect_intent": "diagnose",
             "type": "信息不全"},
        ]}, ensure_ascii=False), encoding="utf-8")
        rep, conn, _ = self._run([None, {"alert_id": 9}],
                                 lambda msg: {"final_text": "还缺一个设备编号，请补充"},
                                 prompts=p)
        items = {i["id"]: i for i in rep.extra["patrol_items"]}
        self.assertTrue(items["I1"]["passed"], "clarify 题的追问必须算过")
        self.assertFalse(items["I2"]["passed"], "diagnose 题的追问必须算红")
        self.assertEqual(rep.red_count, 1)
        self.assertEqual(rep.exit_code, 1)
        insert = [c for c in conn.calls if "INSERT INTO gov_alert" in c[0]]
        self.assertEqual(insert[0][1][3], "red")

    def test_empty_pool_is_no_work_not_bug(self):
        empty = self.dir / "empty.json"
        empty.write_text(json.dumps({"n": 0, "prompts": []}), encoding="utf-8")
        rep, _, _ = self._run([], lambda msg: {"final_text": OK_TEXT}, prompts=empty)
        self.assertEqual(rep.status, "no_candidate")
        self.assertEqual(rep.exit_code, 0)
        self.assertEqual(rep.verdict, "no_work")

    def test_broken_prompts_is_bug_not_env(self):
        bad = self.dir / "bad.json"
        bad.write_text("{ 不是 json", encoding="utf-8")
        rep, _, _ = self._run([], lambda msg: {"final_text": OK_TEXT}, prompts=bad)
        self.assertEqual(rep.exit_code, 2)
        self.assertEqual(rep.verdict, "bug")


if __name__ == "__main__":
    unittest.main()
