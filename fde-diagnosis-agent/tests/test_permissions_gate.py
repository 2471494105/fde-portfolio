# -*- coding: utf-8 -*-
"""权限读数：读不懂就当没有（AGENTS 十九的判据守门人）。

这组用例盯的不是"闸能不能跑"，是**四态顺序**：
    deny → ask → allow → 按 mode 的默认
以及一条比顺序更要紧的性质：**读数不可信时，结论必须是 unknown，而不是某一个具体档位**。
2026-12-12 那次事故的形状正是"读不懂却给了个自信的答案"，所以这里每条 unknown 用例
都配了一条正向对照——否则"永远 unknown"也能全绿。
"""
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for p in (ROOT, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import check_permissions as gate  # noqa: E402

NOW = dt.datetime(2026, 12, 12, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))


def cfg(**over):
    """一份合法读数。`over` 覆盖任意字段，用例只写它关心的那一处差异。"""
    base = {
        "mode": "confirm-on-demand",
        "source": "human",
        "observed_at": "2026-12-12T17:20:00+08:00",
        "policy_version": 1,
        "allow": ["fs.read", "fs.write"],
        "require_confirm": ["git.push"],
        "deny": ["fs.delete"],
    }
    base.update(over)
    return base


class 读数不可信(unittest.TestCase):
    def test_没有配置文件就是unknown(self):
        d = gate.judge("fs.read", None)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("no-config", d.reason)

    def test_档位不在枚举里是unknown(self):
        d = gate.judge("fs.read", cfg(mode="bypass"), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("bad-mode", d.reason)

    def test_动作拼错是unknown而不是退化(self):
        """`fs.delet` 不能被当成"未列动作"：那在 full-access 下会变成 allow。"""
        d = gate.judge("fs.delet", cfg(mode="full-access"), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("unknown-action", d.reason)
        # 正向对照：同一个动作名，拼对了就是 allow —— 证明上面那条不是因为整段都坏。
        self.assertEqual(gate.judge("fs.write", cfg(mode="full-access"), NOW).effect, "allow")

    def test_缺observed_at是unknown(self):
        d = gate.judge("fs.read", cfg(observed_at=None), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("bad-observed-at", d.reason)

    def test_读数过期是unknown(self):
        d = gate.judge("fs.read", cfg(observed_at="2026-10-01T00:00:00+08:00"), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("stale", d.reason)

    def test_读数来自未来是unknown(self):
        d = gate.judge("fs.read", cfg(observed_at="2026-12-20T00:00:00+08:00"), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("observed-in-future", d.reason)

    def test_策略由agent自己写是unknown(self):
        d = gate.judge("fs.read", cfg(source="agent"), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("bad-source", d.reason)

    def test_缺policy_version是unknown(self):
        d = gate.judge("fs.read", cfg(policy_version=None), NOW)
        self.assertEqual(d.effect, "unknown")
        self.assertIn("no-policy-version", d.reason)


class 四态顺序(unittest.TestCase):
    def test_deny压过allow(self):
        d = gate.judge("fs.delete", cfg(allow=["fs.delete"], deny=["fs.delete"]), NOW)
        self.assertEqual(d.effect, "deny")

    def test_ask压过allow(self):
        d = gate.judge("git.push", cfg(allow=["git.push"], require_confirm=["git.push"]), NOW)
        self.assertEqual(d.effect, "ask")

    def test_deny压过ask(self):
        d = gate.judge("git.push", cfg(require_confirm=["git.push"], deny=["git.push"]), NOW)
        self.assertEqual(d.effect, "deny")

    def test_full_access也绕不过deny(self):
        """判据②：档位只决定"没点名"的动作，不能给 deny 开例外。"""
        d = gate.judge("fs.delete", cfg(mode="full-access"), NOW)
        self.assertEqual(d.effect, "deny")

    def test_三个档位的默认值各不相同(self):
        self.assertEqual(gate.judge("db.read", cfg(mode="read-only"), NOW).effect, "deny")
        self.assertEqual(gate.judge("db.read", cfg(mode="confirm-on-demand"), NOW).effect, "ask")
        self.assertEqual(gate.judge("db.read", cfg(mode="full-access"), NOW).effect, "allow")


class 仓库策略本身(unittest.TestCase):
    def test_仓库里的permissions是干净的(self):
        config, error = gate.load_config()
        self.assertIsNotNone(config, f"读不到 ops/permissions.json：{error}")
        self.assertEqual(gate.check_policy(config, error), [])

    def test_三条关键控制必须在deny里(self):
        config, _ = gate.load_config()
        missing = [a for a in gate.MUST_BE_DENIED if a not in (config.get("deny") or [])]
        self.assertEqual(missing, [], f"关键动作被移出 deny：{missing}")

    def test_deny里的动作名拼错要报(self):
        bad = gate.check_policy(cfg(deny=list(gate.MUST_BE_DENIED) + ["fs.delet"]), "")
        self.assertTrue(any("不在枚举里" in b for b in bad), bad)

    def test_删掉文件是红不是跑不了(self):
        """CI 里配置丢了必须是红：`--action` 下才是 unknown(3)。"""
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nope.json"
            config, error = gate.load_config(missing)
            self.assertIsNone(config)
            self.assertEqual(gate.check_policy(config, error),
                             [f"读不到策略读数（{error}）：没有读数的权限等于没有权限"])


class 自述常量扫描(unittest.TestCase):
    def test_写到文件里的权限常量会被抓到(self):
        """两种形状都要抓到：带前缀的，以及最朴素的 `MODE = ...`。

        第一版正则只抓得到前者（前缀那段把首字母吃掉了），是 prove_gates 里那条
        变异戳穿的——所以这里把两种形状同时钉住，别再退回只抓一种。
        """
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "some_module.py"
            p.write_text(
                "X = 1\n"
                + "MODE = " + '"full_access"' + "\n"
                + "PERM_" + 'MODE = "read-only"' + "\n",
                encoding="utf-8",
            )
            hits = gate.scan_self_report(Path(td))
            self.assertEqual([h.split(":")[1] for h in hits], ["2", "3"], hits)

    def test_说明文字里出现这个词不算违规(self):
        """防假红：文档、注释、普通字符串里出现 full_access 是正常的。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "notes.py"
            p.write_text(
                'DOC = """事故里出现过 full_access 这个词，这是说明不是常量"""\n'
                "# 也有人把它写进注释：full_access\n"
                'OTHER = "full_access"\n',  # 名字里没有 mode/permission，不算自述
                encoding="utf-8",
            )
            self.assertEqual(gate.scan_self_report(Path(td)), [])

    def test_自身不被扫描(self):
        """check_permissions.py 持有枚举定义，扫到自己就是永久假红。"""
        self.assertIn("check_permissions.py", gate._SCAN_SKIP_FILES)

    def test_扫全仓是绿的(self):
        self.assertEqual(gate.scan_self_report(gate.REPO), [])


if __name__ == "__main__":
    unittest.main()
