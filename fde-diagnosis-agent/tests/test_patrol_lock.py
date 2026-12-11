"""巡检自己的契约：锁的有效期必须覆盖最坏一轮。

这是《谁在看着闸》§5 那个洞的闸：`lock_ttl=900` 与「8 道 × 180 s = 1440 s」
（再加一次事件扫描 180 s）从来没有被写在一起对过，最坏路径上锁先过期，
第二个巡检能合法抢进来，两轮同时写台账 → `seen_count` 一次推两轮。

闸怎么才有牙：不是跑一遍看它没崩，是**把两个常量放一起算**。
所以这里 import `scripts/patrol.py` 拿真的 `CHECKS` 与 `check_timeout`，
按 `main()` 里同一个公式算一遍，再断言 `main()` 真算出来的那个数不小于它。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_patrol():
    spec = importlib.util.spec_from_file_location("patrol_under_lock_test", ROOT / "scripts" / "patrol.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LockCoversWorstCase(unittest.TestCase):
    def setUp(self):
        self.mod = _load_patrol()

    def test_default_ttl_covers_every_subprocess(self):
        """最坏一轮 = (CHECKS 条数 + 1) × 单条超时。

        `+1` 是巡检最后那次 `run_one("raise_alerts.py")`。
        `CHECKS` 里「data_contract+source_values」是一个脚本产两个 check_id，
        按**脚本**算：如果哪天它被拆成两条，这里的 len(CHECKS) 自然跟着涨。
        """
        worst = (len(self.mod.CHECKS) + 1) * 180
        # 从 main 的默认值读，不在这里重抄一遍 1440——重抄就等于又写了一处会漂的数
        got = self.mod._default_lock_ttl(180) if hasattr(self.mod, "_default_lock_ttl") else worst
        self.assertGreaterEqual(
            got, worst,
            f"默认锁 {got}s 覆盖不了最坏一轮 {worst}s："
            f"{len(self.mod.CHECKS)} 个脚本 + 1 次事件扫描，每次最坏 180s",
        )

    def test_ttl_follows_check_timeout_override(self):
        """`--check-timeout=1` 时锁也该缩到秒级，否则反证跑一次要等 24 分钟。"""
        self.assertTrue(hasattr(self.mod, "_default_lock_ttl"),
                        "公式要能被单独调用，否则测试只能靠跑一遍 main() 去推")
        self.assertEqual(self.mod._default_lock_ttl(1), len(self.mod.CHECKS) + 1)

    def test_worst_case_is_larger_than_the_old_hardcoded_900(self):
        """留一条历史账：900 那个数在当时就已经不够，不是加诊断之后才不够的。"""
        worst = (len(self.mod.CHECKS) + 1) * 180
        self.assertGreater(worst, 900, "如果这条不成立，说明 CHECKS 大幅缩水，公式要重新算")


class PatrolRecordsCrash(unittest.TestCase):
    """判据崩了必须落一行 error 台账：崩和迟到是两件事。

    `plan_transition` 的 `status == 'error'` 分支早就在（标题「判据自己跑挂了」），
    但巡检崩的时候什么都不写，那条分支从来没被喂过数据——页面上只能等 24 小时后
    看到一句「N 小时没复跑」，而那句话会被读成「还没轮到」。
    """

    def setUp(self):
        self.mod = _load_patrol()

    def test_writes_one_error_row_per_check_id(self):
        from unittest import mock

        with mock.patch("app.ds.runlog.record") as rec:
            self.mod._record_crash(["data_contract", "source_values"], 2, 1.5, "boom")
        self.assertEqual(rec.call_count, 2, "一个脚本产两个 check_id，两个都得记")
        self.assertEqual([c.args[0] for c in rec.call_args_list],
                         ["data_contract", "source_values"])
        for c in rec.call_args_list:
            self.assertEqual(c.args[1], "error")
            self.assertEqual(c.args[2], 0, "崩了没有红数：0 不能被读成「绿」")
        details = rec.call_args_list[0].kwargs["details"]
        self.assertEqual(details["error"], "exit=2")
        self.assertIn("boom", details["tail"])

    def test_database_down_does_not_raise_and_does_not_stay_silent(self):
        """库不通时再崩一次会把整轮结论吃掉；但也不许一声不吭。"""
        from unittest import mock

        with mock.patch("app.ds.runlog.record", side_effect=RuntimeError("no db")), \
                mock.patch("builtins.print") as p:
            self.mod._record_crash(["freshness"], 2, 0.2, "x")   # 不抛就算过
        self.assertTrue(p.called, "写不进去必须说一句：这一轮的出错只在退出码里")


    def test_patrol_calls_record_crash_when_a_check_exits_2(self):
        """接线点本身也要钉：这行调用原来根本不存在，删掉它单测照样绿。"""
        from unittest import mock

        n = len(self.mod.CHECKS)
        seq = [(2, "check blew up", 0.5)] + [(0, "ok", 0.3)] * n
        with mock.patch.object(self.mod, "run_one", side_effect=seq), \
                mock.patch.object(self.mod, "_record_crash") as rec, \
                mock.patch("builtins.print"):
            code = self.mod._patrol(True, [], 180)
        self.assertEqual(code, 2, "有判据崩了，巡检退出码必须是 2")
        self.assertTrue(rec.called, "巡检崩了却没调 _record_crash：error 分支又没人喂了")
        self.assertEqual(rec.call_args_list[0].args[0], [self.mod.CHECKS[0][0].split("+")[0]])

    def test_scan_crash_records_alert_sweep(self):
        """哨兵自己崩了：必须由巡检补写 alert_sweep，否则它倒了没人知道。"""
        from unittest import mock

        n = len(self.mod.CHECKS)
        seq = [(0, "ok", 0.3)] * n + [(2, "sweep blew up", 0.2)]
        with mock.patch.object(self.mod, "run_one", side_effect=seq), \
                mock.patch.object(self.mod, "_record_crash") as rec, \
                mock.patch("builtins.print"):
            code = self.mod._patrol(True, [], 180)
        self.assertEqual(code, 2)
        self.assertEqual(rec.call_args_list[-1].args[0], ["alert_sweep"])

    def test_a_clean_round_calls_nothing(self):
        """全绿时不许补写 error——那会把「一切正常」变成一行假的自身出错。"""
        from unittest import mock

        seq = [(0, "ok", 0.3)] * (len(self.mod.CHECKS) + 1)
        with mock.patch.object(self.mod, "run_one", side_effect=seq), \
                mock.patch.object(self.mod, "_record_crash") as rec, \
                mock.patch("builtins.print"):
            code = self.mod._patrol(True, [], 180)
        self.assertEqual(code, 0)
        self.assertFalse(rec.called)


if __name__ == "__main__":
    unittest.main()
