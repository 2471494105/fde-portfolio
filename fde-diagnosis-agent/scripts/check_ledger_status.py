# -*- coding: utf-8 -*-
"""账本对账：标题说「已修」、状态行还写「未做」，这种自相矛盾必须有人看着。

为什么需要它（类 6 第一条实例的残留）
------------------------------------
2026-12-02 的类 6 修掉了 D-14 那一条：标题写「已修（见 §22.2）」，同一节表格
末行写「未做」。改完之后才发现同型残留还有五行——

    D-7 / D-12 / D-13   标题已标「已修（2026-12-02，见 §22.2）」，状态行仍「未做」
    D-4  / D-16         连标题都没标，状态行仍「未做」，而两者分别在 afcfbc1、
                        cd79bc9 改完了

前三行是**字面对偶**，看一眼就能抓；后两行没有任何字面痕迹，只能拿 git 历史对账。
当时全仓 `scripts/` 与 `tests/` 里 grep「待做总表」零命中——**没有任何机器在读这份
账本**，它完全靠人记得改。

判据（五条，任一不成立即红）
----------------------------
1. 标题含「已修」/「已做」，而同一节的「| 状态 |」行两者都不含 → 红。
   这条就是 D-7/D-12/D-13 的形态：同一条缺陷，同一节里两个答案。
2. 标题说做了，却通篇没有日期（`20xx-xx-xx`）→ 红。
   没有日期的「已修」无法与任何一次 commit 对应，读者只能信字面。
3. 状态行判为「未做」，而 `git log` 里有提交提到这个编号 → 红，并点名 commit。
   这是唯一能抓 D-4/D-16 那种「标题不露痕迹」的路子：账本说没做，历史说做了。
4. 「| 状态 |」行里一个登记词都没有（未做/已做/已修/不改/外部/不做）→ 红。
   自由文本的状态等于没分类，下一个人无法判断该不该动手。
5. 带编号的条目没有「| 状态 |」行 → 红。有条目没状态，等于这条缺陷没记账。

不参与对账的：`### 10.1 批准门`、`### 22.3 …` 这类**没有编号**的小节。
它们不是「一条可做可不做的缺陷」，没有 done/undone 语义，硬套判据只会制造噪音。

已知局限（写出来，不假装覆盖）
------------------------------
- **只管「标题 / 状态行 / git 历史」三者的字面关系**，管不了「代码其实没改、账本
  写了已修」。判据 3 只能证明「有过提到它的提交」，提一句 ≠ 改对了——那要靠连带
  该条目的反向断言（如 `scripts/check_criterion_bindings.py` 那种做法）。
- **判据 3 依赖 commit 文案**。`afcfbc1`（D-4 本体）的提交信息只写「fix(类6)：轴里
  少一个文件」，没写 D-4，所以判据 3 抓不到它——本次是靠人读 diff 才发现。要让这
  类漏项也自动红，得改成「按 diff 命中文件反查」的更强的对账，那是另一件事。
- **只读这一份总表**。`docs/` 下其它章节里的「已修/未做」不在范围内。
- 在 git 不可用的位置（如 `prove_gates.py` 的临时副本，`_SKIP` 里没有 `.git`），
  判据 3 **未看守**：此时若其余四条都过，退出码是 3 而不是 0。

反证（真跑过，2026-12-02）
--------------------------
`scripts/prove_gates.py` 里有一条 `ledger_self_contradiction`：往副本的账本末尾追加
一条「标题已修（含日期）/ 状态未做」的假条目 → 本闸必须红，且红在判据 1。
另有一条是它第一次在真仓库上运行：D-7 / D-12 / D-13 被判据 1 点名，D-16 被判据 3
点名（`cd79bc9` 的提交信息里写着 D-16）。

退出码
    0  五条都成立
    2  有违反
    3  读不到账本，或 git 不可用（判据 3 未看守）——未看守不等于通过

用法
    python -X utf8 scripts/check_ledger_status.py
    python -X utf8 scripts/check_ledger_status.py --json
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "docs" / "20261125_03_待做总表.md"

# 条目标题里的编号。这份表混着 D-/G-/K-/P2-/B- 几套字号，收全一点：
# 漏一个号就等于漏一条对账。前向断言 `(?<![A-Za-z0-9])` 防 `BD-1` 这类误配。
ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:P2|D|G|K|B)-\d+")

# 只有「以编号开头」的 `### ` 才是**缺陷条目**。
# 这条限定是第一次跑真仓库时逼出来的：`### 22.2 批次一（D-7/D-12/D-13 …）` 这种
# 小节标题里也带着编号，它没有「| 状态 |」行，于是被判据 5 错杀四条。
# 小节是正文的重述，不是一条可做可不做的缺陷；按「首词是编号」划界最不容易漂。
ENTRY_RE = re.compile(r"^### (?:P2|D|G|K|B)-\d+")

# 表示「这条已经动过了」的词。两个都收，是因为表里两批人用了两套写法
# （§22.2 批写「已修」，§23 之后写「已做」）。只认一个就会把另一批全判红。
DONE_WORDS = ("已修", "已做")

# 状态词的登记册。一个状态必须落在其中之一，否则判据 4 红。
# 「不改」「外部」「不做」也是状态：它们是**人的决定**，不是遗忘。
STATUS_WORDS = ("未做", "已做", "已修", "不改", "外部", "不做")

DATE_RE = re.compile(r"20\d\d-\d\d-\d\d")
STATUS_PREFIX = "| 状态 |"


def split_entries(lines):
    """按 `### ` 切条目。`## ` 级标题只结束当前条目，自己不成为条目。"""
    out, cur = [], None
    for i, line in enumerate(lines, start=1):
        if line.startswith("### "):
            if cur:
                out.append(cur)
            cur = {"line": i, "header": line.rstrip(), "body": []}
        elif line.startswith("## "):
            if cur:
                out.append(cur)
                cur = None
        elif cur is not None:
            cur["body"].append(line.rstrip())
    if cur:
        out.append(cur)
    return out


def status_text(body):
    """这一节的第一条「| 状态 |」行内容；没有则 None。"""
    for line in body:
        if line.startswith(STATUS_PREFIX):
            return line[len(STATUS_PREFIX):].strip()
    return None


def _clip(text, n=40):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


def audit(text, commits):
    """纯判定。`commits` 是 [(短 sha, 提交标题)]，可注入，供单测喂假历史。"""
    broken = []
    for e in split_entries(text.splitlines()):
        hdr = e["header"]
        if not ENTRY_RE.match(hdr):
            continue                      # 10.1 / 22.2 / 22.3 这类小节，不参与对账
        ids = ID_RE.findall(hdr)
        if not ids:
            continue
        gid = ids[0]
        st = status_text(e["body"])

        if st is None:
            broken.append("判据5 破：%s 有条目却没有「| 状态 |」行——状态不写，等于不记账"
                          % gid)
            continue

        hdr_done = any(w in hdr for w in DONE_WORDS)
        st_done = any(w in st for w in DONE_WORDS)

        if hdr_done and not st_done:
            broken.append("判据1 破：%s 标题说做了、状态行说没做（L%d 状态：%s）"
                          % (gid, e["line"], _clip(st)))

        if hdr_done and not DATE_RE.search(hdr + " " + st):
            broken.append("判据2 破：%s 说做了，却通篇没写做到哪一天" % gid)

        if not any(w in st for w in STATUS_WORDS):
            broken.append("判据4 破：%s 的状态行不在登记册里（%s）"
                          % (gid, _clip(st)))

        # 判据 3 只在「明确判为未做」的条目上跑：状态里同时写了「① 已做、③ 未做」
        # 的（D-24 就是）属部分完成，交给判据 1/2 去看标题，不在这里重复判。
        if ("未做" in st) and not st_done:
            hit = [c for c in commits
                   if re.search(re.escape(gid) + r"(?!\d)", c[1])]
            if hit:
                broken.append(
                    "判据3 破：%s 状态写「未做」，但 git 里有提它的提交（%s）"
                    % (gid, "；".join("%s %s" % (h, _clip(s, 30)) for h, s in hit[:3])))
    return broken


def read_commits(root=ROOT):
    """取最近的提交标题。返回 ([(sha, subject)], 读不出的原因)。

    读不出时返回空列表 + 原因，**不抛错**：由调用方把「判据 3 未看守」说清楚，
    而不是让整条闸崩掉、被读成「有违反」。
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "log", "--format=%h\t%s", "-n", "500"],
            capture_output=True, text=True, encoding="utf-8", timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:       # 无 git / 超时
        return [], "调用 git 失败（%s）" % type(exc).__name__
    if out.returncode != 0:
        return [], ("git 退出码 %d：%s"
                    % (out.returncode, _clip((out.stderr or "").strip(), 80)))
    rows = [line.split("\t", 1) for line in out.stdout.splitlines() if "\t" in line]
    return [(r[0], r[1]) for r in rows if len(r) == 2], ""


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    as_json = "--json" in argv

    if not LEDGER.exists():
        print("未看守：读不到 %s" % LEDGER.name)
        return 3
    text = LEDGER.read_text(encoding="utf-8")
    commits, why = read_commits()
    broken = audit(text, commits)

    if as_json:
        print(json.dumps({"ok": not broken, "ledger": LEDGER.name,
                          "commits": len(commits), "git_note": why,
                          "broken": broken}, ensure_ascii=False, indent=1))
    else:
        if why:
            # 判据 3 没跑，就不能说「账本一致」——这句必须在红之前先说。
            print("!! 判据3 未看守：%s" % why)
        if broken:
            print("对不上：")
            for b in broken:
                print("  - " + b)
        else:
            print("一致。账本的标题、状态行、git 历史三者对得上")

    if broken:
        return 2
    if why:
        return 3                       # 未看守不等于通过
    return 0


if __name__ == "__main__":
    sys.exit(main())
