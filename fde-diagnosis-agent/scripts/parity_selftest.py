# -*- coding: utf-8 -*-
"""对账的反向自测：故意弄坏一条，看它报不报。

现在证的是哪一份
----------------
`tests/test_ds_parity_section.py` —— 两个临时库（`pgfix.make_database`）上跑真判据：
① 干净夹具退 0；②⑦ 一格差异 / 台账缺一台都退 1 并被点名；③ 源不可用退 2；
⑩ 拿 QMS 口径的旧种子当游标侧，22 处不一致。它不碰本机任何真库。

为什么不再改 `data/external/devices.csv`
----------------------------------------
原来的做法是「把 CX-103 的 lens_model 改坏，看对账报不报」。2026-12-04（`3c07811`）
把对照面从那份 CSV 换成 `fde_client.md_device` 之后，这个动作**再也没有被读过**：
判据只连两个库，不看 CSV。于是它从那天起每天都打印

    [2/3] 改坏后没被抓到（exit=0）

——一句和「闸坏了、什么都拦不住」完全同形的话，而它只是说「我改的东西没人看」。
本脚本 2026-11-25 之后没再改过，也没进 CI，所以 9 天里没人发现它是假的
（2026-12-13 跑 P5 补证时才发现）。留着一个会撒谎的反证，比没有反证更糟。

为什么也不改成去改 `fde_client.md_device`
----------------------------------------
那是客户库。自测要往里面写一行再还原：中途 Ctrl-C / 掉线就留下脏数据，而这行
脏数据的症状恰好是「对账红」——下一个人会先怀疑闸，不会怀疑自测。写客户库换
一句「能红」，不值。临时库那版把「同一件事」证得更干净：两库都是它自己造的。

用法不变
--------
    python -X utf8 scripts/parity_selftest.py     # 退出码 = 那组用例的结果
没有 `FDE_TEST_PG_DSN` 或 `fde_test` 库时整组 Skip，退出码仍是 0（`unittest`
把 skip 算成功）——那说明「这台机器没库」，不是「闸坏了」。两件事分开看：
CI 的 `postgres` job 对 `skipped=` 判红，所以「有库还跳过」不会发生。
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = "tests.test_ds_parity_section"


def main() -> int:
    proc = subprocess.run([sys.executable, "-X", "utf8", "-m", "unittest",
                           MODULE, "-v"], cwd=str(ROOT))
    if proc.returncode != 0:
        print(f"[FAIL] {MODULE} 没过：对账的反证不成立（exit={proc.returncode}）")
        return 1
    print(f"[OK] 对账抓得住差异，且能回到绿（{MODULE}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
