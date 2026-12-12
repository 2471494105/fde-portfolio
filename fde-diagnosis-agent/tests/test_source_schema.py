"""源端登记层的单测：观测、比对、拒跑三级。

重点不是"函数能跑通"，而是把卡 2 里写下的反例期望钉成断言：
  - 加一列 → 报出来（不能静默）
  - 删主键 → 拒跑
  - 一加一减 → 判为改名嫌疑，除非 renames 里声明过
"""

import json
import tempfile
import unittest
from pathlib import Path

from app.ds import source_schema as ss


def _write_csv(dirpath, header, name="probe.csv"):
    p = Path(dirpath) / name
    p.write_text(",".join(header) + "\n", encoding="utf-8")
    return p


class TestObserve(unittest.TestCase):
    def test_csv_header(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write_csv(d, ["equip_no", "prod_line"])
            obs = ss.observe_csv_header(p)
        self.assertEqual(sorted(obs), ["equip_no", "prod_line"])
        self.assertIsNone(obs["equip_no"]["type"])

    def test_csv_bom_and_blank_name(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bom.csv"
            p.write_text("\ufeffequip_no,prod_line\n", encoding="utf-8")
            self.assertEqual(sorted(ss.observe_csv_header(p)), ["equip_no", "prod_line"])
            bad = _write_csv(d, ["equip_no", ""], "bad.csv")
            with self.assertRaises(ValueError):
                ss.observe_csv_header(bad)

    def test_odoo_fields(self):
        text = (
            "name = fields.Char('Name', required=True)\n"
            "sequence = fields.Integer()\n"
            "    note = fields.Html('Notes')\n"
            "not_a_field = 1\n"
        )
        got = ss.parse_odoo_fields(text)
        self.assertEqual(sorted(got), ["name", "note", "sequence"])
        self.assertTrue(got["name"]["required"])
        self.assertEqual(got["sequence"]["type"], "Integer")
        self.assertFalse(got["note"]["required"])

    def test_information_schema(self):
        rows = [("id", "bigint", "NO"), ("memo", "text", "YES")]
        got = ss.parse_information_schema(rows)
        self.assertTrue(got["id"]["required"])
        self.assertFalse(got["memo"]["required"])
        self.assertEqual(got["memo"]["type"], "text")

    def test_response_keys_first_level_only(self):
        got = ss.parse_response_keys([{"id": 1, "meta": {"a": 1}}])
        self.assertEqual(sorted(got), ["id", "meta"])  # 嵌套对象不展开
        with self.assertRaises(ValueError):
            ss.parse_response_keys("not json")


REG = {
    "client": "client_a",
    "table": "devices",
    "key_columns": ["equip_no"],
    "renames": {},
    "columns": [{"name": "equip_no"}, {"name": "prod_line"}, {"name": "cam_model"}],
}


class TestDiff(unittest.TestCase):
    def test_unchanged(self):
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equip_no", "prod_line", "cam_model"]))
        d = ss.diff(REG, obs)
        self.assertTrue(d["clean"])
        self.assertEqual(d["removed"], [])
        self.assertEqual(ss.breaking(d, REG), [])

    def test_added_column_is_red_not_breaking(self):
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equip_no", "prod_line", "cam_model", "torque"]))
        d = ss.diff(REG, obs)
        self.assertEqual(d["added"], ["torque"])
        self.assertFalse(d["clean"])
        self.assertEqual(ss.breaking(d, REG), [])

    def test_removed_non_key_is_red_only(self):
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equip_no", "prod_line"]))
        d = ss.diff(REG, obs)
        self.assertEqual(d["removed"], ["cam_model"])
        self.assertEqual(ss.breaking(d, REG), [])

    def test_removed_key_breaks(self):
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["prod_line", "cam_model"]))
        d = ss.diff(REG, obs)
        reasons = ss.breaking(d, REG)
        self.assertEqual(len(reasons), 1)
        self.assertIn("equip_no", reasons[0])

    def test_short_column_form_is_supported(self):
        """登记允许简写 `"col"`（见 `_norm_col`）。简写喂进来不许抛 TypeError。

        2026-12-01：`diff()` 原来写 `c["name"] if isinstance(c, str) else c["name"]`，
        两个分支一模一样——简写一进来就是 `"equip_no"["name"]`，当场 TypeError。
        类型普查显示这 40 次调用全走 else 分支，简写从没被喂过，所以一直没红。
        """
        reg = dict(REG, columns=["equip_no", "prod_line", "cam_model"])
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equip_no", "prod_line", "cam_model"]))
        d = ss.diff(reg, obs)
        self.assertTrue(d["clean"])
        self.assertEqual(d["removed"], [])
        self.assertEqual(ss.breaking(d, REG), [])

    def test_type_and_required_change(self):
        reg = dict(REG, columns=[{"name": "equip_no", "type": "bigint", "required": False},
                                 {"name": "prod_line", "type": "text"}])
        obs = {"equip_no": {"name": "equip_no", "type": "text", "required": True},
               "prod_line": {"name": "prod_line", "type": "text"}}
        d = ss.diff(reg, obs)
        self.assertEqual(d["type_changed"][0]["column"], "equip_no")
        self.assertEqual(d["required_changed"][0]["column"], "equip_no")
        self.assertFalse(d["clean"])

    def test_csv_has_no_types_so_that_dimension_is_unchecked(self):
        reg = dict(REG, columns=[{"name": "equip_no", "type": "bigint"},
                                 {"name": "prod_line", "type": "text"},
                                 {"name": "cam_model", "type": "text"}])
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equip_no", "prod_line", "cam_model"]))
        d = ss.diff(reg, obs)
        self.assertEqual(sorted(d["type_unchecked"]), ["cam_model", "equip_no", "prod_line"])
        self.assertEqual(d["type_changed"], [])

    def test_undeclared_rename_is_suspect_not_silent(self):
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equipment_no", "prod_line", "cam_model"]))
        d = ss.diff(REG, obs)
        self.assertEqual(d["added"], ["equipment_no"])
        self.assertEqual(d["removed"], ["equip_no"])
        self.assertIsNotNone(d["rename_suspect"])
        self.assertTrue(ss.breaking(d, REG))  # 改的正是主键列

    def test_declared_rename_is_resolved(self):
        reg = dict(REG, renames={"equipment_no": "equip_no"})
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equipment_no", "prod_line", "cam_model"]))
        d = ss.diff(reg, obs)
        self.assertTrue(d["clean"])
        self.assertEqual(d["renamed"], [{"from": "equip_no", "to": "equipment_no"}])
        self.assertEqual(ss.breaking(d, REG), [])


