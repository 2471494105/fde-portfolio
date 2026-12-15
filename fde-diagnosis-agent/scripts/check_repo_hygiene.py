#!/usr/bin/env python
"""仓库卫生闸：作品仓库被陌生人 clone 之前，先自己查一遍"有没有不该在里面的东西"。

为什么需要它
-----------
这个仓库是给招聘方看的作品集，第一批读者不是自己人：他们会 clone、会翻 git 历史、
会看有没有把 key 提交上去。而在此之前全部 50 道闸查的都是"内部一致"（数字对不对、
索引齐不齐、轴有没有漏），没有一道管"仓库里有没有钥匙、有没有 8 MB 的视频"。
2026-12-02 复盘时发现这一整类从没查过，这条闸就是补这一类里最便宜的三项。

判据
----
1. `git ls-files` 里出现密钥类文件名（`.env`、`*.pem`、`*.key`、`id_rsa*`、`*.p12`）
   → 红。这类文件不该进版本库，哪怕内容是假的：读者分不清。
2. 被跟踪的文本文件里出现密钥样式（OpenAI 风格 `sk-…`、AWS `AKIA…`、GitHub `ghp_…`、
   PEM 私钥头、`Bearer <长串>`）→ 红，除非在 `SECRET_ALLOW` 里登记了理由。
3. 被跟踪的单文件超过 `BIG_HARD`（5 MB）→ 红；超过 `BIG_SOFT`（2 MB）→ 只计数。
4. `.gitignore` 缺 `venv/`、`__pycache__/`、`.env`、`*.pyc` 任一项 → 红。
5. `app/graph/` 下的 py 文件里出现数据库动作（import 驱动 / 调用 `.execute`）→ 红。
   一个都没扫到 → `未看守`（exit 3），因为路径标记失效会让这条判据永远绿。

判据 1–4 是"仓库里有没有不该有的东西"（发布前卫生）；判据 5 是"某一层有没有
绕过下一层"（结构约束）。语义不同，但机制同源（扫被跟踪文件、exit 2、单测即反证），
所以同居一道闸——不为它单开脚本，也不再往数据面判据里塞第十五个节。

阈值依据（改动前先读）
----------------------
- `BIG_SOFT = 2 MB`：依据是"clone 一次要多久"。作品仓库的合理体积是几十 MB；单个 2 MB
  的文件已经在几百 KB 的报告/图片之上了，值得看一眼。
- `BIG_HARD = 5 MB`：GitHub 单文件硬上限是 100 MB，但过了 5 MB 就已经不适合进 git——
  改一次就是一次全量副本，历史里再也删不掉。失效条件：真需要放大文件（录屏、wheels）
  时，应当走 Release 附件或 git-lfs，而不是把这条阈值抬高。

已知局限
--------
- 只查"样式"，不查"熵"：一个高熵但不长成 `sk-…` 样子的密钥查不到。
- 只看**当前提交树**（`git ls-files`），不看历史。历史上提交过又删掉的 key 仍然在
  `git log` 里——那要 `git filter-repo` 才算处理，这条闸不会替你报警。
- `Bearer` 判据会把文档里的示例请求也算进去（`Bearer eyJ…`），这类要进 ALLOW 并写理由。
- 不查依赖漏洞（CVE）、不查 CI 权限，那是另一类闸。
- 判据 5 只查 `app/graph/`，不查 `app/entry/`（`feishu/dedupe.py` 直连自己的去重表是
  设计内的）与 `app/tools/`（那本来就是取数层，写表名是它的职责）。也不查
  `from app.ds import …` 这类间接依赖——本轮只钉"直连驱动"这一条最硬的。

反证
----
`prove_gates.py` 的 `hygiene_secret_in_tree`：往一个被跟踪的 py 文件里塞一行假的
`sk-` 密钥，闸必须 exit 2。控制组在副本里没有 `.git`，会返回 3（未看守），
所以那条变异只证判据 2（纯文件扫描），判据 1 由 `tests/test_repo_hygiene.py` 喂假
`git ls-files` 输出验。

判据 5 不进 `prove_gates`（那里没有"造一个违规的 app/graph 文件"这种变异位），
反证放在单测里：真 `cursor.execute`、`import psycopg`、干净文件、SQL 只出现在字符串里，
四条钉住它的两个方向。

退出码
------
0 干净 / 2 有违反 / 3 拿不到 `git ls-files`（没看守）

用法
----
    python scripts/check_repo_hygiene.py
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

BIG_SOFT = 2 * 1024 * 1024
BIG_HARD = 5 * 1024 * 1024

KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")


def is_secret_name(rel: str) -> bool:
    """按"文件名本身"判，不要求它长在某个目录下：`deploy/prod.env` 同样是密钥文件。"""
    base = rel.rsplit("/", 1)[-1]
    if base in (".env", ".env.example"):
        return base == ".env"
    if base.endswith(".env"):
        return True
    if base.startswith("id_rsa"):
        return True
    return base.lower().endswith(KEY_SUFFIXES)

SECRET_BODIES = {
    "openai_sk": re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    "aws_akia": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github_ghp": re.compile(r"\bghp_[A-Za-z0-9]{30,}"),
    "pem_private": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "bearer": re.compile(r"\bBearer\s+[A-Za-z0-9._-]{30,}"),
}

# (路径, 判据名) -> 理由。登记门槛：这段文字在讲"这是钥匙的样式"而不是真的钥匙。
SECRET_ALLOW: dict[tuple[str, str], str] = {}

TEXT_SUFFIXES = {".py", ".ps1", ".psm1", ".yml", ".yaml", ".json", ".md", ".txt", ".sql",
                 ".toml", ".cfg", ".ini", ".sh", ".bat", ".cmd", ".html", ".js", ".ts"}

GITIGNORE_REQUIRED = ("venv/", "__pycache__/", ".env", "*.pyc")

# ---- 判据 5：图层不许直连数据库 ----
#
# 为什么用 AST 不用关键词：`app/graph/` 现存的 "psycopg" 四处全在注释里
# （build.py:188、persistence.py:19/28/29）。裸词匹配会当场造四条假红，
# 这正是「自检脚本的三类假闸」第一条的病灶（子串命中不是断言）。
#
# `LAYER_MARK` 用路径片段而不是完整前缀：闸的 root 可能是仓库根，也可能是
# prove_gates 的副本根。写死 "fde-diagnosis-agent/app/graph/" 会让副本里的判据
# 永远绿，而且看不出来——所以 `scan_layer_boundary` 还要回报扫到了几个文件。
LAYER_MARK = "/app/graph/"
DB_MODULES = ("psycopg", "psycopg2", "sqlite3", "pymysql", "pymongo")
EXEC_ATTRS = ("execute", "executemany")


def layer_files(files: list[str]) -> list[str]:
    """落在受管层里的 py 文件（正斜杠相对路径）。"""
    return [f for f in files if f.endswith(".py") and LAYER_MARK in ("/" + f)]


def scan_layer_boundary(root: Path, files: list[str]) -> tuple[list[str], int]:
    """返回 (违规列表, 扫到的文件数)。

    第二个值不是装饰：只报「0 违规」、不报「扫了多少」，等于一条永远绿的判据
    （见「假绿灯：指标说 0 时先自证」）。`hygiene()` 见到 0 会降级成「未看守」。
    """
    targets = layer_files(files)
    hits: list[str] = []
    for rel in targets:
        p = root / rel
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            hits.append(f"{rel} 读不到，无法判定层边界：{exc}")
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError as exc:
            # 解析不了就不能说这一层干净：跳过等于放行
            hits.append(f"{rel} 解析失败，无法判定层边界：{exc}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in DB_MODULES:
                        hits.append(f"{rel}:{node.lineno} 直接 import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                if mod in DB_MODULES:
                    hits.append(f"{rel}:{node.lineno} from {node.module} import …")
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr in EXEC_ATTRS:
                    hits.append(f"{rel}:{node.lineno} 调用了 .{func.attr}()")
    return hits, len(targets)


def git_files(root: Path) -> list[str]:
    """当前提交树里的文件（相对仓根，正斜杠）。拿不到就抛 RuntimeError。"""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git 跑不起来：{exc}") from exc
    if out.returncode != 0:
        raise RuntimeError(f"git ls-files 退出码 {out.returncode}：{out.stderr.strip()[:200]}")
    return [x for x in out.stdout.splitlines() if x.strip()]


def scan_names(files: list[str]) -> list[str]:
    return [f for f in files if is_secret_name(f)]


def scan_bodies(root: Path, files: list[str]) -> list[str]:
    hits = []
    for rel in files:
        p = root / rel
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            for name, pat in SECRET_BODIES.items():
                if pat.search(line):
                    if (rel, name) in SECRET_ALLOW:
                        continue
                    hits.append(f"{rel}:{line_no} 命中密钥样式 {name}")
    return hits


def scan_big(root: Path, files: list[str], *, hard_ok: bool = True) -> tuple[list[str], list[str]]:
    """`hard_ok` 只在"文件确实被跟踪"时给 True。

    没有 git 时（副本 / 裸目录）工作区里的大文件可能根本没提交过——把它判红等于
    骂一个不存在的错。那时降级成软提醒，只说"偏大"，不说"被跟踪"。
    """
    hard, soft = [], []
    for rel in files:
        p = root / rel
        if not p.is_file():
            continue
        size = p.stat().st_size
        mb = size / (1024 * 1024)
        if size > BIG_HARD and hard_ok:
            hard.append(f"{rel} 被跟踪且 {mb:.1f} MB（上限 {BIG_HARD // (1024 * 1024)} MB）")
        elif size > BIG_SOFT:
            soft.append(f"{rel} {mb:.1f} MB（超过 {BIG_SOFT // (1024 * 1024)} MB 的观察线）")
    return hard, soft


def scan_gitignore(root: Path) -> list[str]:
    p = root / ".gitignore"
    if not p.is_file():
        return ["仓根没有 .gitignore"]
    text = p.read_text(encoding="utf-8", errors="replace")
    lines = {x.strip().lstrip("/") for x in text.splitlines()}
    missing = [x for x in GITIGNORE_REQUIRED if x not in lines]
    return [f".gitignore 缺 {x}" for x in missing]


def walk_files(root: Path) -> list[str]:
    """没有 git 时的退路：只看工作区，跳过版本库与虚拟环境。"""
    skip = {".git", "venv", "__pycache__", ".pytest_cache", "node_modules", "chroma_db"}
    out = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part in skip for part in rel.parts):
            continue
        out.append(rel.as_posix())
    return out


def hygiene(root: Path, files: list[str] | None = None) -> dict:
    """返回 {ok, hard, soft, files, layer_files, partial}。

    `partial` 非空表示闸没看全，有两种来源：
    - 拿不到 `git ls-files`：判据 1（哪些文件被跟踪）与判据 4 的语义失效，
      改用工作区里的全部文件跑判据 2/3。这样副本（没有 .git）仍然能被证明
      "看见假密钥会红"，而不是一律停在「未看守」。
    - 判据 5 的路径标记一个文件都没命中：它在副本或重构后的目录上会永远绿，
      所以同样降级成「未看守」，而不是报干净。
    """
    root = root.resolve()
    partial = ""
    if files is None:
        try:
            files = git_files(root)
        except RuntimeError as exc:
            files = walk_files(root)
            partial = f"{exc}（改为只看工作区：判据 1/2 的'被跟踪'语义停用）"

    hard = []
    if not partial:
        hard += [f"密钥类文件被跟踪：{f}" for f in scan_names(files)]
    hard += scan_bodies(root, files)
    big_hard, big_soft = scan_big(root, files, hard_ok=not partial)
    hard += big_hard
    hard += scan_gitignore(root)
    layer_hits, layer_scanned = scan_layer_boundary(root, files)
    hard += layer_hits
    if layer_scanned == 0:
        # 判据 5 自己没跑起来，不能算通过
        partial = partial or (f"分层判据在 {LAYER_MARK} 下没扫到任何 .py，"
                              f"路径标记可能失效（这一条没跑）")
    return {"ok": not hard, "hard": hard, "soft": big_soft, "files": len(files),
            "layer_files": layer_scanned, "partial": partial}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="作品仓库卫生：密钥 / 大文件 / gitignore")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]),
                    help="仓库根（默认脚本上两级，即 06_GitHub作品仓库）")
    args = ap.parse_args(argv)

    res = hygiene(Path(args.root))
    if res["partial"]:
        print(f"[未看守] {res['partial']}")

    print(f"扫描文件 {res['files']} 个（分层判据覆盖 {res['layer_files']} 个 app/graph/*.py）")
    if res["soft"]:
        print(f"[软] 偏大的文件 {len(res['soft'])} 个（不判红，只是提醒）")
        for x in res["soft"][:5]:
            print("   ", x)
    if res["hard"]:
        print(f"[违反] {len(res['hard'])} 处")
        for x in res["hard"]:
            print("   ", x)
        return 2
    if res["partial"]:
        # 工作区扫干净了，但没查"哪些文件真的被跟踪"——那正是最容易出事的那一条
        print("工作区没看出问题，但拿不到 git ls-files：判据 1 没跑，不算通过")
        return 3
    print("干净。没有密钥文件、没有密钥样式、没有超限大文件、.gitignore 该挡的都挡了、"
          "app/graph/ 没有直连数据库")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 1.6 s，
# 留约 38 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "仓库卫生",
    "judges": "repo:hygiene",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": ".",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_repo_hygiene.HygieneTest.test_tracked_env_file_is_red",
}
