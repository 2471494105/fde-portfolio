"""B-4：源码里不许再出现带口令的连接串（本仓是 PUBLIC）。

背景（2026-12-12）：`runlog.RO_DSN` 的默认值里内置了 `ro_reader:<口令>`，而
`gh repo view` 确认 `2471494105/fde-portfolio` 是 public——口令进了公开 Git 历史。
依据（The Twelve-Factor App, III. Config）：“A litmus test for whether an app has all
config correctly factored out of the code is whether the codebase could be made open
source at any moment, without compromising any credentials.” 本仓**就是**开源的，
所以这条不是风格建议，是判据本身。

这个测试是「别再写回去」的闸，不是「历史已经干净」的证明：已提交的旧口令
改代码撤不回来，只能靠库侧轮换（台账 DOC §三十三/§三十五）。

2026-12-12 晚（C 批第三步）：48 个脚本的 `postgres:postgres` 默认值已全部改走
`pgdsn.admin(db=...)`，因此白名单**不再**给 `postgres:postgres` 留位——留着它等于
「允许写回去」，闸就只对别人有效。现在只剩三类残留在放行范围内，都不是口令：
占位符（`<用户>:<口令>`）、格式槽（`%s` / `{u.password}`）、哑值（`u:p` / `x:y`）。
"""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 两个演示仓平级：mock-mes 是「客户库」，fde-rag-demo 是本地 RAG demo（gitignore 掉的）
MOCK = ROOT.parent / "mock-mes"
RAG = ROOT.parent / "fde-rag-demo"

# `scheme://user:password@host` —— 只认「冒号后面非空」的那种，`ro_reader@host`
# （无口令）和 `//localhost:5432/db`（端口冒号，后面没有 `@`）都不算。
#
# 为什么把主机段也咬进来（2026-12-12 收紧）：上一版正则在 `@` 处截断，于是白名单
# 只能写成 `postgresql://postgres:postgres@` 这种不带主机的形态——那等于放行
# 「任何主机上的默认口令」，闸对真正要紧的那一条恰好失效。咬住主机之后，
# 白名单才能精确到一条夹具。
DSN_WITH_PW = re.compile(
    r"[a-zA-Z][a-zA-Z0-9+.\-]*://"     # scheme
    r"[^\s/:@'\"]+:[^\s/@'\"]+@"       # user:password@
    r"[^\s/'\")]+"                     # host:port（到 `/` 为止，库名不参与比对）
)

# 扫哪些后缀：`.py` 之外，mock-mes 的 SQL 与 ps1 也写死过口令（`sql/001_roles.sql`
# 的 `\set` 与 `bootstrap.ps1` 的 `$env:PGPASSWORD`），所以它们一起扫。
SUFFIXES = ("*.py", "*.sql", "*.ps1")
_SKIP_PARTS = {"venv", ".venv", ".git", ".idea", "__pycache__", "node_modules"}
_SKIP_NAMES = {"test_no_plaintext_dsn.py"}   # 本文件：它自己就是白名单表

# 哑值对：用户名与口令都是「一眼假」的单字母/单词，不是任何环境的凭据。
# 判据是**成对**匹配，不是「口令短就放过」——`postgres:postgres` 撞不进来。
DUMB_PAIRS = {("user", "pw"), ("u", "p"), ("x", "y"), ("nobody", "nothing")}


def _scan(root, suffix=("*.py",)):
    """扫一棵树，返回 (命中列表, 实际扫过的文件数)。

    文件数是为了让「扫了 0 个文件所以全绿」这种空转现形（见 `test_gate_is_not_vacuous`）。
    """
    hits, n = [], 0
    if not root.is_dir():
        return hits, n
    for pat in suffix:
        for p in sorted(root.rglob(pat)):
            if _SKIP_PARTS & set(p.parts) or "raw_secrets" in p.parts:
                continue
            if p.name in _SKIP_NAMES:
                continue
            n += 1
            text = p.read_text(encoding="utf-8", errors="replace")
            for m in DSN_WITH_PW.findall(text):
                if _is_placeholder(m):
                    continue
                hits.append(f"{p.relative_to(root)}: {m}")
    return hits, n


def _is_placeholder(match):
    """占位符 / 格式槽 / 哑值——三种「不是口令」的形状，逐条给理由：

    ① `<用户>:<口令>`：尖括号是写给人看的占位，真口令是字母数字，撞不进尖括号。
    ② `%s`、`{u.password}`：格式槽。值在调用时才填，源码里没有口令可泄。
    ③ `u:p`、`x:y` 这类成对哑值：只出现在测试夹具里（连接必然失败/被 mock 拦下）。
    """
    head = match.split("://", 1)[1].split("@", 1)[0]
    if ":" not in head:
        return False
    user, pw = head.split(":", 1)
    if any(ch in user + pw for ch in "<>{}") or "%s" in pw:
        return True
    return (user, pw) in DUMB_PAIRS


