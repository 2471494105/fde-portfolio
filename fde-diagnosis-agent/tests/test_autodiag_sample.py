"""`sample.locate_candidates` / `sample.locate` 的契约与归因（K-9）。

这里守的是两件事：
1. **不再猜**——`ids` 里带前缀一律不去剥，宁可返回 no_rows 也不剥出一条假主键；
2. **取不到要能说清原因**——no_rows / bad_contract / no_match / no_device_col
   四件事以前都写成同一个 `no_device`，也就是缺陷被当成能力边界的那条路。
"""

import unittest

from app.autodiag import sample


class FakeCur:
    def __init__(self, conn):
        self.conn = conn
        self._mode = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        if "gov_check_run" in s:
            self._mode = "details"
        elif "pg_index" in s:
            self._mode = "pk"
        elif "md_device" in s:
            self._mode = "master"
            self._asked = list(params[0]) if params else []
            self.conn.master_calls += 1
            if self.conn.master_raises:
                raise RuntimeError("主数据读不出来（测试造的）")
        else:
            self._mode = "rows"

    def fetchone(self):
        if self._mode == "details" and self.conn.details is not None:
            return {"details": self.conn.details}
        return None

    def fetchall(self):
        if self._mode == "pk":
            return [(self.conn.pk,)]
        if self._mode == "master":
            # `master=None` 表示「问到什么都算存在」，用来让不关心主数据的用例
            # 保持旧语义；要测「主数据没有这台」必须显式给 `master=[]`。
            if self.conn.master is None:
                return [(v,) for v in self._asked]
            return [(v,) for v in self.conn.master if v in self._asked]
        if self._mode == "rows":
            return self.conn.rows
        return []


class FakeConn:
    def __init__(self, details=None, pk="alarm_id", rows=None,
                 master=None, master_raises=False):
        self.details = details
        self.pk = pk
        self.rows = rows or []
        self.master = master
        self.master_raises = master_raises
        self.master_calls = 0

    def cursor(self):
        return FakeCur(self)


class CandidatesTest(unittest.TestCase):
    def test_locate_ok(self):
        cands, undeclared, broken = sample.locate_candidates(
            {"locate": [{"table": "public.biz_alarm", "pk": 3}]}
        )
        self.assertEqual(cands, [("public.biz_alarm", "3")])
        self.assertEqual((undeclared, broken), ("", ""))

    def test_locate_one_segment_table_is_broken(self):
        cands, _, broken = sample.locate_candidates(
            {"locate": [{"table": "biz_alarm", "pk": 3}]}
        )
        self.assertEqual(cands, [])
        self.assertIn("不是两段式", broken)

    def test_locate_empty_pk_is_broken(self):
        cands, _, broken = sample.locate_candidates(
            {"locate": [{"table": "public.biz_alarm", "pk": "  "}]}
        )
        self.assertEqual(cands, [])
        self.assertIn("pk 为空", broken)

    def test_locate_not_object(self):
        cands, _, broken = sample.locate_candidates({"locate": ["alarm:3"]})
        self.assertEqual(cands, [])
        self.assertIn("不是对象", broken)

    def test_legacy_two_segment_table_still_reads(self):
        """历史写法（table + 裸主键）继续支持——它本来就是对的，只是没写 locate。"""
        cands, undeclared, broken = sample.locate_candidates(
            {"table": "public.biz_defect_record", "ids": [4, 5]}
        )
        self.assertEqual(cands, [("public.biz_defect_record", "4"),
                                 ("public.biz_defect_record", "5")])
        self.assertEqual((undeclared, broken), ("", ""))

    def test_legacy_prefixed_ids_are_not_stripped(self):
        """`alarm:3` 不许剥成 `3`：剥出来的是猜的主键。"""
        cands, _, broken = sample.locate_candidates({"table": "public.biz_alarm", "ids": ["alarm:3"]})
        self.assertEqual(cands, [("public.biz_alarm", "alarm:3")])
        self.assertEqual(broken, "")

    def test_no_table_is_undeclared(self):
        cands, undeclared, broken = sample.locate_candidates({"ids": [4]})
        self.assertEqual(cands, [])
        self.assertEqual(broken, "")
        self.assertIn("没有 table", undeclared)


