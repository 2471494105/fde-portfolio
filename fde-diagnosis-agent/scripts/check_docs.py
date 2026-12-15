# -*- coding: utf-8 -*-
"""文档域的三道闸，一个入口：索引、引用、账本。

为什么合：`scripts/` 下曾有五十多个 `check_*.py`，每个都自带参数解析、打印格式和
退出码约定。闸多了以后，CI 要记住先跑哪几个、`prove_gates` 要为每条写一份 gate 路径，
加一道闸的成本高到没人愿意加。合的不是判据，是门面：三节各自保留原来的名字、打印
首行和退出码，任一节红，入口非零。

三节（顺序即输出顺序）
----------------------
1. `docs_index`  —— 索引标题篇数 / 表格行数 / docs 文件数三方一致（原 `check_docs_index.py`）
2. `doc_refs`    —— docs 里的 `文件:行号` 必须还能落到真实位置（原 `check_doc_refs.py`）
3. `ledger_status` —— 待做总表的标题、状态行、git 历史三者对账（原 `check_ledger_status.py`）

退出码
------
0  三节全过
2  至少一节有违反（含索引不一致：单跑旧脚本时那一节仍返回 1）
3  至少一节「未看守」（读不到 docs / 账本 / git），且其余没有违反

「未看守」压在 2 之上：没看守住不等于通过，不能因为别的节绿了就把 3 降成 0。

反证
----
`scripts/prove_gates.py` 里 `docs_index` / `doc_refs_out_of_range` /
`ledger_self_contradiction` 三条仍在，gate 路径改指本入口，各自弄坏一处文档必须红。

用法
----
    python -X utf8 scripts/check_docs.py
    python -X utf8 scripts/check_docs.py --only doc_refs
    python -X utf8 scripts/check_docs.py --root <子项目根>
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
INDEX = DOCS / "00_文档索引.md"

# 墓碑行：文件从未入库、刻意保留的那几行。它们的 status 单元格会写明，
# 所以判定用文案而不是维护一份名单——名单会和索引再次脱节。
TOMBSTONE = ("不可引用", "从未入库")

DI_ROW = re.compile(r"^\| `(DOC-[0-9A-Za-z]+)` \| `([^`]+)` \|")
DI_TITLE = re.compile(r"^## docs/（(\d+) 篇）$", re.M)


# ---- 第 2 节 doc_refs 的实现（原 check_doc_refs.py，标识符加 dr_ 前缀） ----
DR_SUFFIXES = ("py", "ps1", "yml", "yaml", "json", "sql", "md")

# 这些目录名开头才算"仓内路径"。名单外的一律当外部/规划中的文件（Odoo 模块、客户机上
# 的部署脚本等），只计数不判红——否则文档里每句"现场会放 deploy/install.ps1"都会变红。
DR_TOP_DIRS = {"app", "scripts", "tests", "eval", "docs", "data", "mock_qms", ".github"}

# 路径里允许出现的字符：项目内文件名都是 ASCII，中文目录名不进引用，避免误吞正文。
# 尾部 `:173-180` 是区间，`:389/1582/3424` 是"同一文件的多处行号"（文档里常这么并列），
# 两者必须分开判：区间要求首尾都在范围内且不倒置，并列点要求每个点都在范围内。
DR_REF_RE = re.compile(
    r"([A-Za-z0-9_][A-Za-z0-9_./\\-]*\.(?:%s))(?::(\d+)((?:[-/]\d+)*))?" % "|".join(DR_SUFFIXES)
)

# 已确认"就是要写历史行号"的例外。键 = (文档相对仓根路径, 原始引用串)，值 = 理由（必须非空）。
# 加条目的门槛：这段文字本身在讲历史（"当时是 405 行"），改了就失真；否则应当改正文。
DR_ALLOW: dict[tuple[str, str], str] = {}

# 「活文档」：它们声明的是**现在**的状态，不是某天的快照。指针一旦落到空白处，
# 就是状态副本过期了，要当场红。历史文档（带日期的复盘/盘点）本来就是快照，
# 指针指的是「当时那行」，行号随代码漂走是它的属性，只计数不判红。
# 依据 SRE Book ch.6「Every page should be actionable」的反面：一条指向空白的指针
# 既不指向代码、也不指向结论，读的人只会白跑一趟。
DR_LIVE = ("README.md", "00_文档索引.md", "20261125_03_待做总表.md")


def dr_strip_fences(lines: list[str]) -> list[str]:
    """把 ``` 围栏内的行替换成空串，保留行号对齐。"""
    out: list[str] = []
    inside = False
    for line in lines:
        if line.lstrip().startswith("```"):
            inside = not inside
            out.append("")
            continue
        out.append("" if inside else line)
    return out


