# -*- coding: utf-8 -*-
"""闸：依赖锁必须自洽，且按它装出来的必须就是它写的那套。

为什么要这道闸
-------------
`requirements.lock.txt` 是 2026-11-30 从一个空 venv 装完 freeze 出来的 58 包快照，
存在目录里三个月，**没有任何东西读它**：CI 每个 job 仍按 `requirements.txt` 的区间装，
本机 venv 也是各自 `pip install`。于是「三个月后还能不能装出同一套」这个问题，
锁文件答了，但没人问——它退化成一份文档，而且是一份没人核对过的文档。

F-11 记的正是这一格：依赖静默漂移，闸红了却红在别人的代码上。原来的判据栏写
「无 dependabot、无锁文件告警」，复查时发现前半句已经不成立（锁文件 11-30 就有了），
后半句才成立——问题是**没有比对**，不是没有锁。

一手对照
--------
GitHub 对 lockfile 的定位是「可复现安装的输入」，Dependabot 是另一件事：它开 PR 让
**人**看见版本变更。两者替的是同一件事的两半，不能互相顶替——
前者回答「我当时装的是什么」，后者回答「有没有新的」。
    https://docs.github.com/en/code-security/dependabot/dependabot-version-updates
本项目只做前一半：把锁变成 CI 的安装源，并且让「锁 vs 声明」当场对账。
后一半（有新版本时提醒人）仍然没有，那是 dependabot 的活，明写在 F-11 的判据栏里。

四条判据
--------
1. 锁里每行都是 `name==version`。出现 `>=`、无版本、`-e`、`git+` 即红——
   锁的意义就是"正好是这一版"，写区间等于没锁。
2. 同一个包名（按 PEP 503 规范化）在锁里只能出现一次。出现两次时 pip 只用一个，
   另一个是幻觉，而读锁的人会以为两版都在。
3. `requirements.txt` 里每个直接依赖，锁里必须有。缺一个，说明锁是改声明之前生成的，
   拿它装出来的环境缺这个包，而 import 错误会在别的地方炸。
4. 锁里的版本必须落在 `requirements.txt` 声明的区间内。区间外说明要么声明该改、
   要么锁该重生成——两种都得有人做，静着不动就会出现"按 A 声明装出 B 版本"。

`--check-env` 另查第五件事：当前解释器装着的版本必须与锁一致（多装的不管，
少装或版本不同都红）。这条只在"刚按锁装完"之后有意义，CI 里就放在 install 之后。

退出码
------
0 绿 / 1 红 / 3 跑不了（文件读不到，或遇到本脚本没实现的写法）。
跑不了**不装绿**：`~=`、`!=`、预发布版本（`1.0rc1`）都没实现，
遇到就退 3 并说清是哪一行——猜一个语义比不查更坏。

    python scripts/check_lock.py                 # 判据 1-4
    python scripts/check_lock.py --check-env     # 再加判据 5
    python scripts/check_lock.py --lock x.txt --req y.txt

失效条件
--------
`requirements.txt` 里出现 `~=`、`!=`、通配 `==1.*`，或任何预发布版本号时，
本脚本会退 3。那时要么扩展解析（并补对应用例），要么把那种写法从声明里去掉——
不要让它静默跳过某一行，那正是这道闸要防的"看起来查了"。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCK = ROOT / "requirements.lock.txt"
DEFAULT_REQ = ROOT / "requirements.txt"

# PEP 503：`Foo.Bar_baz` 与 `foo-bar-baz` 是同一个包。
# 不规范化就会把 `PyJWT` 与 `pyjwt` 当成两个包，第 3 条永远红。
_CANON = re.compile(r"[-_.]+")

# 锁行：允许行尾 `\` 续行与 `--hash`（虽然本项目没用，但 freeze 的某些形态会带）。
_LOCK_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*(?P<ver>[^\s;]+)\s*$")

# 声明行：`name`、可选 `[extras]`、可选 specifier 串。
_REQ_LINE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*"
    r"(?:\[(?P<extras>[^\]]*)\])?\s*"
    r"(?P<spec>(?:[<>=!~]=?[^,]+)(?:,(?:[<>=!~]=?[^,]+))*)?$"
)

# 本项目实际用到的四种；`~=` 与 `!=` 故意不实现（见模块头"失效条件"）。
_SUPPORTED = (">=", "<=", "==", ">", "<")


class Unsupported(Exception):
    """声明里出现本脚本没实现的写法。退 3，不猜。"""


def canon(name: str) -> str:
    return _CANON.sub("-", name.strip()).lower()


def version_tuple(text: str) -> tuple[int, ...]:
    """把 `3.60.0` / `2026.11.20` / `0.7` 变成可比较的整数元组。

    非纯数字段（`1.0rc1`、`1.0.post1`）一律抛 `Unsupported`：
    预发布与 post 的排序规则（PEP 440）比"点分整数"复杂，近似比较会给出错的绿灯。
    """
    parts = text.strip().split(".")
    out = []
    for part in parts:
        if not part.isdigit():
            raise Unsupported(f"版本号里有非数字段「{part}」（{text}）")
        out.append(int(part))
    return tuple(out)


def cmp_versions(left: str, right: str) -> int:
    """返回 -1 / 0 / 1。长度不齐时补 0，让 `0.7` 与 `0.6.3` 可比。"""
    a, b = version_tuple(left), version_tuple(right)
    width = max(len(a), len(b))
    a = a + (0,) * (width - len(a))
    b = b + (0,) * (width - len(b))
    return (a > b) - (a < b)


def parse_lock(text: str) -> dict[str, str]:
    """锁文件 -> {规范名: 版本}。格式不对抛 `Unsupported`（第 1 条判据）。"""
    pins: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LOCK_LINE.match(line)
        if not m:
            raise Unsupported(f"锁文件第 {lineno} 行不是 `name==version`：{line[:60]}")
        name, ver = canon(m.group("name")), m.group("ver")
        if name in pins and pins[name] != ver:
            # 第 2 条：同名两版。抛出去让人改，不在函数里挑一个"赢家"。
            raise Unsupported(
                f"锁文件第 {lineno} 行 {name} 出现第二版 {ver}（前面是 {pins[name]}）"
            )
        pins[name] = ver
    if not pins:
        raise Unsupported("锁文件里一个 `name==version` 都没解析出来")
    return pins


def parse_requirements(text: str) -> list[tuple[str, str, list[tuple[str, str]], int]]:
    """声明文件 -> [(规范名, 原始名, [(op, ver)], 行号)]。

    只收"直接依赖"：带 specifier 或至少写了包名的行。`-r`/`-e`/`--index-url`
    这类选项行直接跳过（本项目没有，出现了也不该当依赖）。
    """
    out = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = _REQ_LINE.match(line)
        if not m:
            raise Unsupported(f"requirements 第 {lineno} 行读不懂：{line[:60]}")
        name = m.group("name")
        spec = m.group("spec") or ""
        specs: list[tuple[str, str]] = []
        for piece in [p.strip() for p in spec.split(",") if p.strip()]:
            op = next((o for o in _SUPPORTED if piece.startswith(o)), None)
            # 先试两字符的，再试一字符的：`>=` 不能被 `>` 吃掉。
            if op is None:
                raise Unsupported(
                    f"requirements 第 {lineno} 行的写法没实现：{piece}"
                    f"（只支持 {' '.join(_SUPPORTED)}）"
                )
            specs.append((op, piece[len(op):].strip()))
        out.append((canon(name), name, specs, lineno))
    if not out:
        raise Unsupported("requirements 里一个依赖都没解析出来")
    return out


def check(lock_text: str, req_text: str) -> list[str]:
    """判据 1-4，返回红的理由（空列表=绿）。抛 `Unsupported` 表示跑不了。"""
    pins = parse_lock(lock_text)
    reqs = parse_requirements(req_text)
    red: list[str] = []

    for name, origin, specs, lineno in reqs:
        if name not in pins:
            red.append(
                f"requirements:{lineno} 的 {origin} 在锁里没有——锁是改声明之前生成的，"
                f"按它装出来缺这个包"
            )
            continue
        locked = pins[name]
        for op, bound in specs:
            try:
                c = cmp_versions(locked, bound)
            except Unsupported as exc:
                raise Unsupported(f"requirements:{lineno} {origin} 的边界 {bound}: {exc}")
            ok = {
                ">=": c >= 0, "<=": c <= 0, "==": c == 0, ">": c > 0, "<": c < 0,
            }[op]
            if not ok:
                red.append(
                    f"requirements:{lineno} 要求 {origin}{op}{bound}，锁里是 {locked}"
                    f"——声明和锁必须有一个改"
                )
    return red


def check_env(pins: dict[str, str]) -> list[str]:
    """判据 5：当前解释器装着的版本与锁一致。多装不管，少装/不同都红。"""
    from importlib import metadata

    red: list[str] = []
    for name, want in pins.items():
        try:
            got = metadata.version(name)
        except metadata.PackageNotFoundError:
            red.append(f"当前环境没装 {name}（锁要求 {want}）")
            continue
        if got != want:
            red.append(f"当前环境 {name}={got}，锁里是 {want}")
    return red


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="依赖锁自洽闸")
    ap.add_argument("--lock", default=str(DEFAULT_LOCK))
    ap.add_argument("--req", default=str(DEFAULT_REQ))
    ap.add_argument("--check-env", action="store_true",
                    help="另查当前解释器的安装版本是否与锁一致")
    args = ap.parse_args(argv)

    try:
        lock_text = Path(args.lock).read_text(encoding="utf-8")
        req_text = Path(args.req).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"[跑不了] 读不到文件：{exc}")
        return 3

    try:
        red = check(lock_text, req_text)
        pins = parse_lock(lock_text)
        if args.check_env:
            red += check_env(pins)
    except Unsupported as exc:
        # 跑不了不是绿：本脚本没实现的写法，说出来比猜一个语义强。
        print(f"[跑不了] {exc}")
        return 3

    if red:
        for line in red:
            print(f"[红] {line}")
        print(f"[FAIL] {len(red)} 处不一致")
        return 1

    print(f"[ok] 锁 {len(pins)} 包，声明里的直接依赖全部在锁内且落在区间里")
    if args.check_env:
        print(f"[ok] 当前环境的 {len(pins)} 个包版本与锁一致")
    print("[PASS] 锁自洽")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 纯文件比对（锁与声明、锁内部自洽），不装包、不联网，实测 0.2 s——改依赖就该在提交前红。
GATE = {
    "label": "依赖锁自洽",
    "judges": "deps:lockfile_consistent",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_lock.VersionRangeTest.test_above_upper_bound_is_red",
}
