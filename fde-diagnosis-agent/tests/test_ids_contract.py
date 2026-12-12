"""契约闸 `scripts/check_ids_contract.py` 的纯函数部分（K-9）。

不连库：`audit()` 只吃台账行。连库那半截已经在真库上验过
（4824 alarm_ack → CX-106、4825 defect_fields → CX-103）。
"""

import json
import unittest
from importlib import import_module
from pathlib import Path

gate = import_module("scripts.check_ids_contract")

ROOT = Path(__file__).resolve().parents[1]


def row(run_id, check_id, details):
    return {"run_id": run_id, "check_id": check_id, "details": details}


class AuditTest(unittest.TestCase):
    def test_must_have_without_locate_is_red(self):
        red, yellow = gate.audit([row(1, "alarm_ack", {"ids": ["alarm:3"]})])
        self.assertEqual(len(red), 1)
        self.assertIn("alarm_ack", red[0])
        self.assertEqual(yellow, [])

    def test_other_check_without_locate_is_yellow(self):
        red, yellow = gate.audit([row(1, "source_schema", {"ids": []})])
        self.assertEqual(red, [])
        self.assertEqual(yellow, ["source_schema"])

    def test_broken_locate_is_red_even_if_not_must_have(self):
        red, _ = gate.audit([row(1, "someone", {"locate": [{"table": "no_schema", "pk": 1}]})])
        self.assertEqual(len(red), 1)
        self.assertIn("不是两段式", red[0])

    def test_compliant_locate_is_green(self):
        red, yellow = gate.audit(
            [row(1, "alarm_ack", {"locate": [{"table": "public.biz_alarm", "pk": 3}]})]
        )
        self.assertEqual((red, yellow), ([], []))

    def test_only_latest_per_check_is_judged(self):
        """历史那条写在契约之前，不许拿它判红——回填等于改写历史。"""
        rows = [
            row(2, "alarm_ack", {"locate": [{"table": "public.biz_alarm", "pk": 3}]}),
            row(1, "alarm_ack", {"table": "biz_alarm", "ids": ["alarm:3"]}),
        ]
        red, yellow = gate.audit(rows)
        self.assertEqual((red, yellow), ([], []))

    def test_strict_turns_yellow_into_red(self):
        red, yellow = gate.audit([row(1, "source_schema", {})], strict=True)
        self.assertEqual(len(red), 1)
        self.assertEqual(yellow, [])


class CorpusIdentityTest(unittest.TestCase):
    """语料身份（K-13）：同一 `check_id` 挂两份 `dataset`，窗口内红、历史黄。

    为什么这条要测：`alerts` / `issues` 只按 `check_id` 取最近一行。两份语料共用
    一个 id 时，页面上的红数会在两次运行之间来回跳，而两边说的都不是「现在」。
    一手对照 OpenLineage《Naming Conventions》：dataset 身份 = namespace + name。
    """

    NOW = __import__("datetime").datetime(2026, 12, 12, 13, 0, tzinfo=__import__("datetime").timezone.utc)

    def _r(self, check_id, dataset, hours_ago):
        return {"check_id": check_id, "dataset": dataset,
                "ran_at": self.NOW - __import__("datetime").timedelta(hours=hours_ago)}

    def test_two_live_corpora_is_red(self):
        red, yellow = gate.corpus_conflicts(
            [self._r("source_schema", "client_a", 1), self._r("source_schema", "client_probe", 2)],
            now=self.NOW)
        self.assertEqual(len(red), 1)
        self.assertIn("source_schema", red[0])
        self.assertIn("24h 内", red[0])
        self.assertEqual(yellow, [])

    def test_second_corpus_only_in_history_is_yellow(self):
        red, yellow = gate.corpus_conflicts(
            [self._r("source_schema", "client_a", 1), self._r("source_schema", "client_probe", 100)],
            now=self.NOW)
        self.assertEqual(red, [])
        self.assertEqual(len(yellow), 1)
        self.assertIn("client_probe", yellow[0])

    def test_window_boundary(self):
        """23 小时算「在写」，25 小时算「历史」——边界要钉住，否则窗口会悄悄漂。"""
        red, _ = gate.corpus_conflicts(
            [self._r("x", "a", 1), self._r("x", "b", 23)], now=self.NOW)
        self.assertEqual(len(red), 1)
        red, yellow = gate.corpus_conflicts(
            [self._r("x", "a", 1), self._r("x", "b", 25)], now=self.NOW)
        self.assertEqual(red, [])
        self.assertEqual(len(yellow), 1)

    def test_single_corpus_is_silent(self):
        self.assertEqual(gate.corpus_conflicts([self._r("freshness", "fde_client", 0.5)],
                                               now=self.NOW), ([], []))

    def test_empty_dataset_is_not_a_second_corpus(self):
        """`alert_sweep` / `autodiag` 这类自审判据本来不写语料，空值不算第二份。"""
        rows = [self._r("alert_sweep", "", 1), self._r("alert_sweep", None, 2),
                self._r("alert_sweep", "fde_client @ gov_alert", 3)]
        self.assertEqual(gate.corpus_conflicts(rows, now=self.NOW), ([], []))

    def test_unparsable_timestamp_counts_as_history(self):
        """判不出时间就按历史算：宁可漏报一次红，也不许把没有时间的行当成「正在写」。"""
        rows = [self._r("x", "a", 1), {"check_id": "x", "dataset": "b", "ran_at": "昨晚"}]
        red, yellow = gate.corpus_conflicts(rows, now=self.NOW)
        self.assertEqual(red, [])
        self.assertEqual(len(yellow), 1)


