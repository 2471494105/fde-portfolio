# -*- coding: utf-8 -*-
"""判据里的字面量必须有看守：绑在哪、什么时候失效、失效时谁会红。

2026-12-01 的教训：M1 的 `final_required` 绑了种子里的 0.42，而那个数当时写在
`seed_generate.py` 的函数体内，测试 import 不到。于是改一行种子、或换一个 seed，
这个硬闸就永远满足不了——**而当时 761 条测试照样全绿**。注释里写着"失效条件"
不算看守，注释不会红。

这里钉四件事：

1. 判据里每个"含数字的硬性词"都必须在 `CRITERION_LITERALS` 里登记来源；
2. 登记的值在来源里真的存在（时点表还要对得上时点）；
3. 登记项必须真的被某条判据用着——**没人用就是过期登记**，断言失效不该靠人记得删；
4. 检查函数本身能抓到假的（否则又是一层自证）。
"""

import importlib.util
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data.seed_generate import (  # noqa: E402
    BAD_BATCH, CX104_CALIBRATIONS, STATIONS,
)
from eval.trajectories import CRITERION_LITERALS, TRAJECTORIES  # noqa: E402

# 库对账脚本的比较逻辑也拿进来测：只会说"全部一致"的对账等于没有。
_spec = importlib.util.spec_from_file_location(
    "check_criterion_bindings", ROOT / "scripts" / "check_criterion_bindings.py")
ccb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ccb)

# 能做来源的对象：标量、集合、时点表（{时间: 值}）
SEED_SOURCES = {
    "data.seed_generate:CX104_CALIBRATIONS": {
        ts.strftime("%Y-%m-%d %H:%M"): drift for ts, drift in CX104_CALIBRATIONS
    },
    "data.seed_generate:BAD_BATCH": BAD_BATCH,
    "data.seed_generate:STATIONS": {s for stations in STATIONS.values() for s in stations},
}

# 判据里"带数字的词"就算绑到数据的字面量：设备号、批次、漂移量同一类，
# 换个种子/换台设备就没了。
_NUMERIC = re.compile(r"\d")


def _fmt(v):
    """0.42 -> '0.42'，0.5 -> '0.5'：和判据里写的样子对齐。"""
    return ("%g" % float(v)) if isinstance(v, float) else str(v)


def _words(field):
    out = []
    for k in field or []:
        if isinstance(k, (list, tuple)):
            out.extend(str(x).strip() for x in k)
        else:
            out.append(str(k).strip())
    return out


def _resolve(where, at, sources):
    """返回 (可选值集合, 问题说明)。问题说明非空表示来源没法回答。"""
    if where == "shape":
        # 格式锚（`re:` 开头）不绑值：没有"来源里有没有这个值"这回事。
        # 它的看守换成 _bare_numbers——正则里夹带具体数字就退回绑值。
        # 返回空集的另一个效果：调用方必须走 shape 分支跳过值对账，
        # 否则会报"来源里现在是 []"，把正确的登记判成错的。
        return set(), ""
    src = sources.get(where or "")
    if src is None:
        return set(), f"来源 {where!r} 不认识"
    if isinstance(src, dict):
        if not at:
            return {_fmt(v) for v in src.values()}, ""
        if at not in src:
            return set(), f"声明的时点 {at} 在 {where} 里不存在"
        return {_fmt(src[at])}, ""
    if isinstance(src, (set, frozenset, list, tuple)):
        return {_fmt(x) for x in src}, ""
    return {_fmt(src)}, ""


# 格式锚里"裸的十进制常数"。去掉 `\d` / `\d{2}` / `\w` 这类转义序列与量词之后，
# 还剩 ≥2 位数字，就说明这个正则夹带了具体值——那已经不是形状锚了。
#
# 为什么阈值是"≥2 位"：单数字（如 `\d` 外的 `0`）经常出现在计数类断言里，
# 而本项目关心的绑值（批号、漂移量、设备号）都是多位数。
# 失效条件：有人用 `7` 这种单数字绑一个业务常量（比如"7 天一档"），闸看不见，
# 那时应该把它写进 CRITERION_LITERALS，而不是放进正则。
def _bare_numbers(rx):
    s = re.sub(r"\\[dDwWsSbB](\{[^}]*\})?", "", rx)   # \d \d{2} \w 等
    s = re.sub(r"\\x[0-9a-fA-F]{2}", "", s)           # \x41
    s = re.sub(r"\{[^}]*\}", "", s)                    # 裸量词 {2,5}
    return re.findall(r"\d{2,}", s)