def dr_find_refs(text: str) -> list[tuple[str, list[int], str]]:
    """返回 (原样引用串, 行号列表, 类型)。类型 = "none" / "point" / "range" / "points"。"""
    refs = []
    for m in DR_REF_RE.finditer(text):
        start = m.start(1)
        if text[max(0, start - 8):start].endswith("://"):
            continue            # URL 里的路径，不是本地引用
        nums = re.findall(r"\d+", m.group(3) or "")
        if m.group(2) is None:
            refs.append((m.group(0), [], "none"))
        elif not nums:
            refs.append((m.group(0), [int(m.group(2))], "point"))
        elif m.group(3).startswith("-"):
            refs.append((m.group(0), [int(m.group(2))] + [int(x) for x in nums], "range"))
        else:
            refs.append((m.group(0), [int(m.group(2))] + [int(x) for x in nums], "points"))
    return refs


def dr_build_index(root: Path) -> dict[str, list[Path]]:
    """basename -> 候选路径。

    用 `os.walk` 并在目录层剪枝，不用 `rglob`：仓根的 `.git` 里有几千个对象文件，
    rglob 会把它们全走一遍才在 `parts` 里丢掉——第一版因此白花十几秒。
    """
    index: dict[str, list[Path]] = {}
    skip = {".git", "venv", "__pycache__", "node_modules", ".pytest_cache", "chroma_db"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for fn in filenames:
            index.setdefault(fn, []).append(Path(dirpath) / fn)
    return index


def dr_resolve(ref: str, doc: Path, root: Path, index: dict[str, list[Path]]) -> list[Path]:
    """按路径 / 相对 doc 目录 / 全仓唯一文件名依次找。返回候选（可能 0 条或 1 条）。"""
    rel = ref.replace("\\", "/")
    if "/" in rel:
        for base in (root, doc.parent, root.parent):
            cand = (base / rel)
            if cand.is_file():
                return [cand]
        return []
    return index.get(rel, [])


def dr_count_lines(p: Path) -> int:
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        return len(f.read().splitlines())


def dr_audit(root: Path) -> dict:
    root = root.resolve()
    docs = sorted((root / "docs").rglob("*.md")) if (root / "docs").is_dir() else []
    readmes = [p for p in (root / "README.md", root.parent / "README.md") if p.is_file()]
    if not docs and not readmes:
        return {"ok": False, "why": "docs 目录与 README 都不存在，什么都没看守"}
    index = dr_build_index(root.parent if (root.parent / ".git").is_dir() else root)

    stats = {"docs": len(docs) + len(readmes), "in_repo": 0, "bare_line": 0, "loose": 0}
    hard: list[str] = []
    soft_ambiguous: list[str] = []
    soft_blank: list[str] = []
    soft_bare_missing: list[str] = []
    # 同一份被引用的文件常被十几个文档同时点名（nodes.py 几十次），不缓存就要读几十遍
    body_cache: dict[Path, list[str]] = {}

    def body_of(p: Path) -> list[str]:
        if p not in body_cache:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                body_cache[p] = f.read().splitlines()
        return body_cache[p]

    def check_lines(ref: str, target: Path, nums: list[int], kind: str, where: str,
                    live: bool) -> bool:
        """行号三项判据，命中就记一条红并返回 True。"""
        body = body_of(target)
        n = len(body)
        if kind == "range":
            a, b = nums[0], nums[-1]
            if a < 1 or b > n:
                hard.append(f"{where} 行号越界：{ref}（文件共 {n} 行）")
                return True
            if b < a:
                hard.append(f"{where} 区间倒置：{ref}")
                return True
        else:
            bad = [x for x in nums if x < 1 or x > n]
            if bad:
                hard.append(f"{where} 行号越界：{ref}（第 {'/'.join(map(str, bad))} 行不存在，"
                            f"文件共 {n} 行）")
                return True
        body = target.read_text(encoding="utf-8", errors="replace").splitlines()
        span = range(nums[0], nums[-1] + 1)
        blanks = [x for x in span if not body[x - 1].strip()]
        if not blanks:
            return False
        if live and len(blanks) == len(span):
            # 活文档指向一整段空白：不是「漂了一行」，是这条指针已经没有落点了。
            hard.append(f"{where} 整段空行：{ref}（活文档的指针必须落到内容上）")
            return True
        soft_blank.append(f"{where} 指向空行：{ref}")
        return False

    for doc in docs + readmes:
        rel_doc = doc.relative_to(root.parent) if root.parent in doc.parents else doc.name
        lines = dr_strip_fences(doc.read_text(encoding="utf-8", errors="replace").splitlines())
        for line_no, line in enumerate(lines, 1):
            for ref, nums, kind in dr_find_refs(line):
                if (str(rel_doc), ref) in DR_ALLOW:
                    continue
                where = f"{rel_doc}:{line_no}"
                live = doc.name in DR_LIVE
                name = ref.split(":")[0]
                rel = name.replace("\\", "/")
                for prefix in (root.name + "/", "./"):
                    if rel.startswith(prefix):
                        rel = rel[len(prefix):]
                first = rel.split("/")[0]
                repo_path = "/" in rel and first in DR_TOP_DIRS
                bare = "/" not in rel

                if repo_path and kind != "none":
                    stats["in_repo"] += 1
                    cands = dr_resolve(name, doc, root, index)
                    if not cands:
                        hard.append(f"{where} 带行号但仓内路径不存在：{ref}")
                    elif len(cands) > 1:
                        soft_ambiguous.append(f"{where} 路径多义（{len(cands)} 份）：{ref}")
                    else:
                        check_lines(ref, cands[0], nums, kind, where, live)
                elif bare and kind != "none":
                    stats["bare_line"] += 1
                    cands = index.get(rel, [])
                    if len(cands) == 1:
                        check_lines(ref, cands[0], nums, kind, where, live)
                    elif not cands:
                        soft_bare_missing.append(f"{where} 裸文件名找不到（可能是外部文件）：{ref}")
                    else:
                        soft_ambiguous.append(f"{where} 文件名多义（{len(cands)} 份）：{ref}")
                else:
                    stats["loose"] += 1

    return {
        "ok": not hard,
        "stats": stats,
        "hard": hard,
        "ambiguous": soft_ambiguous,
        "blank": soft_blank,
        "bare_missing": soft_bare_missing,
    }


# ---- 第 3 节 ledger_status 的实现（原 check_ledger_status.py，标识符加 ls_ 前缀） ----
LS_ROOT = Path(__file__).resolve().parents[1]
LS_LEDGER = LS_ROOT / "docs" / "20261125_03_待做总表.md"

# 条目标题里的编号。这份表混着 D-/G-/K-/P2-/B- 几套字号，收全一点：
# 漏一个号就等于漏一条对账。前向断言 `(?<![A-Za-z0-9])` 防 `BD-1` 这类误配。
LS_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:P2|D|G|K|B)-\d+")

