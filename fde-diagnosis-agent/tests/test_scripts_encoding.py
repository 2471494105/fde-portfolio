"""所有 PowerShell 脚本必须是 **UTF-8 with BOM**。

为什么：Windows PowerShell 5.1 读无 BOM 文件时按 ANSI（简中系统 = GBK）解码。
脚本里有中文注释或中文提示时，整份文件会被解成乱码，`powershell -File` 直接
报**语法错**，而且报的位置与真因差十万八千里。

2026-12-11 真踩过一次：新写的 `register_autodiag_task.ps1` 无 BOM，运行时
`-Action status` 报 `Array index expression is missing or not valid` 与
`The string is missing the terminator`，看起来像引号写错，实际是编码。
同目录其余 7 个 .ps1 都是 BOM——**新加的那一个漏了**，而没有任何闸在看这件事。

pwsh 7 能正确读无 BOM 的 UTF-8，所以"在我机器上跑得好好的"很容易成立；
`install_tasks_admin.ps1` 这类脚本却明确要求用 `powershell.exe` 跑（管理员提权）。
只验 pwsh 会漏。
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOM = b"\xef\xbb\xbf"


class AllPowerShellScriptsHaveBom(unittest.TestCase):
    def test_every_ps1_starts_with_utf8_bom(self):
        files = sorted(list(ROOT.glob("scripts/*.ps1")) + list(ROOT.glob("deploy/*.ps1")))
        # 空 glob 会让这条测试变成永远绿——先钉住"确实找到了脚本"
        self.assertGreaterEqual(len(files), 8, f"没找到脚本，路径对不对？{ROOT}")
        bad = []
        for p in files:
            head = p.read_bytes()[:3]
            if head != BOM:
                bad.append(f"{p.relative_to(ROOT)} 开头是 {head.hex()}（应为 efbbbf）")
        self.assertEqual(bad, [], "Windows PowerShell 5.1 会把无 BOM 的中文解码成乱码，"
                                 "报的却是语法错：\n" + "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