def check_bindings(trajs, literals=None, sources=None):
    """返回问题清单；空列表 = 所有字面量都有看守。纯函数，不碰库。"""
    reg = CRITERION_LITERALS if literals is None else literals
    srcs = SEED_SOURCES if sources is None else sources
    problems = []
    used = set()

    for t in trajs:
        cid = t.get("id")
        for w in _words(t.get("final_required")):
            if not _NUMERIC.search(w):
                continue
            if w not in reg:
                problems.append(
                    f"{cid}: 硬闸 {w!r} 含数字却没在 CRITERION_LITERALS 里登记来源——"
                    f"它绑的是哪个数据？换个种子它还成不成立？")
            else:
                used.add(w)

        for w in _words(t.get("final_keywords")):
            if w in reg:
                used.add(w)

    for value, spec in reg.items():
        where = spec.get("where")
        # 两个方向都要拦，否则"格式锚"会变成一条绕过值对账的后门：
        #   re: 前缀必须配 where="shape"（不许拿它去冒充有来源的字面量）
        #   where="shape" 必须带 re: 前缀（不许拿 shape 藏一个具体值）
        if value.startswith("re:") != (where == "shape"):
            problems.append(
                f"登记 {value!r}: re: 前缀与 where='shape' 必须同时出现——"
                f"缺一个就是在用另一种形状绕开值对账")
        if where == "shape":
            bare = _bare_numbers(value[len("re:"):] if value.startswith("re:") else value)
            if bare:
                problems.append(
                    f"登记 {value!r}: 格式锚里夹了具体数字 {bare}——"
                    f"那不是形状，是绑值；改成 \\d 或把值单独登记来源")
        else:
            vals, why = _resolve(where, spec.get("at"), srcs)
            if why:
                problems.append(f"登记 {value!r}: {why}")
            elif value not in vals:
                problems.append(
                    f"登记 {value!r}: 来源里现在是 {sorted(vals)[:4]}——"
                    f"改判据或改种子，二者必居其一")
        if value not in used:
            problems.append(
                f"登记 {value!r}: 没有任何判据再用它——过期登记，删掉它，"
                f"或者它就是那个「改了题却没人记得清」的断言")
    return problems


class BindingCheckTest(unittest.TestCase):
    GATE = "对账函数本身要能报错：否则看守层又变成一层自证"
    """先钉检查函数本身：它得能抓到错的东西，否则又是一层自证。"""

    def _reg(self, value, where="data.seed_generate:CX104_CALIBRATIONS",
             at=None):
        # at 默认跟随登记册上的真实时点：种子时间轴随运行日平移，写死 11-07 08:30
        # 会让这条测试自己比种子先过期（报"时点不存在"而不是它想验的"值不对"）。
        return {value: {"where": where,
                        "at": at or CRITERION_LITERALS["0.42"]["at"]}}

    def test_value_mismatch_is_caught(self):
        p = check_bindings([{"id": "X", "final_required": ["0.99"]}],
                           literals=self._reg("0.99"))
        self.assertTrue(any("二者必居其一" in x for x in p), p)

    def test_missing_time_is_caught(self):
        p = check_bindings([{"id": "X", "final_required": ["0.42"]}],
                           literals=self._reg("0.42", at="2099-01-01 00:00"))
        self.assertTrue(any("不存在" in x for x in p), p)

    def test_unknown_source_is_caught(self):
        p = check_bindings([{"id": "X", "final_required": ["0.42"]}],
                           literals=self._reg("0.42", where="data.seed:不存在"))
        self.assertTrue(any("不认识" in x for x in p), p)

    def test_undeclared_numeric_hard_word_is_caught(self):
        """核心那条：新写一个硬编码数字、不登记，必须红。"""
        p = check_bindings([{"id": "X", "final_required": ["3.8"]}], literals={})
        self.assertTrue(any("没在 CRITERION_LITERALS 里登记" in x for x in p), p)

    def test_stale_registration_is_caught(self):
        """没人用了的登记项也要报——这就是"失效断言没人删"。"""
        p = check_bindings([{"id": "X", "final_required": ["光源"]}],
                           literals=self._reg("0.42"))
        self.assertTrue(any("过期登记" in x for x in p), p)

    def test_clean_registration_passes(self):
        p = check_bindings([{"id": "X", "final_required": ["0.42"]}],
                           literals=self._reg("0.42"))
        self.assertEqual(p, [])

    def test_scalar_and_set_sources_work(self):
        p = check_bindings([{"id": "X", "final_required": ["B20261105"]}],
                           literals={"B20261105": {"where": "data.seed_generate:BAD_BATCH"}})
        self.assertEqual(p, [])


