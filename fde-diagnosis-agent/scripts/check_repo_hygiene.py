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

反证
----
`prove_gates.py` 的 `hygiene_secret_in_tree`：往一个被跟踪的 py 文件里塞一行假的
`sk-` 密钥，闸必须 exit 2。控制组在副本里没有 `.git`，会返回 3（未看守），
所以那条变异只证判据 2（纯文件扫描），判据 1 由 `tests/test_repo_hygiene.py` 喂假
`git ls-files` 输出验。

退出码
------
0 干净 / 2 有违反 / 3 拿不到 `git ls-files`（没看守）

用法
----
    python scripts/check_repo_hygiene.py
"""

from __future__ import annotations

import argparse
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
    """返回 {ok, hard, soft, files, partial}。

    `partial` 非空表示拿不到 `git ls-files`：此时判据 1（哪些文件被跟踪）与
    判据 4 的语义失效，改用工作区里的全部文件跑判据 2/3。这样副本（没有 .git）
    仍然能被证明"看见假密钥会红"，而不是一律停在「未看守」。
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
    return {"ok": not hard, "hard": hard, "soft": big_soft, "files": len(files),
            "partial": partial}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="作品仓库卫生：密钥 / 大文件 / gitignore")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]),
                    help="仓库根（默认脚本上两级，即 06_GitHub作品仓库）")
    args = ap.parse_args(argv)

    res = hygiene(Path(args.root))
    if res["partial"]:
        print(f"[未看守] {res['partial']}")

    print(f"扫描文件 {res['files']} 个")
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
    print("干净。没有密钥文件、没有密钥样式、没有超限大文件、.gitignore 该挡的都挡了")
    return 0


if __name__ == "__main__":
    sys.exit(main())