class TestRegistryAndConsumption(unittest.TestCase):
    def test_missing_registry_raises(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ss.SourceSchemaNotRegistered) as ctx:
                ss.load("client_a", "no_such_table", root=Path(d))
        self.assertIn("没有源端登记", str(ctx.exception))

    def test_real_registry_matches_real_csv(self):
        """真登记 vs 真文件：这两份登记必须对得上仓库里的客户端样本，否则登记就是假的。"""
        for client, table, src in (
            ("client_a", "devices", "data/sandbox/from_client/equipment.csv"),
            ("client_a", "defect_logs", "data/sandbox/from_client/defect_records.csv"),
        ):
            reg = ss.load(client, table)
            obs = ss.observe_csv_header(ss.ROOT / reg["source_path"])
            d = ss.diff(reg, obs)
            self.assertTrue(d["clean"], f"{table} 登记与现实不符：{d}")
            self.assertEqual(reg["source_path"], src)

    def test_unconsumed_lists_leftover_columns(self):
        obs = ss.observe_csv_header(_write_csv(tempfile.mkdtemp(), ["equip_no", "prod_line", "lamp_type"]))
        self.assertEqual(ss.unconsumed(obs, ["equip_no"]), ["lamp_type", "prod_line"])
        self.assertEqual(ss.unconsumed(obs, ["equip_no", "prod_line", "lamp_type"]), [])