class LocateTest(unittest.TestCase):
    def test_hit(self):
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_alarm", "pk": 3}]},
            rows=[{"alarm_id": 3, "equip_no": "CX-106"}],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertEqual(reason, sample.REASON_OK)
        self.assertEqual(hit[0], "CX-106")
        self.assertIn("public.biz_alarm", hit[1])

    def test_no_run_id(self):
        hit, reason = sample.locate(FakeConn(), {"detail": {}})
        self.assertIsNone(hit)
        self.assertEqual(reason, sample.REASON_NO_RUN_ID)

    def test_no_rows(self):
        conn = FakeConn(details={"red_count": 3})
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertTrue(reason.startswith(sample.REASON_NO_ROWS))

    def test_bad_contract(self):
        conn = FakeConn(details={"table": "biz_alarm", "ids": ["alarm:3"]})
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertTrue(reason.startswith(sample.REASON_BAD_CONTRACT))

    def test_no_match(self):
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_alarm", "pk": 3}]},
            rows=[],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertTrue(reason.startswith(sample.REASON_NO_MATCH))

    def test_no_device_col(self):
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_work_order", "pk": "WO-1"}]},
            rows=[{"order_id": "WO-1", "station_id": "S1"}],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertEqual(reason, sample.REASON_NO_DEVICE_COL)

    def test_device_of_is_thin_wrapper(self):
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_alarm", "pk": 3}]},
            rows=[{"alarm_id": 3, "equip_no": "CX-106"}],
        )
        self.assertEqual(sample.device_of(conn, {"detail": {"run_id": 7}})[0], "CX-106")

    # ---- K-10：形状对但主数据没有，不是「设备」 -------------------------

    def test_orphan_equip_no_is_not_a_device(self):
        """`ref_integrity` 红的行，equip_no 按定义就不在 md_device。

        照旧返回 CX-999 的话，诊断会拿一台不存在的机器去查一圈，然后把
        「查不到」说成模型不行——这正是 K-10。
        """
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_defect_record", "pk": 9001}]},
            rows=[{"rec_id": 9001, "equip_no": "CX-999"}],
            master=[],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertTrue(reason.startswith(sample.REASON_DEVICE_NOT_MASTER))
        self.assertIn("CX-999", reason)
        self.assertIn("public.biz_defect_record", reason)

    def test_dirty_first_value_falls_through_to_a_real_one(self):
        """第一行是脏值、第二行是好的：要拿到好的那台，不能在第一行就交差。"""
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_defect_record", "pk": 9001},
                                {"table": "public.biz_defect_record", "pk": 9002}]},
            rows=[{"rec_id": 9001, "equip_no": "CX-999"},
                  {"rec_id": 9002, "equip_no": "CX-103"}],
            master=["CX-103"],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertEqual(reason, sample.REASON_OK)
        self.assertEqual(hit[0], "CX-103")

    def test_master_unreadable_is_not_silently_ok(self):
        """主数据读不出来时不许退回「按形状算数」——那就是把 K-10 又放回来。"""
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_defect_record", "pk": 9001}]},
            rows=[{"rec_id": 9001, "equip_no": "CX-999"}],
            master_raises=True,
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertTrue(reason.startswith(sample.REASON_MASTER_UNREADABLE))

    def test_master_is_asked_once_for_all_tables(self):
        """两张表各给一个设备号，主数据只该问一次——按表各问一次是 N+1。"""
        conn = FakeConn(
            details={"locate": [{"table": "public.biz_alarm", "pk": 3},
                                {"table": "public.biz_defect_record", "pk": 9001}]},
            rows=[{"alarm_id": 3, "equip_no": "CX-106"}],
            master=["CX-106"],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertEqual(reason, sample.REASON_OK)
        self.assertEqual(hit[0], "CX-106")
        self.assertEqual(conn.master_calls, 1, "两张表也只该问主数据一次")


    # ---- K-12：写侧搬来的隔离行（data_contract 的唯一入口） -------------

    def test_quarantine_sample_yields_a_real_device(self):
        """`data_contract` 没有 `locate`，只带隔离行；设备号要从 payload 里读出来。"""
        conn = FakeConn(
            details={"quarantine_samples": {"ts_in_future": [{
                "src_table": "defect_logs", "row_id": 4,
                "payload": {"id": 4, "device_id": "CX-101"}}]}},
            master=["CX-101"],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertEqual(reason, sample.REASON_OK)
        self.assertEqual(hit[0], "CX-101")
        self.assertIn("隔离区", hit[1], "依据说明要看得出这台是隔离行给的，不是回查行来的")
        self.assertIn("defect_logs#4", hit[1])
        # 只问了一次主数据，没有回查任何行表（payload 自带，不跨库）
        self.assertEqual(conn.master_calls, 1)

    def test_quarantine_sample_device_still_must_exist(self):
        """隔离行本身是脏行。它的 device_id 一样要过主数据，否则 K-10 换个门又进来。"""
        conn = FakeConn(
            details={"quarantine_samples": {"ts_in_future": [{
                "src_table": "defect_logs", "row_id": 4,
                "payload": {"id": 4, "device_id": "CX-999"}}]}},
            master=[],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertTrue(reason.startswith(sample.REASON_DEVICE_NOT_MASTER))
        self.assertIn("CX-999", reason)

    def test_quarantine_sample_without_device_col(self):
        conn = FakeConn(
            details={"quarantine_samples": {"ts_in_future": [{
                "src_table": "defect_logs", "row_id": 4,
                "payload": {"id": 4, "batch": "B20261101"}}]}},
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertIsNone(hit)
        self.assertEqual(reason, sample.REASON_NO_DEVICE_COL)

    def test_declared_locate_beats_quarantine_sample(self):
        """两个来源都在时，判据自己声明的行优先——它是行级定位，比隔离样例更准。"""
        conn = FakeConn(
            details={
                "locate": [{"table": "public.biz_alarm", "pk": 3}],
                "quarantine_samples": {"ts_in_future": [{
                    "src_table": "defect_logs", "row_id": 4,
                    "payload": {"id": 4, "device_id": "CX-101"}}]},
            },
            rows=[{"alarm_id": 3, "equip_no": "CX-106"}],
            master=["CX-101", "CX-106"],
        )
        hit, reason = sample.locate(conn, {"detail": {"run_id": 7}})
        self.assertEqual(reason, sample.REASON_OK)
        self.assertEqual(hit[0], "CX-106")
        self.assertIn("public.biz_alarm", hit[1])


if __name__ == "__main__":
    unittest.main()