class ShapeAnchorTest(unittest.TestCase):
    GATE = "格式锚不许夹带具体数字：否则它就成了绕过值对账的后门"

    RAW = r"re:\d+\.\d{2}(mm|毫米)"

    def test_shape_anchor_passes(self):
        p = check_bindings([{"id": "X", "final_required": [self.RAW]}],
                           literals={self.RAW: {"where": "shape"}})
        self.assertEqual(p, [])

    def test_shape_anchor_with_concrete_number_is_caught(self):
        bad = r"re:0\.42|0\.38"
        p = check_bindings([{"id": "X", "final_required": [bad]}],
                           literals={bad: {"where": "shape"}})
        self.assertTrue(any("夹了具体数字" in x for x in p), p)

    def test_re_prefix_requires_shape_where(self):
        p = check_bindings([{"id": "X", "final_required": [self.RAW]}],
                           literals={self.RAW: {"where": "data.seed_generate:BAD_BATCH"}})
        self.assertTrue(any("必须同时出现" in x for x in p), p)

    def test_shape_where_requires_re_prefix(self):
        p = check_bindings([{"id": "X", "final_required": ["0.42"]}],
                           literals={"0.42": {"where": "shape"}})
        self.assertTrue(any("必须同时出现" in x for x in p), p)

    def test_bare_number_ignores_escapes_and_quantifiers(self):
        self.assertEqual(_bare_numbers(r"\d+\.\d{2}(mm|毫米)"), [])
        self.assertEqual(_bare_numbers(r"\d{3,5}"), [])
        self.assertEqual(_bare_numbers(r"80|65"), ["80", "65"])


class LiveCompareTest(unittest.TestCase):
    GATE = "库对账的每条失败路径都要能报：只会说全部一致的脚本等于没有"
    """库对账的比较逻辑：四条路径都得能报错。"""

    SEED = {"2026-11-07 08:30": 0.42}
    REG = {"0.42": {"where": "x:CX104_CALIBRATIONS"}}

    def test_drift_mismatch_is_caught(self):
        p = ccb.compare(self.SEED, {"2026-11-07 08:30": 0.43}, True, {"1号工位"}, self.REG)
        self.assertTrue(any("漂移量" in x for x in p), p)

    def test_missing_calibration_row_is_caught(self):
        p = ccb.compare(self.SEED, {}, True, {"1号工位"}, self.REG)
        self.assertTrue(any("时点不一致" in x for x in p), p)

    def test_registry_value_absent_from_db_is_caught(self):
        p = ccb.compare(self.SEED, {"2026-11-07 08:30": 0.42}, True, {"1号工位"},
                        {"9.99": {"where": "x:CX104_CALIBRATIONS"}})
        self.assertTrue(any("在库里不存在" in x for x in p), p)

    def test_missing_batch_or_station_is_caught(self):
        reg = {"B20261105": {"where": "x:BAD_BATCH"},
               "1号工位": {"where": "x:STATIONS"}}
        p = ccb.compare(self.SEED, {"2026-11-07 08:30": 0.42}, False, set(), reg)
        self.assertEqual(len(p), 2, p)
        self.assertTrue(all("在库里不存在" in x for x in p), p)

    def test_clean_compare_reports_nothing(self):
        p = ccb.compare(self.SEED, {"2026-11-07 08:30": 0.42}, True, {"1号工位"}, self.REG)
        self.assertEqual(p, [])