class VerifyHarnessDoesNotRecordTest(unittest.TestCase):
    """验证夹具（`scripts/verify_*.py`）不许把探针跑写进正式台账。

    这条是 K-13 的真凶订正：台账里 `source_schema` 出现过第二份语料
    `client_probe`（2026-12-03 单行），来源就是 `verify_switch.py` 用
    `--client=client_probe` 跑真判据、没带 `--no-record`。后果不是「多了几行」：
    读侧按 `check_id` 取最近一行，探针一旦跑在巡检之后，页面就会拿探针的结论
    当客户现场。同类的还有 `verify_k5_fold.py`（临时 schema 上的一次 fail
    会顶替 `status_policy` 的最近一行）。

    判据**不解析调用**，直接找每一份 argv 列表（形如 `["scripts/check_x.py", ...]`），
    要求里面必须有 `--no-record`。上一版按 `run([` 找调用，漏掉了 `CASES` 表里
    先登记、后由 `run(argv)` 执行的六条——那正是探针所在的位置，变异反证时
    全绿，等于闸没关。argv 是唯一绕不过去的形状。

    为什么不含 `demo_closeout.py`：它的 `run_check(dsn, record)` **故意**带
    `record` 开关，演示要展示「回填进台账」这件事本身；夹具与演示的区别是
    前者不该留痕、后者以留痕为目的。
    """

    HARNESSES = ("verify_switch.py", "verify_k5_fold.py", "verify_unsupported.py")

    def _argvs(self):
        import re

        out = {}
        for name in self.HARNESSES:
            src = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            out[name] = [m.group(1) for m in
                         re.finditer(r'\[([^\[\]]*?"scripts/check_[^\[\]]*?)\]', src)]
        return out

    def test_every_check_invocation_is_dry(self):
        argvs = self._argvs()
        total = sum(len(v) for v in argvs.values())
        # 8（switch）+ 2（k5）+ 1（unsupported）。降下来说明解析器坏了，不是闸绿了。
        self.assertGreaterEqual(total, 11, "只解析到 %s 处调用：%s" % (total, argvs))
        naked = [(name, a) for name, v in argvs.items() for a in v if "--no-record" not in a]
        self.assertEqual(naked, [], "这些探针跑会写正式台账：%s" % naked)


class YellowReasonTest(unittest.TestCase):
    """黄名单必须带理由：说不清为什么不该迁，就不许当成「没排期」。

    这一组测的不是闸判得对不对，是**闸说的话对不对**。上一版打印
    「表级判据或还没迁移」，六种理由压成一句，读的人会照着它去补 `locate`。
    """

    def test_every_not_applicable_has_a_reason(self):
        for name, hit in gate.NOT_APPLICABLE.items():
            self.assertEqual(len(hit), 2, f"{name} 必须是 (理由码, 理由)")
            code, why = hit
            self.assertTrue(code, f"{name} 的理由码为空")
            self.assertTrue(why and why.strip(), f"{name} 的理由为空")

    def test_every_reason_code_has_a_label(self):
        """没有 label 的理由码会在打印时被整组丢掉——静默，且看起来像「没有黄」。"""
        for code, _ in gate.NOT_APPLICABLE.values():
            self.assertIn(code, gate.REASON_LABEL, f"理由码 {code} 没有打印标签")

    def test_must_have_and_not_applicable_do_not_overlap(self):
        """同一条既「必须迁」又「不该迁」= 两个真相，闸会先判红、登记表又说别改。"""
        self.assertEqual(set(gate.MUST_HAVE) & set(gate.NOT_APPLICABLE), set())

    def test_group_yellow_splits_by_code(self):
        groups, unknown = gate.group_yellow(["source_schema", "freshness", "某个新判据"])
        self.assertEqual(groups["column_level"], ["source_schema"])
        self.assertEqual(groups["table_level"], ["freshness"])
        self.assertEqual(unknown, ["某个新判据"])

    def test_unregistered_yellow_is_still_yellow_not_red(self):
        """「闸还没给理由」不等于「判据违约」：后者改判据，前者改文档。"""
        red, yellow = gate.audit([row(1, "某个新判据", {"ids": []})])
        self.assertEqual(red, [])
        self.assertEqual(yellow, ["某个新判据"])
        _, unknown = gate.group_yellow(yellow)
        self.assertEqual(unknown, ["某个新判据"])


class FixtureTest(unittest.TestCase):
    """变异表走 `--fixture`，夹具本身不能腐坏。

    它坏掉的症状很隐蔽：变异表仍然「控制组红」，但那是因为夹具写得不对，
    不是因为闸抓到了东西——两条路都会红，证的东西完全不同。
    """

    def test_fixture_is_compliant(self):
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        red, yellow = gate.audit(rows)
        self.assertEqual((red, yellow), ([], []), "夹具必须全部合规，否则变异表证不了任何事")

    def test_fixture_covers_every_must_have(self):
        """夹具少一条 MUST_HAVE，那条判据就在闸的盲区里，而闸还是绿的。"""
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual({r["check_id"] for r in rows}, set(gate.MUST_HAVE))

    def test_fixture_gives_only_locate(self):
        """夹具不许顺手带上旧的 `table` / `ids`：带上了，变异改了 locate 也可能绿，
        那样证的就是「旧字段还在」，不是「闸看得见 locate」。"""
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        for r in rows:
            self.assertEqual(set(r["details"]), {"locate"}, f"{r['check_id']} 的 details 只该有 locate")

    def test_fixture_is_newest_first(self):
        """`audit()` 靠「第一次见到就是最新」判，夹具顺序必须遵守，否则测的是别人。"""
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        ids = [r["run_id"] for r in rows]
        self.assertEqual(ids, sorted(ids, reverse=True))


if __name__ == "__main__":
    unittest.main()
