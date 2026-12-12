"""未来兼容提醒闸的自检：四条假设成立时不说话，不成立时说话。

守的东西不多，但每条都是「反着来说」容易写错的地方：
- F1 只认真库观测到的客户，CSV 夹具不算第二个客户（否则今天就会误红）；
- F2 过期是黄不是红（`DOC-184`：到期日证明时间过去了，不证明事实变坏）；
- F3 的「登记」也只数真客户，CSV 夹具混进来会把 11 说成 13；
- F4 的 domains 留空是黄，不是「已覆盖」。
"""

from __future__ import annotations

import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.check_future_breaks as fb  # noqa: E402

TODAY = dt.date(2026, 12, 13)


def _reg(tmp: Path, name: str, *, client: str, table: str, via: str = "db_metadata", domains: dict | None = None) -> None:
    doc = {
        "client": client,
        "table": table,
        "observed_via": via,
        "columns": [{"name": "id", "type": "text", "required": True}],
        "domains": domains if domains is not None else {},
    }
    (tmp / f"{client}_{name}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


class ClientsTest(unittest.TestCase):
    def test_one_client_is_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1")
            self.assertEqual(fb.check_clients(tmp), [])

    def test_second_db_client_is_red(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1")
            _reg(tmp, "b", client="client_b", table="t2")
            out = fb.check_clients(tmp)
            self.assertEqual(len(out), 1)
            level, code, msg = out[0]
            self.assertEqual((level, code), ("红", "F1"))
            self.assertIn("client_b(1 张)", msg)

    def test_csv_fixture_is_not_a_client(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1")
            _reg(tmp, "devices", client="client_a", table="devices", via="csv_header")
            self.assertEqual(fb.check_clients(tmp), [])

    def test_real_registry_is_still_single_client(self):
        self.assertEqual(fb.check_clients(fb.REGISTRY_DIR), [])  # 真文件守一条：今天只有一个真客户


class ReviewsTest(unittest.TestCase):
    def _files(self, tmp: Path, states: dict, entries: dict) -> tuple[Path, Path]:
        gs = tmp / "gate_states.json"
        gs.write_text(json.dumps({"states": states}, ensure_ascii=False), encoding="utf-8")
        ex = tmp / "unregistered_tables.json"
        ex.write_text(json.dumps({"owner": "o", "review_by": "2027-03-31", "entries": entries}, ensure_ascii=False), encoding="utf-8")
        return gs, ex

    def test_expired_is_yellow_not_red(self):
        with tempfile.TemporaryDirectory() as d:
            gs, ex = self._files(Path(d), {"s": {"state": "external", "owner": "产线", "review_by": "2026-12-12"}}, {})
            out = fb.check_reviews(gs, ex, TODAY)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0][:2], ("黄", "F2"))
            self.assertIn("已过期 1 天", out[0][2])
            self.assertIn("产线", out[0][2])

    def test_soon_is_yellow(self):
        with tempfile.TemporaryDirectory() as d:
            gs, ex = self._files(Path(d), {"s": {"state": "external", "review_by": "2027-01-12"}}, {})
            self.assertIn("还有 30 天到期", fb.check_reviews(gs, ex, TODAY)[0][2])

    def test_far_away_is_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            gs, ex = self._files(Path(d), {"s": {"state": "external", "review_by": "2027-01-13"}}, {})
            self.assertEqual(fb.check_reviews(gs, ex, TODAY), [])

    def test_permanent_does_not_participate(self):
        with tempfile.TemporaryDirectory() as d:
            gs, ex = self._files(Path(d), {"s": {"state": "permanent", "since": "2026-12-04"}}, {})
            self.assertEqual(fb.check_reviews(gs, ex, TODAY), [])

    def test_missing_review_by_is_yellow(self):
        with tempfile.TemporaryDirectory() as d:
            gs, ex = self._files(Path(d), {"s": {"state": "external"}}, {"gov_x": {"why": "w"}})
            out = fb.check_reviews(gs, ex, TODAY)
            self.assertEqual(len(out), 2)
            self.assertTrue(all(o[0] == "黄" and "缺失" in o[2] for o in out))


class CoverageTest(unittest.TestCase):
    def test_gap_is_reported_with_three_numbers(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            reg, ci = tmp / "reg", tmp / "ci"
            reg.mkdir(); ci.mkdir()
            for t in ("t1", "t2", "t3"):
                _reg(reg, t, client="client_mes", table=t)
            (ci / "a.sql").write_text("create table if not exists t1 (id text);", encoding="utf-8")
            out = fb.check_ci_coverage(ci, reg)
            self.assertEqual(len(out), 1)
            self.assertIn("观测 1 张、登记 3 张、未观测 2 张", out[0][2])
            self.assertIn("t2", out[0][2])

    def test_full_coverage_is_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            reg, ci = tmp / "reg", tmp / "ci"
            reg.mkdir(); ci.mkdir()
            _reg(reg, "t1", client="client_mes", table="t1")
            (ci / "a.sql").write_text("CREATE TABLE IF NOT EXISTS public.t1 (id text);", encoding="utf-8")
            self.assertEqual(fb.check_ci_coverage(ci, reg), [])

    def test_csv_fixture_not_counted_as_registered(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            reg, ci = tmp / "reg", tmp / "ci"
            reg.mkdir(); ci.mkdir()
            _reg(reg, "t1", client="client_mes", table="t1")
            _reg(reg, "devices", client="client_a", table="devices", via="csv_header")
            (ci / "a.sql").write_text("create table if not exists t1 (id text);", encoding="utf-8")
            self.assertEqual(fb.check_ci_coverage(ci, reg), [])  # 只数真客户：1 张登记 1 张建表 = 齐


class DomainsTest(unittest.TestCase):
    def test_empty_domains_are_counted(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1", domains={})
            out = fb.check_domains(tmp)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0][:2], ("黄", "F4"))
            self.assertIn("1/1 列没有声明值域", out[0][2])

    def test_declared_domains_are_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1", domains={"id": {"enum": ["A"]}})
            self.assertEqual(fb.check_domains(tmp), [])


class MainTest(unittest.TestCase):
    def test_red_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1")
            _reg(tmp, "b", client="client_b", table="t2")
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = fb.main(["--today", "2026-12-13", "--registry-dir", str(tmp)])
            self.assertEqual(code, fb.EXIT_RED)
            self.assertIn("[红] F1", buf.getvalue())

    def test_yellow_only_exits_0(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _reg(tmp, "a", client="client_mes", table="t1", domains={})
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = fb.main(["--today", "2026-12-13", "--registry-dir", str(tmp)])
            self.assertEqual(code, fb.EXIT_OK)
            self.assertIn("[黄] F4", buf.getvalue())
            self.assertIn("红 0 条", buf.getvalue())

    def test_clean_says_ok(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            ci = tmp / "ci"
            ci.mkdir()
            _reg(tmp, "a", client="client_mes", table="t1", domains={"id": {"enum": ["A"]}})
            (ci / "a.sql").write_text("create table if not exists t1 (id text);", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = fb.main(["--today", "2026-12-13", "--registry-dir", str(tmp), "--ci-dir", str(ci)])
            self.assertEqual(code, fb.EXIT_OK)
            self.assertIn("四条假设都还成立", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
