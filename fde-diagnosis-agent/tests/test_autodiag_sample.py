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
        else:
            self._mode = "rows"

    def fetchone(self):
        if self._mode == "details" and self.conn.details is not None:
            return {"details": self.conn.details}
        return None

    def fetchall(self):
        if self._mode == "pk":
            return [(self.conn.pk,)]
        if self._mode == "rows":
            return self.conn.rows
        return []


class FakeConn:
    def __init__(self, details=None, pk="alarm_id", rows=None):
        self.details = details
        self.pk = pk
        self.rows = rows or []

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


if __name__ == "__main__":
    unittest.main()