class NoPlaintextDsnTest(unittest.TestCase):
    def test_product_code_has_no_password(self):
        """整棵 agent 仓：一处都不许有（占位符/格式槽/哑值除外）。

        2026-12-12 之前只扫 `app/` 与 `scripts/`——`eval/`、`mock_qms/`、`tests/`
        里写死口令没人看得见，其中 `eval/trials.py` 那条还会顺手改掉 `grader_hash`。
        """
        hits, n = _scan(ROOT, SUFFIXES)
        self.assertGreater(n, 150, "扫描范围异常：只扫到 %d 个文件" % n)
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

    def test_super_dsn_comes_from_pgdsn(self):
        """超级用户 DSN 只许从 `pgdsn.admin(db=...)` 来，且不许给库名默认值。

        这条钉两件事：①消费点确实接了线（不是「删掉默认值、留个空串」）；
        ②`admin()` 的 `db` 是必填——写错库是这类脚本最常见的错，默认值会把它藏起来。
        """
        from pgdsn import admin
        for rel in ("app/ds/pg.py", "app/ds/runlog.py", "eval/trials.py",
                    "scripts/check_schema.py", "scripts/check_sync.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("from pgdsn import admin", text, f"{rel} 没接 pgdsn")
            self.assertNotIn("postgres:postgres@", text, f"{rel} 又写回了默认口令")
        with self.assertRaises(TypeError):
            admin()                      # 库名必填

    def test_mock_mes_has_no_password(self):
        """`mock-mes/` 也扫（`.py` + `.sql` + `.ps1`）。

        它是「别人拿去演示」的那半个仓——写死一个口令，等于让每个复现的人都用同一把钥匙。
        """
        if not MOCK.is_dir():
            self.skipTest("本机没有 mock-mes（只克隆了 agent 时正常）")
        hits, n = _scan(MOCK, SUFFIXES)
        self.assertGreater(n, 10, "扫描范围异常：只扫到 %d 个文件" % n)
        self.assertEqual(hits, [], "mock-mes 里出现了带口令的连接串：\n" + "\n".join(hits))

    def test_mock_mes_reads_dsn_from_its_own_module(self):
        """别把 DSN 再写回脚本里：五个消费点 + 超管默认值都必须走 dsn.py。"""
        if not (MOCK / "dsn.py").is_file():
            self.skipTest("本机没有 mock-mes")
        app = (MOCK / "api" / "app.py").read_text(encoding="utf-8")
        self.assertIn('_dsn.dsn("ro")', app)
        self.assertNotIn("ro_reader:", app)
        for rel in ("scripts/inject_faults.py", "scripts/simulate_change.py",
                    "scripts/verify_change_flow.py", "scripts/verify_demo.py",
                    "scripts/verify_obs.py"):
            text = (MOCK / rel).read_text(encoding="utf-8")
            self.assertNotIn("postgres:postgres@", text, f"{rel} 又把超管默认口令写回去了")
            self.assertIn("_dsn.admin_dsn(", text, f"{rel} 没走 dsn.admin_dsn()")

    def test_rag_demo_has_no_password(self):
        """`fde-rag-demo/` 同样扫。它被 gitignore 掉、不随仓发布，所以缺了就跳过。

        仍然要扫：它和 agent 仓共用同一个超管口令（`fde_rag` 库），而「不发布」不等于
        「写死无害」——它就在同一个工作树里，谁 clone 附件包都一起拿到。
        """
        if not RAG.is_dir():
            self.skipTest("本机没有 fde-rag-demo（gitignore 的本地 demo）")
        hits, n = _scan(RAG, ("*.py",))
        self.assertGreater(n, 50, "扫描范围异常：只扫到 %d 个文件" % n)
        self.assertEqual(hits, [], "fde-rag-demo 里出现了带口令的连接串：\n" + "\n".join(hits))

    def test_gate_is_not_vacuous(self):
        """负例：一个真口令必须被抓到。闸自己空转时，上面几条会全绿。"""
        fake = "postgresql://postgres:hunter2026pw@db.internal:5432/fde_client"
        self.assertFalse(_is_placeholder(fake), "占位符判定把真口令放过了")
        self.assertTrue(DSN_WITH_PW.search(fake), "正则抓不到带口令的 DSN")
        self.assertFalse(_is_placeholder("postgresql://postgres:postgres@localhost:5432/x"),
                         "默认口令 `postgres:postgres` 被当成哑值——闸等于失效")

    def test_secret_file_is_not_tracked(self):
        """私密文件必须被 git 忽略——上一版 `data/raw_secrets/` 其实没挡住子目录。"""
        secrets = [ROOT / "data" / "raw_secrets" / "ro_dsn.txt",
                   ROOT / "data" / "raw_secrets" / "pg_super.txt"]
        present = [p for p in secrets if p.exists()]
        if not present:
            self.skipTest("本机没有私密文件（换机器/CI 上正常）")
        for secret in present:
            r = subprocess.run(["git", "check-ignore", "-v", str(secret)],
                               cwd=str(ROOT), capture_output=True, text=True)
            self.assertEqual(r.returncode, 0,
                             f"{secret.name} 没被 gitignore 挡住：\n" + (r.stdout or r.stderr))


if __name__ == "__main__":
    unittest.main()
