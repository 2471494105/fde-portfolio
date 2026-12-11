"""工作流层单测：Saga 引擎的正确性 + 建单补偿的三个拒绝条件。

两类测试刻意分开：
- 引擎测试用假步骤，只验「顺序、逆序、失败留痕」，不碰库不碰网络；
- 补偿测试打桩 `connect` 与 `_create_work_order`，验「什么情况下不许撤」。
  这一层最容易被写成「尽力而为」，所以每条拒绝条件都要有一条测试钉住。

跑法：cd fde-diagnosis-agent && .\\venv\\Scripts\\python.exe -X utf8 -m unittest tests.test_workflow_saga -v
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from app.workflow.saga import Saga, SagaConfigurationError, SideEffect, StepResult
from app.workflow.steps import CreateWorkOrderStep


class _FakeStep:
    """可编排的假步骤：记录被调了几次、有没有被补偿。"""

    def __init__(self, name: str, ok: bool = True, side_effect: SideEffect = SideEffect.COMPENSATABLE,
                 comp_ok: bool = True, raise_on_apply: bool = False) -> None:
        self.name = name
        self.ok = ok
        self.side_effect = side_effect
        self.comp_ok = comp_ok
        self.raise_on_apply = raise_on_apply
        self.applies = 0
        self.compensations = 0

    def apply(self) -> StepResult:
        self.applies += 1
        if self.raise_on_apply:
            raise RuntimeError("boom")
        return StepResult(ok=self.ok, value={"step": self.name},
                          error="" if self.ok else f"{self.name} 失败")

    def compensate(self, applied: StepResult) -> tuple[bool, str]:
        self.compensations += 1
        return self.comp_ok, "" if self.comp_ok else f"{self.name} 撤不掉"


class SagaEngineTest(unittest.TestCase):
    def test_all_success_never_compensates(self) -> None:
        steps = [_FakeStep(f"s{i}") for i in range(3)]
        out = Saga(steps).run()
        self.assertTrue(out.ok)
        self.assertEqual(out.done, ["s0", "s1", "s2"])
        self.assertEqual(out.undone, [])
        self.assertEqual(out.blocked, [])
        self.assertTrue(all(s.compensations == 0 for s in steps))

    def test_middle_failure_compensates_in_reverse(self) -> None:
        s1, s2, s3 = _FakeStep("a"), _FakeStep("b", ok=False), _FakeStep("c")
        out = Saga([s1, s2, s3]).run()
        self.assertFalse(out.ok)
        self.assertEqual(out.done, ["a"])
        self.assertEqual(out.undone, ["a"])
        self.assertEqual(s3.applies, 0, "失败之后的步骤不许再执行")
        self.assertIn("b 失败", out.error)

    def test_compensation_order_is_reverse_of_execution(self) -> None:
        order: list[str] = []

        class _Rec(_FakeStep):
            def compensate(self, applied: StepResult) -> tuple[bool, str]:
                order.append(self.name)
                return True, ""

        steps = [_Rec("x"), _Rec("y"), _Rec("z"), _FakeStep("boom", ok=False)]
        Saga(steps).run()
        self.assertEqual(order, ["z", "y", "x"])

    def test_compensation_failure_is_blocked_not_silent(self) -> None:
        s1 = _FakeStep("a", comp_ok=False)
        s2 = _FakeStep("b", ok=False)
        out = Saga([s1, s2]).run()
        self.assertFalse(out.ok)
        self.assertEqual(out.undone, [])
        self.assertEqual(len(out.blocked), 1)
        self.assertIn("撤不掉", out.blocked[0])

    def test_readonly_step_is_skipped_by_compensation(self) -> None:
        ro = _FakeStep("ro", side_effect=SideEffect.NONE)
        w = _FakeStep("w")
        boom = _FakeStep("boom", ok=False)
        out = Saga([ro, w, boom]).run()
        self.assertEqual(ro.compensations, 0, "只读步骤不该被补偿")
        self.assertEqual(out.undone, ["w"])

    def test_irreversible_step_rejected_when_not_last(self) -> None:
        steps = [_FakeStep("irr", side_effect=SideEffect.IRREVERSIBLE), _FakeStep("after")]
        with self.assertRaises(SagaConfigurationError):
            Saga(steps)

    def test_irreversible_step_allowed_as_last_and_not_undone(self) -> None:
        irr = _FakeStep("irr", ok=False, side_effect=SideEffect.IRREVERSIBLE)
        first = _FakeStep("first")
        out = Saga([first, irr]).run()
        self.assertFalse(out.ok)
        self.assertEqual(out.undone, ["first"], "失败的不可补偿步骤自己也无需撤")
        self.assertEqual(irr.compensations, 0)

    def test_apply_exception_counts_as_failure(self) -> None:
        s1 = _FakeStep("a")
        boom = _FakeStep("b", raise_on_apply=True)
        out = Saga([s1, boom]).run()
        self.assertFalse(out.ok)
        self.assertEqual(out.undone, ["a"])
        self.assertIn("RuntimeError", out.error)

    def test_empty_saga_rejected(self) -> None:
        with self.assertRaises(SagaConfigurationError):
            Saga([])

    def test_ledger_has_one_entry_per_apply_and_compensate(self) -> None:
        out = Saga([_FakeStep("a"), _FakeStep("b", ok=False)]).run()
        phases = [(e["phase"], e["step"]) for e in out.ledger]
        self.assertEqual(phases, [("apply", "a"), ("apply", "b"), ("compensate", "a")])


def _fake_conn(row) -> MagicMock:
    """构造 `with connect() as conn, conn.cursor() as cur:` 的替身。"""
    conn = MagicMock()
    conn.__enter__.return_value = conn
    cur = MagicMock()
    cur.fetchone.return_value = row
    conn.cursor.return_value.__enter__.return_value = cur
    return conn


class CreateWorkOrderCompensationTest(unittest.TestCase):
    def _step(self) -> CreateWorkOrderStep:
        return CreateWorkOrderStep("建单", "CX-101", "光源衰减", "optical_decay", "high",
                                   ["换光源"], ["manual://p12"])

    def test_apply_success_returns_order_id(self) -> None:
        with patch("app.workflow.steps._create_work_order",
                   return_value={"order_id": "WO-1", "deduped": False}):
            res = self._step().apply()
        self.assertTrue(res.ok)
        self.assertEqual(res.value["order_id"], "WO-1")

    def test_apply_error_is_failure(self) -> None:
        with patch("app.workflow.steps._create_work_order",
                   return_value={"error": "设备不在台账里"}):
            res = self._step().apply()
        self.assertFalse(res.ok)
        self.assertIn("设备不在台账里", res.error)

    def test_deduped_order_is_never_voided(self) -> None:
        """幂等命中时这张单不是本轮建的，撤它等于替别人关单。"""
        with patch("app.workflow.steps.connect") as conn:
            ok, why = self._step().compensate(
                StepResult(ok=True, value={"order_id": "WO-OLD", "deduped": True}))
        self.assertTrue(ok)
        self.assertIn("deduped", why)
        conn.assert_not_called()

    def test_pending_order_is_voided(self) -> None:
        with patch("app.workflow.steps.connect", return_value=_fake_conn(("WO-1",))) as conn:
            ok, why = self._step().compensate(StepResult(ok=True, value={"order_id": "WO-1"}))
        self.assertTrue(ok, why)
        self.assertEqual(conn.call_count, 1)

    def test_order_already_taken_over_refuses_to_void(self) -> None:
        """影响 0 行 = 已不是「待处理」，现场已接手，撤了会让人白干。"""
        with patch("app.workflow.steps.connect", return_value=_fake_conn(None)):
            ok, why = self._step().compensate(StepResult(ok=True, value={"order_id": "WO-1"}))
        self.assertFalse(ok)
        self.assertIn("人工确认", why)

    def test_missing_order_id_refuses(self) -> None:
        ok, why = self._step().compensate(StepResult(ok=True, value={}))
        self.assertFalse(ok)
        self.assertIn("order_id", why)


if __name__ == "__main__":
    unittest.main()
