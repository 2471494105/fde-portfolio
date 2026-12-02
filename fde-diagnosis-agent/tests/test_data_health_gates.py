"""巡检层的判据测试：隔离区探针的几种红，以及脚本侧的判定。

这两个函数存在的理由一样：护栏写在代码里不算数，得有一次真实的输入把它触发过。
这里不连库，只钉住「什么算红」——真正造 +1 的那一步由 check_ds_incremental 第 [11] 步跑。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_ds_incremental as cdd  # noqa: E402
import data_health as dh  # noqa: E402


class QuarantineProbeGateTest(unittest.TestCase):
    """data_health 侧：只认三个真查库的数字，不认自评。"""

    def test_normal_evidence_passes(self):
        qp = {"before": 1, "after": 2, "restored": 1, "delta": 1, "ok": True}
        self.assertEqual(dh.quarantine_probe_issues(qp), [])

    def test_missing_evidence_is_red(self):
        """没有证据等于没验过——这正是「delta 恒 0」那种状态。"""
        for qp in ({}, {"before": None, "after": None, "restored": None}):
            with self.subTest(qp=qp):
                self.assertEqual(len(dh.quarantine_probe_issues(qp)), 1)

    def test_no_growth_is_red(self):
        qp = {"before": 1, "after": 1, "restored": 1, "ok": True}
        out = dh.quarantine_probe_issues(qp)
        self.assertEqual(len(out), 1)
        self.assertIn("没造出 +1", out[0])

    def test_not_restored_is_red(self):
        qp = {"before": 1, "after": 2, "restored": 2, "ok": True}
        out = dh.quarantine_probe_issues(qp)
        self.assertEqual(len(out), 1)
        self.assertIn("没回收干净", out[0])

    def test_self_reported_ok_is_ignored(self):
        """脚本说自己 ok，但数字不对——判据只认数字。"""
        qp = {"before": 1, "after": 1, "restored": 1, "ok": True}
        self.assertEqual(len(dh.quarantine_probe_issues(qp)), 1)

    def test_extra_growth_is_red_too(self):
        """一次涨 2 条也不对：探针只插一行，涨 2 说明还有别的行在动。"""
        qp = {"before": 1, "after": 3, "restored": 1, "ok": True}
        self.assertEqual(len(dh.quarantine_probe_issues(qp)), 1)


class ProdChainGateTest(unittest.TestCase):
    """data_health 侧：生产租户的版本链必须单独扫，自检绿不能替它作证。

    D-19：七步自检在 fcheck 租户跑，验的是"脚本自己会不会写历史"；生产租户
    client_a 那条链断了，报告却照样说 versioning 正常。这两件事的答案可以相反，
    所以必须各有一条判据。

    这里不构造"全绿"的最小输入：facts_issues 还会查删除传导、多租户隔离、
    列漂移等七八条，缺字段就各自报红，断言 len==1 会被它们干扰。
    要钉的只有一件事——**目标那条红在不在这批红里**。
    """

    BASE = {
        "versioning": {"old_closed": True, "new_supersedes_old": True,
                       "view_single_row": True},
        "uniqueness": {"rejected": True},
        "consistency": {"checked": True, "mismatched": []},
        "survives_sandbox_reset": {"facts_before": 36, "facts_after": 36,
                                   "sandbox_rows_after_truncate": 0},
        "policy": {"fact_keys": ["line", "station"], "valid_from_basis": "ingested"},
        "prod_versioning": {"tenant": "client_a", "rows": 43,
                            "superseded_total": 1, "supersedes_links": 0,
                            "multi_current": [], "orphan_closed": [],
                            "view_multi": [], "close_reasons": {},
                            "unregistered_reasons": {}, "orphan_n": 0,
                            "old_closed": True, "new_supersedes_old": True,
                            "view_single_row": True, "ok": True},
    }

    def test_green_prod_block_does_not_add_a_red(self):
        """生产段全绿时，prod 那条判据本身不该再多报一条。"""
        out = dh.facts_issues(self.BASE)
        self.assertFalse(any("生产租户" in x for x in out))

    def test_missing_prod_block_is_red(self):
        """自检有证据、生产没有 = 只验了脚本，没验客户数据。"""
        f = dict(self.BASE)
        f.pop("prod_versioning")
        out = dh.facts_issues(f)
        self.assertIn("生产租户的版本链没扫", "".join(out))

    def test_orphan_closed_is_red_even_when_selftest_green(self):
        """自检三项全 True，生产有 1 条没有后继——必须红，这正是 D-19 的形状。"""
        f = dict(self.BASE)
        f["prod_versioning"] = dict(self.BASE["prod_versioning"],
                                    new_supersedes_old=False,
                                    orphan_closed=[{"id": 265, "entity_id": "CX-101",
                                                    "fact_key": "line"}],
                                    ok=False)
        out = "".join(dh.facts_issues(f))
        self.assertIn("没有后继指回", out)
        self.assertIn("1 条", out)

    def test_multi_current_is_red(self):
        f = dict(self.BASE)
        f["prod_versioning"] = dict(self.BASE["prod_versioning"],
                                    old_closed=False,
                                    multi_current=[{"entity_id": "CX-101",
                                                    "fact_key": "line", "rows": 2}],
                                    ok=False)
        out = "".join(dh.facts_issues(f))
        self.assertIn("多条当前值", out)

    def test_unregistered_close_reason_is_red(self):
        """没登记的原因进不了任何判据，也读不出——必须红。"""
        f = dict(self.BASE)
        f["prod_versioning"] = dict(self.BASE["prod_versioning"],
                                    close_reasons={"batch_reload": 1},
                                    unregistered_reasons={"batch_reload": 1},
                                    ok=False)
        out = "".join(dh.facts_issues(f))
        self.assertIn("未登记的 close_reason", out)
        self.assertIn("batch_reload", out)

    def test_orphan_is_visible_but_not_red(self):
        """orphan 是"已如实标注的缺口"：不判红，但不能因此让检查假装没事。

        这条钉住的是取舍：改标签能让孤儿关闭不再命中 superseded 判据，
        但"有一条关闭说不出成因"这件事仍在。绿只表示没谎报。
        """
        f = dict(self.BASE)
        f["prod_versioning"] = dict(self.BASE["prod_versioning"],
                                    close_reasons={"orphan:no_successor": 1},
                                    orphan_n=1, ok=True)
        out = "".join(dh.facts_issues(f))
        self.assertNotIn("未登记的 close_reason", out)
        self.assertNotIn("没有后继指回", out)


class DirtyProbeGateTest(unittest.TestCase):
    """data_health 侧：客户脏样本必须六条 B 类全中。

    「四种形态一致」证明的是四条路径彼此相同，不证明那六条判据还有效：
    某条 SQL 写错、B 不再命中，四条路径会「一致地漏掉同一条」，照样一致。
    这组测试钉住的就是这个反向：少命中一条必须红。
    """

    GOOD = {"devices": 5, "logs": 10,
            "b_hit": ["B1", "B2", "B3", "B4", "B5", "B6"], "a_hit": ["A1"]}

    def test_all_six_hit_passes(self):
        self.assertEqual(dh.dirty_probe_issues(self.GOOD), [])

    def test_missing_probe_is_red(self):
        """没跑脏样本 = 「判据还认得脏数据」这件事没被证明。"""
        self.assertEqual(len(dh.dirty_probe_issues({})), 1)

    def test_one_contract_rule_missing_is_red(self):
        """B3 不命中：置信度区间那条判据失效了，而四种形态仍会「一致」绿。"""
        dp = dict(self.GOOD, b_hit=["B1", "B2", "B4", "B5", "B6"])
        out = dh.dirty_probe_issues(dp)
        self.assertEqual(len(out), 1)
        self.assertIn("B3", out[0])

    def test_all_missing_is_red(self):
        dp = dict(self.GOOD, b_hit=[])
        out = dh.dirty_probe_issues(dp)
        self.assertEqual(len(out), 1)
        self.assertIn("缺", out[0])

    def test_empty_sample_is_red(self):
        """样本文件没读到：devices/logs 为 0 不能当成「样本里没有脏数据」。"""
        dp = dict(self.GOOD, devices=0, logs=0)
        out = dh.dirty_probe_issues(dp)
        self.assertEqual(len(out), 1)
        self.assertIn("没读到", out[0])

    def test_hit_order_does_not_matter(self):
        dp = dict(self.GOOD, b_hit=["B6", "B1", "B4", "B2", "B5", "B3"])
        self.assertEqual(dh.dirty_probe_issues(dp), [])


class ProbeVerdictTest(unittest.TestCase):
    """脚本侧：落 JSON 之前先自己判一次。"""

    def test_good(self):
        ok, note = cdd.quarantine_probe_verdict(1, 2, 1)
        self.assertTrue(ok)
        self.assertIn("1 → 2", note)

    def test_no_growth(self):
        ok, note = cdd.quarantine_probe_verdict(1, 1, 1)
        self.assertFalse(ok)
        self.assertIn("没让隔离区涨 1 条", note)

    def test_left_rows_behind(self):
        ok, note = cdd.quarantine_probe_verdict(1, 2, 2)
        self.assertFalse(ok)
        self.assertIn("回收后剩", note)

    def test_from_empty_quarantine(self):
        """隔离区本来是空的也能测：0 → 1 → 0。"""
        self.assertTrue(cdd.quarantine_probe_verdict(0, 1, 0)[0])

    def test_probe_row_is_future_dated(self):
        """探针必须是未来时间：只有未来行必然进隔离区，不依赖任何水位。"""
        self.assertGreater(cdd.QUARANTINE_PROBE["ts"], "2027-01-01")


class TimeAxisGateTest(unittest.TestCase):
    """data_health 侧：时间轴登记与探针的几种红。

    K-3 的教训是「三个钟不一致时增量静默丢」。这里钉住的是：不一致必须变成红，
    而且不能靠增量脚本自评的 ok——自评和数字要分开看。
    """

    def _good(self):
        return {
            "registry": {"business_time_field": "ts"},
            "plan_ts_key": "ts",
            "static_issues": [],
            "static_ok": True,
            "probe": {"rows_added": 0, "left_behind": False, "ok": True},
            "ok": True,
        }

    def test_missing_evidence_is_red(self):
        for ta in ({}, None):
            with self.subTest(ta=ta):
                self.assertEqual(len(dh.time_axis_issues(ta)), 1)

    def test_inconsistent_registry_is_red(self):
        ta = self._good()
        ta["static_issues"] = ["本地水位记 _loaded_at、业务时间字段是 ts"]
        out = dh.time_axis_issues(ta)
        self.assertEqual(len(out), 1)
        self.assertIn("自相矛盾", out[0])

    def test_probe_that_landed_is_red(self):
        """业务时间早于水位的行被灌进来 = 代码读错了钟。"""
        ta = self._good()
        ta["probe"] = {"rows_added": 1, "left_behind": False, "ok": True}
        out = dh.time_axis_issues(ta)
        self.assertEqual(len(out), 1)
        self.assertIn("被灌进 1 条", out[0])

    def test_probe_left_row_behind_is_red(self):
        ta = self._good()
        ta["probe"] = {"rows_added": 0, "left_behind": True, "ok": True}
        out = dh.time_axis_issues(ta)
        self.assertEqual(len(out), 1)
        self.assertIn("没清理干净", out[0])

    def test_registry_not_used_is_red(self):
        """登记说 ts、plan 实际读别的字段：登记没被用上，等于没登记。"""
        ta = self._good()
        ta["plan_ts_key"] = "_loaded_at"
        out = dh.time_axis_issues(ta)
        self.assertEqual(len(out), 1)
        self.assertIn("不一致", out[0])

    def test_self_reported_ok_is_ignored(self):
        """脚本说 ok，但探针数字不对——判据只认数字。"""
        ta = self._good()
        ta["probe"] = {"rows_added": 2, "left_behind": False, "ok": True}
        self.assertEqual(len(dh.time_axis_issues(ta)), 1)

    def test_probe_evidence_missing_is_red(self):
        ta = self._good()
        ta["probe"] = {}
        out = dh.time_axis_issues(ta)
        self.assertEqual(len(out), 1)
        self.assertIn("证据不完整", out[0])

    def test_all_green_passes(self):
        self.assertEqual(dh.time_axis_issues(self._good()), [])


if __name__ == "__main__":
    unittest.main()