# 只有「以编号开头」的 `### ` 才是**缺陷条目**。
# 这条限定是第一次跑真仓库时逼出来的：`### 22.2 批次一（D-7/D-12/D-13 …）` 这种
# 小节标题里也带着编号，它没有「| 状态 |」行，于是被判据 5 错杀四条。
# 小节是正文的重述，不是一条可做可不做的缺陷；按「首词是编号」划界最不容易漂。
LS_ENTRY_RE = re.compile(r"^### (?:P2|D|G|K|B)-\d+")

# 表示「这条已经动过了」的词。两个都收，是因为表里两批人用了两套写法
# （§22.2 批写「已修」，§23 之后写「已做」）。只认一个就会把另一批全判红。
LS_DONE_WORDS = ("已修", "已做")

# 状态词的登记册。一个状态必须落在其中之一，否则判据 4 红。
# 「不改」「外部」「不做」也是状态：它们是**人的决定**，不是遗忘。
LS_STATUS_WORDS = ("未做", "已做", "已修", "不改", "外部", "不做")

LS_DATE_RE = re.compile(r"20\d\d-\d\d-\d\d")
LS_STATUS_PREFIX = "| 状态 |"


def ls_split_entries(lines):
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


def ls_status_text(body):
    """这一节的第一条「| 状态 |」行内容；没有则 None。"""
    for line in body:
        if line.startswith(LS_STATUS_PREFIX):
            return line[len(LS_STATUS_PREFIX):].strip()
    return None