class TestMissingEncoding(unittest.TestCase):
    """`missing_encoding`：把「缺失」与「不可算」的字节形态写进登记。

    为什么单开这一层
    ----------------
    ISO/IEC 25012 的 15 项特性、Deequ 的 Completeness/Consistency/Statistics
    三维、Great Expectations 的三百多个 expectation，粒度全部停在**列**上：
    最细是 `isInRange` / `isContainedIn` 这一级，没有一家把「这个值本身能不能
    参与运算」单列一维。NaN 在 PG 里是一个**合法的 float 值**，不是 NULL，
    所以 `x is None` 判不到它；而 `nan < lo` 与 `nan > hi` 同时为 False，
    越界检查会静默通过（把「判不了」塞进「没问题」那一桶）。

    这件事只能落在登记里，指望不上分类表。四家都没有现成字段，所以键名是本
    项目自定的，测试的作用是让「登记」不至于变成一段没人核对的死文本。
    """

    # PG 里能承载 NaN/Infinity 的类型（numeric 全程支持 NaN，14 起支持 Infinity；
    # float4/float8 是 IEEE 754，一直支持）
    _NONFINITE_CAPABLE = {"numeric", "decimal", "double precision", "real",
                          "float", "float4", "float8"}
    # 反过来：整数类型用全部位表示有效值，没有留出 NaN 的编码
    _INTEGRAL = {"smallint", "integer", "bigint", "int2", "int4", "int8", "serial"}

    def _regs(self):
        return [json.loads(p.read_text(encoding="utf-8"))
                for p in sorted(ss.REGISTRY_DIR.glob("*.json"))]

    def test_every_registry_declares_it(self):
        """新增登记却忘了声明这一项时，这里必须红——否则字段只在新表上缺失。

        `uncomputable_tokens` 与 `uncomputable_types` 是**正交**的两件事，别合并看：
          - tokens 在**输入侧**：`float("NaN")` 不管这一列是 text 还是 numeric 都会
            得到非有限数，取值口一视同仁。所以它恒非空，与列类型无关。
          - types 在**存储侧**：PG 只有 numeric/float 能存住 NaN，整数类型存不了。
        一度把两者当成一件事，写了「types 为空则 tokens 必须为空」，结果
        biz_work_order / md_device 这两份（types=[]、tokens 三个）被判红——
        它们本来就是对的，错的是断言。
        """
        regs = self._regs()
        self.assertGreaterEqual(len(regs), 5)
        for reg in regs:
            with self.subTest(f"{reg['client']}/{reg['table']}"):
                me = reg.get("missing_encoding")
                self.assertIsInstance(me, dict, "缺 missing_encoding")
                for key in ("absent_token", "uncomputable_tokens",
                            "uncomputable_types", "note"):
                    self.assertIn(key, me)
                self.assertTrue(me["uncomputable_tokens"],
                                "输入侧的不可运算记号是取值口的事，与列类型无关")

    def test_declared_types_match_real_columns(self):
        """声明的能力必须与真实列类型一致，双向都管。

        只单向会漏掉最该抓的那种：表里新加了 numeric 列，登记没跟上，于是
        新列的非有限数无人接手——那一列看起来"登记过"（在 columns 里），
        实际上没有任何一层认领它的 NaN。
        """
        for reg in self._regs():
            me = reg["missing_encoding"]
            types = {str(c.get("type")).lower() for c in reg["columns"] if c.get("type")}
            declared = me["uncomputable_types"]
            with self.subTest(f"{reg['client']}/{reg['table']}"):
                if declared is None:
                    self.assertEqual(types, set(),
                                     "列类型已知，却把 uncomputable_types 写成 null")
                    continue
                self.assertEqual(set(declared), types & self._NONFINITE_CAPABLE)

    def test_integral_columns_never_declared_capable(self):
        """整数列声明成"能载非有限数"是硬错，不是保守与否的问题。"""
        for reg in self._regs():
            declared = set(reg["missing_encoding"]["uncomputable_types"] or [])
            types = {str(c.get("type")).lower() for c in reg["columns"] if c.get("type")}
            with self.subTest(f"{reg['client']}/{reg['table']}"):
                self.assertEqual(declared & self._INTEGRAL, set(),
                                 "PG 整数类型没有 NaN 编码，不能这么声明")
                self.assertEqual(declared & (types & self._INTEGRAL), set())

    def test_unknown_types_are_null_not_empty(self):
        """null 与 [] 是两个意思：前者「没观测到」，后者「观测到了，确实没有」。

        合并成一个值，就会把「CSV 表头给不出类型」读成「这表很安全」——
        而 CSV 恰恰是最危险的一路：字面 `nan` 是合法输入，`float()` 不抛。
        """
        for reg in self._regs():
            me = reg["missing_encoding"]
            with self.subTest(f"{reg['client']}/{reg['table']}"):
                if reg.get("observed_via") == "csv_header":
                    self.assertIsNone(me["uncomputable_types"],
                                      "表头给不出类型，只能是 null（未知）")
                else:
                    self.assertIsNotNone(me["uncomputable_types"],
                                         "类型已知时不许写 null")


if __name__ == "__main__":
    unittest.main()