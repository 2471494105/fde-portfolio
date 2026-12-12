"""两个行级写侧产出的 `locate` 长什么样（K-9 第二批）。

被测的是**写侧**：`judge_one`（ref_integrity）与 `_locate_of_contracts`（station_contract）。
读侧怎么用它是 `tests/test_autodiag_sample.py` 的事，闸怎么判是 `test_ids_contract.py` 的事。
三处分开测，因为错的形态不一样：写侧错会造出假主键（比没有更坏），读侧错会漏，
闸错会把好数据判红。
"""

import unittest
from importlib import import_module

cs = import_module("scripts.check_schema")
gate = import_module("scripts.check_ids_contract")


class _Cur:
    def __init__(self, one=None, many=None):
        self._one = one if one is not None else {}
        self._many = many or []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


class _Conn:
    """`judge_one` 只调两次 execute：先统计，有孤儿再取行。"""

    def __init__(self, stat, rows):
        self._stat = stat
        self._rows = rows
        self.sqls = []

    def execute(self, sql):
        self.sqls.append(sql)
        if len(self.sqls) == 1:
            return _Cur(one=self._stat)
        return _Cur(many=self._rows)


class JudgeOneLocateTest(unittest.TestCase):
    def test_orphan_rows_carry_locate(self):
        conn = _Conn({"total": 302, "nulls": 0, "orphans": 1}, [{"k": 9001, "v": "CX-999"}])
        got = cs.judge_one(conn, "defect_equip", "biz_defect_record", "equip_no",
                           "md_device", "equip_no", "rec_id")
        self.assertEqual(got["ids"], ["defect_equip#9001"])
        self.assertEqual(got["locate"], [{"table": "public.biz_defect_record", "pk": "9001"}])

    def test_clean_table_has_no_locate(self):
        conn = _Conn({"total": 40, "nulls": 0, "orphans": 0}, [])
        got = cs.judge_one(conn, "repair_defect", "biz_repair_order", "rec_id",
                           "biz_defect_record", "rec_id", "ro_no")
        self.assertEqual(got["locate"], [])
        self.assertEqual(got["ids"], [])

    def test_pk_is_bare_text(self):
        """`pk` 必须是裸主键：带上 `defect_equip#` 就成了 ids 的语义。"""
        conn = _Conn({"total": 1, "nulls": 0, "orphans": 1}, [{"k": 7, "v": "X"}])
        got = cs.judge_one(conn, "defect_equip", "biz_defect_record", "equip_no",
                           "md_device", "equip_no", "rec_id")
        self.assertNotIn("#", got["locate"][0]["pk"])
        self.assertNotIn(":", got["locate"][0]["pk"])

    def test_output_passes_the_gate(self):
        """写侧与闸接起来必须是绿的——单独测各自绿，接起来红，就是契约在两侧漂了。"""
        conn = _Conn({"total": 302, "nulls": 0, "orphans": 1}, [{"k": 9001, "v": "CX-999"}])
        got = cs.judge_one(conn, "defect_equip", "biz_defect_record", "equip_no",
                           "md_device", "equip_no", "rec_id")
        red, yellow = gate.audit([{"run_id": 1, "check_id": "ref_integrity",
                                   "details": {"ids": got["ids"], "locate": got["locate"]}}])
        self.assertEqual((red, yellow), ([], []))


class ContractsLocateTest(unittest.TestCase):
    def test_two_part_table_is_kept(self):
        got = cs._locate_of_contracts([{"table": "public.biz_work_order", "keys": ["WO-1"]}])
        self.assertEqual(got, [{"table": "public.biz_work_order", "pk": "WO-1"}])

    def test_one_part_table_gets_public_prefix(self):
        got = cs._locate_of_contracts([{"table": "biz_work_order", "keys": ["WO-1"]}])
        self.assertEqual(got, [{"table": "public.biz_work_order", "pk": "WO-1"}])

    def test_missing_table_is_skipped_not_faked(self):
        """缺表名时不许拼 `public.None`：假主键会让读侧「恰好」匹配到别的行。"""
        got = cs._locate_of_contracts([{"table": None, "keys": ["WO-1"]},
                                       {"keys": ["WO-2"]},
                                       {"table": "public.biz_defect_record", "keys": ["3"]}])
        self.assertEqual(got, [{"table": "public.biz_defect_record", "pk": "3"}])

    def test_every_key_becomes_one_row(self):
        got = cs._locate_of_contracts([{"table": "public.biz_work_order",
                                        "keys": ["WO-1", "WO-2", "WO-3"]}])
        self.assertEqual([x["pk"] for x in got], ["WO-1", "WO-2", "WO-3"])

    def test_contracts_without_keys_add_nothing(self):
        got = cs._locate_of_contracts([{"table": "public.biz_work_order", "keys": []},
                                       {"table": "public.biz_defect_record"}])
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()