def ls_clip(text, n=40):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


def ls_audit(text, commits):
    """纯判定。`commits` 是 [(短 sha, 提交标题)]，可注入，供单测喂假历史。"""
    broken = []
    for e in ls_split_entries(text.splitlines()):
        hdr = e["header"]
        if not LS_ENTRY_RE.match(hdr):
            continue                      # 10.1 / 22.2 / 22.3 这类小节，不参与对账
        ids = LS_ID_RE.findall(hdr)
        if not ids:
            continue
        gid = ids[0]
        st = ls_status_text(e["body"])

        if st is None:
            broken.append("判据5 破：%s 有条目却没有「| 状态 |」行——状态不写，等于不记账"
                          % gid)
            continue

        hdr_done = any(w in hdr for w in LS_DONE_WORDS)
        st_done = any(w in st for w in LS_DONE_WORDS)

        if hdr_done and not st_done:
            broken.append("判据1 破：%s 标题说做了、状态行说没做（L%d 状态：%s）"
                          % (gid, e["line"], ls_clip(st)))

        if hdr_done and not LS_DATE_RE.search(hdr + " " + st):
            broken.append("判据2 破：%s 说做了，却通篇没写做到哪一天" % gid)

        if not any(w in st for w in LS_STATUS_WORDS):
            broken.append("判据4 破：%s 的状态行不在登记册里（%s）"
                          % (gid, ls_clip(st)))

        # 判据 3 只在「明确判为未做」的条目上跑：状态里同时写了「① 已做、③ 未做」
        # 的（D-24 就是）属部分完成，交给判据 1/2 去看标题，不在这里重复判。
        if ("未做" in st) and not st_done:
            hit = [c for c in commits
                   if re.search(re.escape(gid) + r"(?!\d)", c[1])]
            if hit:
                broken.append(
                    "判据3 破：%s 状态写「未做」，但 git 里有提它的提交（%s）"
                    % (gid, "；".join("%s %s" % (h, ls_clip(s, 30)) for h, s in hit[:3])))
    return broken


