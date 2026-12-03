"""CSV 形态不该在仓库里留痕：`load_csv` 的工作目录必须是临时的。

为什么单写这一份（2026-12-03，D-56）：
`data/sandbox/from_csv/` 被五份文档写成「源端导出的基线」，但全仓没有任何读点
（`git grep from_csv` 只命中 `check_sync.py` 的写入路径与几行注释）。它唯一的生产者
就是四形态矩阵的 `load_csv`，而它直接写进仓库目录。后果：每跑一次矩阵就在工作区
留下 1000 行 diff（库里的种子按 `today-1` 每天平移，导出物天天写回，两边必然对不上），
人只能靠"记得 `git checkout --` 还原"——拿纪律补工程。

这里钉三件，缺一件都不算修好：
1) 跑一次 `load_csv`，仓库里那两份 CSV 的字节与 mtime 都不许变；
2) "写 → 读回 → 装载"这条真实链路还在（每张表都读回来交给装载器），
   否则修法是"把落盘删掉"，那是把被测路径一起删了；
3) 反证：把工作目录换成一份假的仓库布局，第 1 条的同一套断言必须判红。
   没有第 3 条，第 1 条可能只是一次空跑。
"""

import hashlib
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
import check_sync  # noqa: E402

REPO_CSV_DIR = _ROOT / "data" / "sandbox" / "from_csv"


def _digest(path: Path):
    return (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())


def _digests(root: Path):
    return {p.name: _digest(p) for p in sorted(root.glob("*.csv"))}


class _FixedDir:
    """替身：不管调用方要什么前缀，都用同一个目录，方便反证时把"临时"换成"仓库"。"""

    def __init__(self, path: Path):
        self._path = Path(path)

    def __enter__(self):
        self._path.mkdir(parents=True, exist_ok=True)
        return str(self._path)

    def __exit__(self, *exc):
        return False


def _payload():
    """一份覆盖编码分支的最小数据：int / datetime / 中文 / None。"""
    out = {}
    for table, cols in check_sync.SPECS.items():
        values = []
        for i, _col in enumerate(cols):
            if i == 0:
                values.append(1)
            elif i == 1:
                values.append(datetime(2026, 11, 1, 8, 0, 0))
            elif i == 2:
                values.append("2号工位")
            elif i == len(cols) - 1:
                values.append(None)
            else:
                values.append("x")
        out[table] = [dict(zip(cols, values))]
    return out


class CsvExportSideEffectTest(unittest.TestCase):
    def setUp(self):
        self.seen = {}
        self._orig_insert = check_sync.insert_rows
        check_sync.insert_rows = (
            lambda conn, table, rows, src: self.seen.__setitem__(table, rows)
        )
        self.data = _payload()

    def tearDown(self):
        check_sync.insert_rows = self._orig_insert

    def test_repo_csvs_are_byte_identical_after_export(self):
        before = _digests(REPO_CSV_DIR)
        check_sync.load_csv(None, self.data)
        self.assertEqual(before, _digests(REPO_CSV_DIR),
                         "闸把仓库里的 CSV 改写了：跑一次矩阵就在工作区留 diff")

    def test_round_trip_still_goes_through_a_file(self):
        check_sync.load_csv(None, self.data)
        self.assertEqual(set(self.seen), set(check_sync.SPECS),
                         "每张表都该被读回来交给装载器，否则 CSV 形态等于没测")
        for table, rows in self.seen.items():
            self.assertEqual(len(rows), 1)
            self.assertEqual(set(rows[0]), set(check_sync.SPECS[table]))

    def test_catches_a_write_back_into_a_repo_layout(self):
        """反证：同一个断言，换成一个"假仓库目录"当工作目录时必须判红。"""
        fake = Path(tempfile.mkdtemp(prefix="fde_fake_repo_"))
        src = REPO_CSV_DIR / "defect_logs.csv"
        (fake / "defect_logs.csv").write_bytes(src.read_bytes())
        before = _digest(fake / "defect_logs.csv")
        with mock.patch.object(check_sync, "TemporaryDirectory",
                               lambda prefix=None: _FixedDir(fake)):
            check_sync.load_csv(None, self.data)
        after = _digest(fake / "defect_logs.csv")
        self.assertNotEqual(before, after, "假仓库目录没被改写 → 上面那条是空跑")


if __name__ == "__main__":
    unittest.main()
