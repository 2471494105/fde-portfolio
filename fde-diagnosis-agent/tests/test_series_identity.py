"""台账身份：`SeriesKey(check_id, dataset)` 与「身份只许一处推导」那道闸的证。

这一层的价值全在「两处写法都必须真的红」上，所以每条断言都成对：坏的写法被抓，
好的写法不被误伤。2026-12-13 的事故形状就是「中控台改了、告警侧没改」——
本文件的 `test_repo_is_clean` 是那道静态闸在真仓库上的落地检查。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.ds import series  # noqa: E402
import check_series_identity as gate  # noqa: E402


def row(cid, ds, run_id=1):
    return {"check_id": cid, "dataset": ds, "run_id": run_id}


class SeriesKeyTest(unittest.TestCase):
    def test_blank_dataset_is_unknown_not_empty(self):
        """空串不是一个语料名。依据 OTel：未设值要 fallback 到显式的 `unknown_*`。"""
        for ds in (None, "", "   "):
            self.assertEqual(series.key_of(row("a", ds)).dataset,
                             series.UNKNOWN_DATASET)

    def test_named_dataset_is_kept_verbatim(self):
        self.assertEqual(series.key_of(row("a", "客户A ")).dataset, "客户A")

    def test_unknown_label_keeps_legacy_key(self):
        """未知语料保持旧写法 `check_id`：否则这次改造会制造一批假关闭。"""
        self.assertEqual(series.key_label(series.SeriesKey("a", series.UNKNOWN_DATASET)), "a")

    def test_named_label_carries_dataset(self):
        self.assertEqual(series.key_label(series.SeriesKey("a", "客户A")), "a@客户A")

    def test_group_rows_separates_datasets(self):
        groups = series.group_rows([row("a", "客户A", 1), row("a", "客户B", 2)])
        self.assertEqual(len(groups), 2)
        self.assertEqual({k.dataset for k in groups}, {"客户A", "客户B"})

    def test_group_rows_drops_blank_check_id(self):
        """空 check_id 与「没跑过」分不开，宁可丢掉也不许归进某条序列。"""
        self.assertEqual(series.group_rows([row("", "客户A")]), {})

    def test_group_rows_merges_same_series(self):
        groups = series.group_rows([row("a", "客户A", 1), row("a", "客户A", 2)])
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(next(iter(groups.values()))), 2)


class IdentityScanTest(unittest.TestCase):
    """`scripts/check_series_identity.py` 自己：两种坏写法各红一条，好写法不许误伤。"""

    def test_single_column_partition_is_red(self):
        hits = gate.scan_text('"  SELECT *, row_number() OVER (PARTITION BY check_id"\n')
        self.assertEqual(len(hits), 1, hits)

    def test_two_column_partition_is_green(self):
        text = ('"  SELECT *, row_number() OVER (PARTITION BY check_id, coalesce(dataset, \'\')"\n')
        self.assertEqual(gate.scan_text(text), [])

    def test_raw_setdefault_is_red(self):
        hits = gate.scan_text('by_check.setdefault(r["check_id"], []).append(r)\n')
        self.assertEqual(len(hits), 1, hits)

    def test_series_ok_comment_whitelists(self):
        text = 'by_check.setdefault(r["check_id"], [])  # series-ok 单测夹具\n'
        self.assertEqual(gate.scan_text(text), [])

    def test_repo_is_clean(self):
        """真仓库上零命中——这条就是「改一处漏一处」的防线，红了说明又有人自己拼身份。"""
        self.assertEqual(gate.scan_paths(gate.repo_files()), [])

    def test_main_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.py"
            bad.write_text('x.setdefault(r["check_id"], [])\n', encoding="utf-8")
            self.assertEqual(gate.main([str(bad)]), 1)
            good = Path(td) / "good.py"
            good.write_text("groups = series.group_rows(rows)\n", encoding="utf-8")
            self.assertEqual(gate.main([str(good)]), 0)


if __name__ == "__main__":
    unittest.main()