def ls_read_commits(root=LS_ROOT):
    """取「改过代码」的提交标题。返回 ([(sha, subject)], 读不出的原因)。

    读不出时返回空列表 + 原因，**不抛错**：由调用方把「判据 3 未看守」说清楚，
    而不是让整条闸崩掉、被读成「有违反」。

    为什么要排除 `docs/`（2026-12-12 补，起因见 DOC-168）：
        判据 3 的语义是「状态说没做，但**代码里**已经有痕迹」。可「登记一条待做」
        本身就是一次提交，提交标题里必然写着这个编号——于是闸把登记读成了实现，
        新登记一条就立刻自证违反（D-87 在 cd50eff 上就是这样红起来的）。
        排除文档目录后，只有动了 `app/`、`scripts/`、`tests/`、`AGENTS.md` 之类
        东西的提交才算证据。

    失效条件（宁可写在注释里也不留给下一个人猜）：
        一条缺陷若**只靠改文档**就修完了（例如改 `AGENTS.md` 的规矩），它不会
        被算作证据，状态写「未做」时不会再红。判断标准从「有没有痕迹」变成了
        「有没有代码痕迹」，纯文档类条目要人自己看。
        另有一条同族的漏判没修：判据 3 匹配**整条标题**，任何在标题里提到编号的
        提交（哪怕只是「顺手提一句」）都算证据。今天靠「别在标题里写未做的编号」
        这个习惯挡着；下次真被咬到，再按「编号打头才算」收一次（与 LS_ENTRY_RE
        同一条直觉）。
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "log", "--format=%h\t%s", "-n", "500",
             "--", ".", ":!docs"],
            capture_output=True, text=True, encoding="utf-8", timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:       # 无 git / 超时
        return [], "调用 git 失败（%s）" % type(exc).__name__
    if out.returncode != 0:
        return [], ("git 退出码 %d：%s"
                    % (out.returncode, ls_clip((out.stderr or "").strip(), 80)))
    rows = [line.split("\t", 1) for line in out.stdout.splitlines() if "\t" in line]
    return [(r[0], r[1]) for r in rows if len(r) == 2], ""


# ---- 第 1 节：docs_index（原 check_docs_index.py 的判据，逻辑未改） --------

def section_docs_index() -> int:
    """索引三方核对。返回 0 一致 / 1 不一致（沿用原脚本的码）。"""
    if not INDEX.exists():
        print(f"!! 索引不存在：{INDEX}")
        return 1
    text = INDEX.read_text(encoding="utf-8")

    m = DI_TITLE.search(text)
    if not m:
        print("!! 找不到 `## docs/（N 篇）` 标题行，无法核对篇数")
        return 1
    declared = int(m.group(1))

    rows, tombs = [], []
    for line in text.splitlines():
        hit = DI_ROW.match(line)
        if not hit:
            continue
        doc_id, fname = hit.group(1), hit.group(2).strip()
        rows.append((doc_id, fname, line))
        # 墓碑只认**状态单元格**，并且那个文件必须真的不在。
        # 为什么要两个条件：正文里引到「不可引用」四个字的行并不少（`DOC-187` 自己那条就在讲
        # 这条规则），按整行扫会把健康行也算成墓碑——一个词就能给缺失文件开后门。
        status = line.strip().strip("|").split("|")[-1].strip()
        if any(k in status for k in TOMBSTONE) and not (DOCS / fname).exists():
            tombs.append(doc_id)

    files = sorted(p.name for p in DOCS.glob("*.md") if p.name != INDEX.name)
    problems = []

    # 篇数只与 docs/ 的真实 md 数比；表格行数降为打印项。
    # 为什么不再要求「篇数 == 行数」：有墓碑时行数必然等于「文件数 + 墓碑数」，
    # 一个数不可能同时等于两者——那就是一条永远红、只能靠人手工凑的判据
    # （`DOC-187` 六.19 记的死规则：补了 `不可引用` 仍红）。改后仍然咬人：
    # 真墓碑要被数进来（第二查），缺文件不带墓碑照样红（下面的存在性检查）。
    if declared != len(files):
        problems.append(f"标题写 {declared} 篇，docs/ 实际 {len(files)} 个 md（不含索引）")
    if len(rows) != len(files) + len(tombs):
        problems.append(f"表格 {len(rows)} 行 ≠ docs {len(files)} 个 md + 墓碑 {len(tombs)} 行")

    ids = [r[0] for r in rows]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        problems.append(f"DOC 编号重复：{sorted(dup)}")

    listed = [r[1] for r in rows]
    for doc_id, fname, _ in rows:
        if doc_id in tombs:
            continue
        if not (DOCS / fname).exists():
            problems.append(f"{doc_id} 指向的文件不存在：{fname}（若不是刻意留的墓碑，就在表里补 `不可引用`）")

    for fname in files:
        n = listed.count(fname)
        if n == 0:
            problems.append(f"{fname} 没进索引")
        elif n > 1:
            problems.append(f"{fname} 在索引里出现 {n} 次")

    print(f"标题 {declared} 篇 / docs {len(files)} 个 md / 表格 {len(rows)} 行"
          f" / 墓碑 {len(tombs)} 行：{', '.join(tombs) or '无'}")
    if problems:
        print(f"!! {len(problems)} 处不一致：")
        for p in problems:
            print("   -", p)
        return 1
    print("一致。")
    return 0


# ---- 第 2 节：doc_refs（原 check_doc_refs.py 的判据，逻辑未改） -------------

def section_doc_refs(root: Path | None = None) -> int:
    """docs 里的 file:line 是否落得住。返回 0 / 2 违反 / 3 未看守。"""
    res = dr_audit(root or ROOT)
    if not res["ok"] and "why" in res:
        print(f"[看守失败] {res['why']}")
        return 3

    st = res["stats"]
    print(f"文档 {st['docs']} 篇 / 仓内路径引用 {st['in_repo']} 处 / 裸名带行号 {st['bare_line']} 处"
          f" / 不在射程 {st['loose']} 处")
    if res["ambiguous"]:
        print(f"[软] 路径或文件名多义 {len(res['ambiguous'])} 处（不判红）")
        for x in res["ambiguous"][:5]:
            print("   ", x)
    if res["bare_missing"]:
        print(f"[软] 裸文件名在仓里找不到 {len(res['bare_missing'])} 处（多半是外部文件）")
        for x in res["bare_missing"][:5]:
            print("   ", x)
    if res["blank"]:
        print(f"[软] 指向空行 {len(res['blank'])} 处（可能是漂移，也可能本就是标题后引用）")
        for x in res["blank"][:5]:
            print("   ", x)
    if res["hard"]:
        print(f"[违反] {len(res['hard'])} 处")
        for x in res["hard"]:
            print("   ", x)
        return 2
    print("一致。文档里引用的文件与行号都还落得住")
    return 0


# ---- 第 3 节：ledger_status（原 check_ledger_status.py 的判据，逻辑未改） ---

def section_ledger_status(as_json: bool = False) -> int:
    """账本三方对账。返回 0 / 2 有违反 / 3 未看守。"""
    if not LS_LEDGER.exists():
        print("未看守：读不到 %s" % LS_LEDGER.name)
        return 3
    text = LS_LEDGER.read_text(encoding="utf-8")
    commits, why = ls_read_commits()
    broken = ls_audit(text, commits)

    if as_json:
        import json
        print(json.dumps({"ok": not broken, "ledger": LS_LEDGER.name,
                          "commits": len(commits), "git_note": why,
                          "broken": broken}, ensure_ascii=False, indent=1))
    else:
        if why:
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
        return 3
    return 0


# ---- 入口 ----------------------------------------------------------------

SECTIONS = (("docs_index", section_docs_index),
            ("doc_refs", section_doc_refs),
            ("ledger_status", section_ledger_status))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="文档域三闸：索引 / 引用 / 账本")
    ap.add_argument("--only", default=",".join(n for n, _ in SECTIONS),
                    help="逗号分隔，只跑其中几节（默认三节全跑）")
    ap.add_argument("--root", default=str(ROOT), help="子项目根（传给 doc_refs）")
    args = ap.parse_args(argv)

    wanted = [x.strip() for x in args.only.split(",") if x.strip()]
    unknown = [x for x in wanted if x not in dict(SECTIONS)]
    if unknown:
        print(f"!! 没有这几节：{unknown}；可选：{[n for n, _ in SECTIONS]}")
        return 2

    codes = {}
    for name, fn in SECTIONS:
        if name not in wanted:
            continue
        print(f"[{name}]")
        if name == "doc_refs":
            codes[name] = fn(Path(args.root))
        else:
            codes[name] = fn()

    bad = [n for n, c in codes.items() if c == 3]
    red = [n for n, c in codes.items() if c not in (0, 3)]
    print(f"三节合计：{len(codes)} 节跑了 / {len(red)} 节红 / {len(bad)} 节未看守")
    if bad:
        print(f"!! 未看守：{', '.join(bad)}")
        return 3
    if red:
        print(f"!! 有违反：{', '.join(red)}")
        return 2
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 1.2 s，
# 留约 50 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "文档规范",
    "judges": [
        "doc:docs_index",
        "doc:doc_refs",
        "doc:ledger_status",
    ],
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "docs/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_doc_refs.AuditTest.test_out_of_range_is_red",
}
