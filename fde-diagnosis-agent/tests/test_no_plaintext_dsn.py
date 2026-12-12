"""B-4：源码里不许再出现带口令的连接串（本仓是 PUBLIC）。

背景（2026-12-12）：`runlog.RO_DSN` 的默认值里内置了 `ro_reader:<口令>`，而
`gh repo view` 确认 `2471494105/fde-portfolio` 是 public——口令进了公开 Git 历史。
依据（The Twelve-Factor App, III. Config）：“A litmus test for whether an app has all
config correctly factored out of the code is whether the codebase could be made open
source at any moment, without compromising any credentials.” 本仓**就是**开源的，
所以这条不是风格建议，是判据本身。

这个测试是「别再写回去」的闸，不是「历史已经干净」的证明：已提交的旧口令
改代码撤不回来，只能靠库侧轮换（台账 DOC §三十三 记了这件事，未做）。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# `scheme://user:password@host` —— 只认「冒号后面非空」的那种，`ro_reader@host`
# （无口令）和 `//localhost:5432/db`（端口冒号，后面没有 `@`）都不算。
DSN_WITH_PW = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s/:@'\"]+:[^\s/@'\"]+@")

# 允许留着的明文：
# ① `postgres:postgres` —— PostgreSQL 安装时的默认本机超级用户，用户名与口令相同、
#    只监听 localhost，不构成「泄漏某个环境的秘密」。
#    代价（失效条件）：一旦部署到非本机环境，这一行必须改成 env；届时把它从白名单删掉。
# ② `{u.username}:{u.password}` —— f-string 模板，不是字面量口令（还原库的用户输入）。
# 白名单只允许「短到 `@`」的形态：正则匹配到主机前就停，免得漏掉 DSN 尾巴上的差异。
# 未覆盖：`mock-mes/`（演示夹具，另有三条角色口令）——它不在本测试扫描的两根目录里，
# 台账 §三十三 记了这笔账，下一批处理；这不是「已干净」，是「尚未动」。
ALLOWED = {
    "postgresql://postgres:postgres@",
    "postgresql://{u.username}:{u.password}@",
    # `scripts/backup_db.py` 报错文案里的占位符（「要 postgresql://user:pw@host:port/db」），
    # 不是口令。改文案也能消掉这条，但那是为人读的提示，不值得为闸让路。
    "postgresql://user:pw@",
}


def _pys(paths):
    for p in paths:
        if p.is_file():
            yield p
        else:
            yield from p.rglob("*.py")


class NoPlaintextDsnTest(unittest.TestCase):
    def test_product_code_has_no_password(self):
        """`app/` 与 `scripts/`：一处都不许有（白名单里的本机超级用户除外）。"""
        hits = []
        for p in _pys([ROOT / "app", ROOT / "scripts"]):
            text = p.read_text(encoding="utf-8", errors="replace")
            for m in DSN_WITH_PW.findall(text):
                if m not in ALLOWED:
                    hits.append(f"{p.relative_to(ROOT)}: {m}")
        self.assertEqual(hits, [], "源码里出现了带口令的连接串：\n" + "\n".join(hits))

    def test_ro_dsn_comes_from_outside_the_code(self):
        """只读 DSN 的口令必须来自 env 或本机私密文件，不在源码里。"""
        from app.ds import runlog
        src = (ROOT / "app" / "ds" / "runlog.py").read_text(encoding="utf-8")
        # 解析顺序写死在源码里：env → 私密文件 → 不带口令的兜底
        self.assertIn("FDE_CLIENT_RO_DSN", src)
        self.assertIn("ro_dsn.txt", src)
        # 兜底那一条不许带口令；这里只看「代码字面量」，不看运行期解析结果
        # （本机有私密文件，`runlog.RO_DSN` 带口令是正常的）。
        for m in DSN_WITH_PW.findall(src):
            self.assertNotIn("ro_reader:", m)
        self.assertTrue(runlog.RO_DSN.startswith("postgresql://"))

    def test_secret_file_is_not_tracked(self):
        """私密文件必须被 git 忽略——上一版 `data/raw_secrets/` 其实没挡住子目录。"""
        import subprocess
        secret = ROOT / "data" / "raw_secrets" / "ro_dsn.txt"
        if not secret.exists():
            self.skipTest("本机没有私密文件（换机器/CI 上正常）")
        r = subprocess.run(["git", "check-ignore", "-v", str(secret)],
                           cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0,
                         "私密文件没被 gitignore 挡住：\n" + (r.stdout or r.stderr))


if __name__ == "__main__":
    unittest.main()