class RealBankBindingTest(unittest.TestCase):
    GATE = "当前题库每个数字硬闸都有来源登记，且登记项没过期"
    """当前题库：0.42 / 1号工位 / B20261105 都必须与种子对得上。"""

    def test_all_literals_are_guarded(self):
        self.assertEqual(check_bindings(TRAJECTORIES), [])

    def test_registry_is_not_empty(self):
        """登记册清空会让上面那条永远绿——条数本身也要守。"""
        self.assertGreaterEqual(len(CRITERION_LITERALS), 3)

    def test_seed_really_has_the_value(self):
        """不靠登记册自证：按登记册声明的时点回到种子，取到的必须真是 0.42。

        时点不再写死（种子时间轴随运行日平移），但这条测试的用意不变——
        它验的是"登记册说那个时点有这个值"和"种子里那个时点真有这个值"一致。
        """
        got = {ts.strftime("%Y-%m-%d %H:%M"): d for ts, d in CX104_CALIBRATIONS}
        at = CRITERION_LITERALS["0.42"]["at"]
        self.assertIn(at, got, f"登记册的时点 {at} 在种子里不存在")
        self.assertAlmostEqual(got[at], 0.42)



class StaticBaselineTest(unittest.TestCase):
    """2026-12-03：基线从"种子源"换成"仓里那份静态 SQL"。

    换的理由要能被测住，否则下一个人只看到一行 `sql_calibrations()`，不知道
    原来那个写法每天都会红。
    """

    def test_baseline_comes_from_committed_sql(self):
        got, why = ccb.sql_calibrations()
        self.assertEqual(why, "")
        self.assertEqual(len(got), 4, got)
        self.assertEqual(sorted(got)[0], "2026-08-29 10:00")
        self.assertAlmostEqual(got["2026-11-24 08:30"], 0.42)

    def test_source_and_baseline_agree_today(self):
        """今天它们必须同代——但**只比编排**，不比绝对日期。"""
        sql_map, _ = ccb.sql_calibrations()
        src_map = {ts.strftime("%Y-%m-%d %H:%M"): d for ts, d in CX104_CALIBRATIONS}
        self.assertEqual(ccb.shape_problems(src_map, sql_map), [])

    def test_shape_is_shift_invariant(self):
        """整天平移不算差异：`T()` 每天前移，红不该跟着日历走。"""
        base = {"2026-08-29 10:00": 0.05, "2026-10-07 14:00": 0.08,
                "2026-11-12 09:30": 0.11, "2026-11-24 08:30": 0.42}
        moved = {"2026-12-30 10:00": 0.05, "2027-02-07 14:00": 0.08,
                 "2027-03-15 09:30": 0.11, "2027-03-27 08:30": 0.42}
        self.assertEqual(ccb.shape_problems(moved, base), [])

    def test_shape_catches_drift_edit(self):
        base = {"2026-08-29 10:00": 0.05, "2026-10-07 14:00": 0.08,
                "2026-11-12 09:30": 0.11, "2026-11-24 08:30": 0.42}
        src = dict(base)
        src["2026-11-24 08:30"] = 0.43
        p = ccb.shape_problems(src, base)
        self.assertTrue(any("漂移量" in x for x in p), p)

    def test_shape_catches_spacing_edit(self):
        base = {"2026-08-29 10:00": 0.05, "2026-10-07 14:00": 0.08,
                "2026-11-12 09:30": 0.11, "2026-11-24 08:30": 0.42}
        src = {"2026-08-29 10:00": 0.05, "2026-10-07 15:00": 0.08,
               "2026-11-12 09:30": 0.11, "2026-11-24 08:30": 0.42}
        p = ccb.shape_problems(src, base)
        self.assertTrue(any("间隔序列" in x for x in p), p)

    def test_shape_catches_missing_point(self):
        base = {"2026-08-29 10:00": 0.05, "2026-10-07 14:00": 0.08,
                "2026-11-12 09:30": 0.11, "2026-11-24 08:30": 0.42}
        src = {"2026-08-29 10:00": 0.05, "2026-10-07 14:00": 0.08,
               "2026-11-24 08:30": 0.42}
        p = ccb.shape_problems(src, base)
        self.assertTrue(any("没重生成" in x for x in p), p)


if __name__ == "__main__":
    unittest.main()
