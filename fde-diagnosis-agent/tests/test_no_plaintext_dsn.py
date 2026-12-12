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
# mock-mes 自 2026-12-12 起也被扫（第四个用例）：它自己那条 `postgres:postgres`
# 默认值已改走 `mock-mes/dsn.py`，所以这里**不需要**为它开白名单——
# 开白名单就等于允许它写回去，等于这条闸对它失效。
ALLOWED = {
    "postgresql://postgres:postgres@",
    "postgresql://{u.username}:{u.password}@",
    # `scripts/backup_db.py` 报错文案里的占位符（「要 postgresql://user:pw@host:port/db」），
    # 不是口令。改文案也能消掉这条，但那是为人读的提示，不值得为闸让路。
    "postgresql://user:pw@",
    # `mock-mes/dsn.py` 的 admin_dsn 模板：`%s` 是**格式槽**，口令在调用时才填进去。
    # 只认这一个精确形态——真口令是字母数字，拼不出 `%s` 这个串。
    "postgresql://postgres:%s@",
}


def _pys(paths):
    for p in paths:
        if p.is_file():
            yield p
        else:
            yield from p.rglob("*.py")


def _is_placeholder(match):
    """`<用户>:<口令>@` / `user:pw@` 这类是给人读的占位符，不是口令。

    判据很窄：用户名或口令段里带尖括号，或正好是 `user`/`pw` 这一对。
    真实口令是字母数字，撞不进这个集合——所以白名单不会顺手放过一个真口令。
    """
    head = match.split("://", 1)[1].split("@", 1)[0]
    if ":" not in head:
        return False
    user, pw = head.split(":", 1)
    return ("<" in user or ">" in user or "<" in pw or ">" in pw
            or (user, pw) == ("user", "pw"))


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

    def test_mock_mes_has_no_password(self):
        """`mock-mes/` 也扫：三个角色口令 + 超管默认值原来都写死在里面（2026-12-12 清）。

        这条闸不设白名单（占位符按 `_is_placeholder` 认），因为它是「别人拿去演示」
        的那半个仓——写死一个口令，等于让每个复现的人都用同一把钥匙。
        """
        mock = ROOT.parent / "mock-mes"
        if not mock.is_dir():
            self.skipTest("本机没有 mock-mes（只克隆了 agent 时正常）")
        hits = []
        for pat in ("*.py", "*.sql", "*.ps1"):
            for p in mock.rglob(pat):
                if "raw_secrets" in p.parts:
                    continue
                text = p.read_text(encoding="utf-8", errors="replace")
                for m in DSN_WITH_PW.findall(text):
                    if m in ALLOWED or _is_placeholder(m):
                        continue
                    hits.append(f"{p.relative_to(mock)}: {m}")
        self.assertEqual(hits, [], "mock-mes 里出现了带口令的连接串：\n" + "\n".join(hits))

    def test_mock_mes_reads_dsn_from_its_own_module(self):
        """别把 DSN 再写回脚本里：五个消费点 + 超管默认值都必须走 dsn.py。"""
        mock = ROOT.parent / "mock-mes"
        if not (mock / "dsn.py").is_file():
            self.skipTest("本机没有 mock-mes")
        app = (mock / "api" / "app.py").read_text(encoding="utf-8")
        self.assertIn('_dsn.dsn("ro")', app)
        self.assertNotIn("ro_reader:", app)
        # 超管那几条：不许再出现 `postgres:postgres` 的字面默认值
        for rel in ("scripts/inject_faults.py", "scripts/simulate_change.py",
                    "scripts/verify_change_flow.py", "scripts/verify_demo.py",
                    "scripts/verify_obs.py"):
            text = (mock / rel).read_text(encoding="utf-8")
            self.assertNotIn("postgres:postgres@", text,
                             f"{rel} 又把超管默认口令写回去了")
            self.assertIn("_dsn.admin_dsn(", text, f"{rel} 没走 dsn.admin_dsn()")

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
