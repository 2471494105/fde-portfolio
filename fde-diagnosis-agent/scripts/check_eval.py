"""D1 评测内核与轴：十一道闸的聚合入口。

十一节（保持原脚本名与顺序）：
     1. axis_boundary
     2. axis_completeness
     3. dual_rulers
     4. state_fields
     5. graph_topology
     6. render_contract
     7. summary
     8. criterion_bindings
     9. criteria_mutants
    10. ctx
    11. idempotency

用法：
    python -X utf8 scripts/check_eval.py                    # 默认档：九节，秒级到几分钟
    python -X utf8 scripts/check_eval.py --only state_fields
    python -X utf8 scripts/check_eval.py --full             # 谷时档：criteria_mutants 全跑（约 272 s）
    python -X utf8 scripts/check_eval.py --with-model       # 谷时档：加 ctx / idempotency（要库 + 模型）
    python -X utf8 scripts/check_eval.py --only criteria_mutants -- --only group

为什么有三档：
    `ctx` 是两跑协议（首跑必无上一进程的 thread，按「跳过≠通过」必退 1），
    `idempotency` 要 mock_qms:8010 + 模型密钥 + 两次全量，`criteria_mutants` 全跑 272 s。
    把它们放进默认档，等于让「一键跑全」默认必红且花钱——红就没有信息量了。
    默认档的口径是「每个 push 都愿意跑一遍」。

`--only` 之后的其余参数原样透传给该节；节自带的同名 `--only`
（`criteria_mutants --only group`）必须写在 `--` 之后，否则聚合层当成分节参数。

退出码：
    0  跑到的节全过
    1  有节判定失败（红是最确定的事实，压过其它状态）
    2  有节没测成（脚本崩了 / 连不上库 / 参数不认识）
    3  有节拒跑（本节明确拒绝给结论）

判据逐字搬移，未改一字。唯一的判据级改动写在下面 CODE_MAP 一处：
`criterion_bindings` 的契约是「2 = 判据字面量已失效（红）」，与聚合层的 2（没测成）撞车，
按表映射成 1；改契约会动到它自己的文档与调用方，所以改的是聚合层的读法。
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse  # noqa: F401  节里用，统一头部保持一份
import ast
import importlib.util
import json
import os
import re
import subprocess  # noqa: F401
import sys
import traceback
import uuid
from pathlib import Path
from typing import get_type_hints  # noqa: F401

# 统一 ROOT（十一份原来各写一遍，值完全一致）
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.meta import (FIXTURE_FILES, GRADER_FILES, BEHAVIOR_FILES, SEED_FILES,
                      PROMPT_FILES, PREFLIGHT_RULE_FILES)  # noqa: E402
from data.seed_generate import (BAD_BATCH, CX104_CALIBRATIONS, STATIONS)  # noqa: E402
from eval.trajectories import CRITERION_LITERALS  # noqa: E402
import hashlib  # noqa: E402
import tempfile  # noqa: E402


# ============================================================================
# 节 axis_boundary：轴的分界线：一个文件不许同时算尺子和考卷，登记册必须住在考卷轴上。
# （原 scripts/check_axis_boundary.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 守五件事：
#
#     1. **可比性轴两两无交集**——一个文件只能属于一根「变了就不能横比」的轴；
#     2. 各轴登记的每个文件都必须存在（登记了不存在的文件，那根轴在算空气）；
#     3. **形态级**：全仓模块级常量里，值形如 `{k: {"where": ...}}` 的那种（登记册），
#        所在文件必须登记在 `FIXTURE_FILES`。不许住在 `GRADER_FILES` 的文件里。
#     4. 诊断轴与可比性轴的重叠必须逐项写在 `AXIS_OVERLAP_OK` 里并带理由；
#     5. `AXIS_OVERLAP_OK` 里的项必须真的还落在某个交集里（理由腐烂也红）。
#
# 第 1、4、5 条是 2026-12-04（D-84）加的。原来只比 `GRADER_FILES` 与
# `FIXTURE_FILES` **这一对**，而 `app/meta.py` 已经持六根轴——少比的那几对里，
# 最贵的一对是 code ↔ grader：`eval/run_eval.py` 曾同时装着判据与跑法，
# 谁都能被塞进任一根轴而没人红（D-83 记的就是这件事）。
#
# 第 3 条是 D-27 的正解。它不是查某个特定名字，而是查一类形态：
# 「带 `where` 的来源账本」永远不参与 `judge()`，所以它永远属于考卷。
# 按名字查的话，下一个登记册换个名字就漏了。
#
# 背景（2026-12-02）
#     `CRITERION_LITERALS` 住在 `eval/trajectories.py`，而那个文件在 `GRADER_FILES` 里。
#     种子时间轴平移 → 时点从写死改成现算 → `trajectories.py` 字节变了 →
#     `grader_hash` 从 `26ed54b0407d` 变成 `65ecc66cb5cf`，**判法一个字没改**。
#     于是基线报告被判「尺子不同轴」，而这份登记册正是判据字面量唯一的来源账本。
#     分界线是 `app/meta.py:129` 自己写的：「这个文件参与 judge() 的决策吗」。
#
# 已知局限
#     只认模块级字面量 dict。有人在函数内部拼一个 `{"where": ...}` 的账本，这里看不到。
#     静态分析的能力上限，写清楚，不假装能覆盖。
#     另一个局限：`meta.py` 里的 `GRADER_FILES` / `FIXTURE_FILES` 本身也是模块级常量，
#     但它们的值是 tuple[str]，不是 dict，不会误判。
#
# 退出码
#
#     0  三条都成立
#     2  有违反
#     3  读不到源码——未看守，不等于通过
#
# 用法
#     python -X utf8 scripts/check_axis_boundary.py
#     python -X utf8 scripts/check_axis_boundary.py --verbose
# ============================================================================

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCAN_DIRS_axis_boundary = ("app", "eval")

# 轴表（2026-12-04，D-84）：名字 → (输入文件, 是不是可比性轴)。
#
# 分级只看一件事：**这根轴变了，历史结论还能不能横比**。
#   能   → 可比性轴（code / seed / grader），彼此必须互斥；
#   不能 → 诊断轴（fixture / prompt / rules），允许与可比性轴重叠，但必须登记理由。
#
# 为什么要这张表而不是继续写 `(GRADER_FILES, FIXTURE_FILES)` 两个参数：
# `app/meta.py` 已经持六根轴，而守卫只比其中一对。少比的那几对里最贵的是
# code ↔ grader —— 一个文件同时被登记成「模型看到的东西」和「尺子」时，
# 改它到底该不该废基线，两张报表都说不出。D-83 记的就是这个形态。
AXIS_TABLE = (
    ("code", BEHAVIOR_FILES, True),
    ("seed", SEED_FILES, True),
    ("grader", GRADER_FILES, True),
    ("fixture", FIXTURE_FILES, False),
    ("prompt", PROMPT_FILES, False),
    ("rules", PREFLIGHT_RULE_FILES, False),
)

# 诊断轴与可比性轴的重叠：逐项登记理由。
#
# 为什么不是「一律不许重叠」：`prompts.py` 必须同时在 code 与 prompt 两根轴上。
# `app/meta.py` 的 prompt_hash docstring 写明「prompt_hash 变 ⇒ code_hash 必变」——
# 它是**定位**，不是**豁免**。把它从 code 轴拿出去，才制造「改了 prompt 而指纹说不清」的静默。
#
# 反向约束（不变量5）：表里写了、而实际已无重叠的项同样红 ——
# 理由腐烂和白名单变垃圾桶是同一件事，只是更难发现。
AXIS_OVERLAP_OK = {
    "app/graph/prompts.py":
        "诊断轴 prompt 与可比性轴 code 刻意重叠：prompt 变了模型看到的东西就变，"
        "基线必须作废（meta.py 写明「prompt_hash 变 ⇒ code_hash 必变」）；"
        "prompt_hash 只负责定位「变的是不是提示词」，不构成豁免。",
}

def _registry_constants(tree):
    """模块级常量里，值形如 {k: {"where": ...}} 的 → {常量名: 条目数}。

    `CRITERION_LITERALS` 就是这种形态：每个键的值都带 `"where"` 指向来源。
    这个形态的含义很明确——**账本**，不参与判定，只用来对账。

    不用 `ast.literal_eval` 整个 dict：`CRITERION_LITERALS["0.42"]["at"]` 是
    `_AT_042`，一个变量，`literal_eval` 会抛 ValueError 把整个常量跳过——
    第一版就是这么写的，结果全仓扫到 0 个登记册，闸报「未查」。
    改成逐个 value 看 AST 结构：只要是 dict 字面量且含字符串键 `where` 就算。
    `where` 的值本身是常量还是变量都不影响判定。
    """
    out = {}
    for n in tree.body:
        if not isinstance(n, ast.Assign) or len(n.targets) != 1:
            continue
        if not isinstance(n.targets[0], ast.Name):
            continue
        val = n.value
        if not isinstance(val, ast.Dict) or not val.keys:
            continue
        if not all(_is_where_dict(v) for v in val.values):
            continue
        out[n.targets[0].id] = len(val.keys)
    return out

def _is_where_dict(node):
    """这个表达式是不是 `{"where": ...}` 形状的 dict 字面量。"""
    if not isinstance(node, ast.Dict):
        return False
    return any(
        isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value == "where"
        for k in node.keys
        if k is not None
    )

def find_registries():
    """全仓扫描，返回 [(相对路径, 常量名, 条目数)]。"""
    found = []
    for d in SCAN_DIRS_axis_boundary:
        for p in sorted((ROOT / d).rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                continue
            for name, n in _registry_constants(tree).items():
                found.append((rel, name, n))
    return found

def check_axis_boundary(grader_files, fixture_files, registries, root=None,
                        axes=None, overlap_ok=None):
    """纯判定：返回 (broken, unchecked)。

    `root` 可注入，供单测指向临时目录；默认用仓库根。

    `axes` 不给时退化成 2026-12-02 的老口径：只比 grader 与 fixture 这一对，
    且**两者都当可比性轴看**（重叠即红）。旧调用方与旧单测靠这个默认值不变。
    给了 `axes`（形如 `AXIS_TABLE`）就按全轴判：可比性轴两两互斥、
    诊断轴与可比性轴的重叠须在 `overlap_ok` 里登记理由。
    """
    root = root or ROOT
    broken, unchecked = [], []

    if axes is None:
        axes = (("grader", grader_files, True), ("fixture", fixture_files, True))
        overlap_ok = {}
    elif overlap_ok is None:
        overlap_ok = AXIS_OVERLAP_OK

    axis_files = {name: set(files) for name, files, _ in axes}
    comparable = [name for name, _, is_cmp in axes if is_cmp]

    # 1) 可比性轴两两不许重叠。
    #    为什么只在可比性轴之间判：两根轴都声称「变了就不能横比」时，
    #    同一个文件属于两边，等于让一次改动同时废掉两份结论，却说不清废的是哪一份。
    for i, a in enumerate(comparable):
        for b in comparable[i + 1:]:
            shared = axis_files[a] & axis_files[b]
            if shared:
                broken.append(
                    "不变量1 破：%r 同时属于可比性轴 %s 与 %s——哪个轴变了都说不清"
                    % (sorted(shared), a, b)
                )

    # 2) 登记的文件必须存在。
    for rel in sorted(set().union(*axis_files.values()) if axis_files else set()):
        if not (root / rel).exists():
            broken.append("不变量2 破：轴里登记了不存在的文件 %r" % (rel,))
    if not any(axis_files.get(n) for n in comparable):
        unchecked.append("未查：%s 全为空，可比性轴在算空气"
                         % ("/".join(comparable) or "可比性轴"))

    # 3) 登记册必须住在考卷轴（D-27 的正解，形态级判定）。
    g = axis_files.get("grader", set())
    f = axis_files.get("fixture", set())
    for rel, name, n in registries:
        if rel in g:
            broken.append(
                "不变量3 破：%s 里的 %s（%d 条带 where 的来源账本）住在尺子轴上——"
                "它不参与 judge()，改它不该动 grader_hash（D-27 的形态）"
                % (rel, name, n)
            )
        elif rel not in f:
            broken.append(
                "不变量3 破：%s 里的 %s（%d 条）哪根轴都没登记——"
                "改它则两根轴都不动，等于改了账本没人知道"
                % (rel, name, n)
            )

    # 4) 诊断轴与可比性轴的重叠，必须逐项写理由（D-84）。
    #    为什么允许重叠：诊断轴的定义就是「不废基线，只提供定位」。
    #    它跟可比性轴共享文件是设计内的（prompt_hash 就是这么用的），
    #    但「设计内」必须有人写下来，否则下一个人会把重叠当成漏登记。
    seen_overlap = set()
    for name, _files, is_cmp in axes:
        if is_cmp:
            continue
        for c in comparable:
            for rel in sorted(axis_files[name] & axis_files[c]):
                seen_overlap.add(rel)
                if rel not in overlap_ok:
                    broken.append(
                        "不变量4 破：%r 同时属于可比性轴 %s 与诊断轴 %s，"
                        "却没在 AXIS_OVERLAP_OK 里写理由——"
                        "诊断轴可以重叠，前提是有人说明白它不是豁免"
                        % (rel, c, name)
                    )

    # 5) 登记过的重叠必须真的还在。
    for rel in sorted(set(overlap_ok) - seen_overlap):
        broken.append(
            "不变量5 破：AXIS_OVERLAP_OK 登记了 %r，而它已不落在任何"
            "「可比性轴 × 诊断轴」交集里——理由腐烂比没理由更坏" % (rel,)
        )

    if not registries:
        unchecked.append(
            "未查：全仓没扫到任何 {k: {'where': ...}} 形态的登记册——"
            "要么真没有，要么扫描口径坏了，两种都不该当作「通过」"
        )

    return broken, unchecked

def main_axis_boundary(argv):
    verbose = "--verbose" in argv
    if not (ROOT / "app" / "meta.py").exists():
        print("未看守：读不到 app/meta.py")
        return 3

    registries = find_registries()
    broken, unchecked = check_axis_boundary(GRADER_FILES, FIXTURE_FILES, registries,
                                            axes=AXIS_TABLE)

    if broken:
        print("不一致：")
        for p in broken:
            print("  - " + p)
    if unchecked:
        print("未查（不等于通过）：")
        for p in unchecked:
            print("  - " + p)
    if broken:
        return 2
    if unchecked:
        return 3

    if verbose:
        for name, files, is_cmp in AXIS_TABLE:
            print("%s轴（%d）：%s"
                  % (name + ("（可比性）" if is_cmp else "（诊断）"),
                     len(files), ", ".join(files)))
        for rel, name, n in registries:
            print("登记册：%s 的 %s（%d 条）→ 在考卷轴" % (rel, name, n))
        for rel, why in sorted(AXIS_OVERLAP_OK.items()):
            print("已登记重叠：%s" % rel)

    print("一致。可比性轴两两无重叠，诊断轴重叠均已登记，登记册都在考卷轴上。")
    return 0


# ============================================================================
# 节 axis_completeness：评测链上每个文件都得有归属：四根轴之外不许有「谁都看不见」的文件。
# （原 scripts/check_axis_completeness.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么需要它（D-4）
# ------------------
# 四根轴各自覆盖一部分文件，但**没有任何一关在看「轴本身漏没漏」**。
# D-4 就是这么漏的：`mock_qms/server.py` 决定 W3 的建单判决（幂等键含不含日期、
# 去重 WHERE 的状态黑名单、返回体 `code` 那套 200+业务码陷阱），而它不在 `app/`
# 下，历次「把工具层登记干净」的讨论都不会想到它。改它，四个指纹一格不动，
# 报告继续声称「与旧基线可比」。
#
# 同一形状更荒唐的一例是 `app/ds/__init__.py`：七个数据源文件早就在行为轴里了，
# 唯独**决定「选哪个源」的开关**在轴外——分支不记账、叶子记账。
#
# 判据（四条，任一不成立即红）
# ----------------------------
# 1. 闭包里每个 `.py` 必须有归属：四轴之一，或 `OFF_AXIS` 白名单（带理由）。
# 2. `OFF_AXIS` 每项必须写明理由——白名单不许空着进。
# 3. `OFF_AXIS` 每项必须**真的在**闭包里。否则它挡住的是一条永远走不到的路，
#    白名单就成了垃圾桶：以后任何人往里塞东西都不会有人再看它一眼。
# 4. 轴上登记的每个文件必须存在。文件不存在时 `meta._bytes_of` 会退化成
#    「对文件名取 hash」，那根轴就在算一个字符串，而没有任何提示。
#
# 另外打一段**不判红**的可见输出：「轴内但已不在闭包里」的文件。
# 为什么不能判红：`BEHAVIOR_FILES` 合法地覆盖了评测链以外的东西——
# `app/ds/mapping.py`、`incremental.py`、`delete_sync.py` 是被装载脚本用的，
# `run_eval` 根本不 import 它们。它们该在轴里，但不在这个闭包里。
# 把这条判红，等于逼人把它们从轴里删掉，正好反向。
#
# 已知局限（写出来，不假装覆盖）
# ------------------------------
# - **闭包只有两个根**：`eval/run_eval.py` 与 `mock_qms/server.py`。Web 生产链
#   （`app/web/server.py`）与飞书入口不在里面——它们改了同样会改「客户看到的
#   结论」，但由 `git_commit` + 部署记录兜，不由这几根轴兜。刻意如此：把线上
#   那条链塞进 `code_hash`，会让「改一句飞书渲染」作废评测基线，两种口径就混了。
# - **看不见动态 import**。`importlib` / `__import__(变量)` 一律追不到。
#   `mock_qms/server.py` 里的 `__import__("json")` 是 stdlib，无害；形状一样，
#   哪天有人动态加载项目内模块，这道闸会安静地放过它。
# - **只按 import 关系算**。`eval/reference.py` 这种「被 import 但不产 verdict」
#   的文件靠 `OFF_AXIS` 的理由声明，不靠代码证明——理由写错，闸不会红。
# - **`app/meta.py` 自己不在任何轴里**（它定义四轴）。所以「改 `_bytes_of` 的
#   归一化规则」这件事，这道闸看不见。
#
# 反证（真跑过，2026-12-02）
# --------------------------
# `scripts/prove_gates.py` 里有三条，都是在临时副本里跑：控制组绿、弄坏后红、红在预期那一条。
# 1. 把 `mock_qms/server.py` 从 `BEHAVIOR_FILES` 删掉 → 不变量1 破，点名它（这就是 D-4 没修的状态）。
# 2. 把白名单里 `app/ds/base.py` 的理由清空 → 不变量2 破。
# 3. 往 `OFF_AXIS` 塞一条 `app/ghost.py` → 不变量3 破。
# 另有一条是它自己在真仓库上的第一次运行：`app/meta.py` 被判为「在链上、却不在任何轴里」——
# **它定义四轴，自己却不属于四轴**，所以进了白名单。
#
# 退出码
#
#     0  四条都成立
#     2  有违反
#     3  读不到源码 / 闭包为空——未看守，不等于通过
#
# 用法
#     python -X utf8 scripts/check_axis_completeness.py
#     python -X utf8 scripts/check_axis_completeness.py --verbose
#     python -X utf8 scripts/check_axis_completeness.py --json
# ============================================================================

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ROOTS = ("eval/run_eval.py", "mock_qms/server.py")

SCAN_DIRS_axis_completeness = ("app", "eval", "mock_qms")

OFF_AXIS = {
    "app/__init__.py":
        "空文件，包标记，没有一行可执行内容。",
    "app/autodiag/__init__.py":
        "只做按需转发（PEP 562，2026-12-14）：把 run_once/RunReport/MAX_PER_RUN 与"
        "四个契约名映射到 contract/runner。它决定的是「包外能不能拿到这些名字」，"
        "改错只会让 import 立刻报错（闸与 CI 当场红），不改任何一条 verdict 的数字。"
        "真正参与判定的 judge.py / contract.py 已登记在 GRADER_FILES。",
    "app/graph/__init__.py":
        "空文件，包标记。",
    "app/ds/base.py":
        "只声明 DataSource 的 Protocol，运行期没有任何一处读它的成员；"
        "真正取数的是 app/ds/pg.py（已在行为轴）。改它不影响任何一次查询的返回。",
    "app/meta.py":
        "它定义四根轴本身。把它塞进自己算的轴里，「调整登记范围」就会伪装成"
        "「代码变了」——两种改动在四轴上长得一样，hash 分不开，只能靠人看 diff。"
        "代价：改 _bytes_of 的归一化规则不会被任何闸点名（已知残余）。",
    "app/trace.py":
        "只写 JSONL（runs/），评测链上一行都不读它。改落盘格式会改轨迹文件的形状，"
        "不改任何一条 verdict；若进行为轴，「调一句落盘注释」就会作废基线。",
    "eval/check_criteria.py":
        "拿夹具重判 claims 的判据，产出的是「判据退化没退化」，不是某条用例的 verdict。"
        "跑它不改 judge()。",
    "eval/check_verdict.py":
        "同上：夹具重判器，不进 judge()。",
    "eval/fixture_scan.py":
        "只提供数词/扫词的纯函数，被 run_eval 用来产报告 meta 里的白送扫描，"
        "不参与任何一条用例的 pass/fail。",
    "eval/reference.py":
        "参考解重判：拿一份已知好答案重判，验的是「判据会不会把好答案判死」，"
        "结果进报告 meta 的漂移信号，不参与正式 verdict。",
    # ---- 2026-12-02（晚）：reset.py 进评测链后，把数据质检这一族也带了进来 ----
    #
    # 链路：run_eval → mock_qms.reset → app.ds.status_policy → app.ds.checks
    #       → app.ds.field_checks。reset 与 status_policy 已登记进行为轴
    #       （它们决定起点和建单去重口径，真的改数字）；这两个不登记，理由如下。
    "app/ds/checks.py":
        "数据质检判据（状态词折法、看板关闭词、契约计数），只决定 preflight 里"
        "「数据健康 ok 不 ok」——不 ok 就拒跑，ok 则任何一条 verdict 都不读它。"
        "改它不会让一份已经跑起来的报告换个数字，只会让报告跑不成。"
        "已知残余：它读的 data/mapping/check_rules.json 不在任何轴里（账本 D-34），"
        "所以「只放宽规则、不放宽代码」会让脏行进库而指纹不动——那时影响的是"
        "agent 查到的值，不是这里的判定。",
    "app/ds/field_checks.py":
        "同上，行级字段判据（0–100、未来时间）。由 data/mapping/field_rules.json"
        "驱动，只进数据健康计数，不改 verdict；同一个已知残余（D-34）。",
}

def module_index(root):
    """模块名 → 相对路径。包标记文件（`__init__.py`）按包名登记。"""
    idx = {}
    for d in SCAN_DIRS_axis_completeness:
        base = root / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            rel = p.relative_to(root).as_posix()
            mod = rel[:-3].replace("/", ".")
            if mod.endswith(".__init__"):
                mod = mod[: -len(".__init__")]
            idx[mod] = rel
    return idx

def deps_of(rel, text, index):
    """这个文件 import 了哪些**项目内**模块。

    相对 import（`from . import x`）按「所在包」解析：对 `app/graph/io.py`
    level=1 指向 `app.graph`，对 `app/graph/__init__.py` 也指向 `app.graph`——
    两者的包是同一个，所以直接用「路径去掉文件名」当基准。

    解析失败的候选（`from app.x import SomeClass` 里的 SomeClass）由 `index`
    过滤掉，不需要在白名单里区分「是模块还是符号」。
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    pkg = rel[:-3].split("/")[:-1]
    cands = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            cands.extend(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                keep = len(pkg) - (n.level - 1)
                base = ".".join(pkg[:keep]) if keep > 0 else ""
                mod = f"{base}.{n.module}" if (base and n.module) else (n.module or base)
            else:
                mod = n.module or ""
            if mod:
                cands.append(mod)
                cands.extend(f"{mod}.{a.name}" for a in n.names if a.name != "*")
    return {c for c in cands if c in index}

def closure(root, roots=ROOTS):
    """从入口出发，找出评测链能走到的全部文件（相对路径）。"""
    index = module_index(root)
    if not index:
        return set()
    seen, stack = set(), []
    for r in roots:
        mod = r[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        if mod not in index:
            raise LookupError(f"入口 {r} 不在模块索引里——闭包起不来")
        stack.append(mod)
    while stack:
        m = stack.pop()
        if m in seen:
            continue
        seen.add(m)
        rel = index[m]
        for d in deps_of(rel, (root / rel).read_text(encoding="utf-8"), index):
            if d not in seen:
                stack.append(d)
    return {index[m] for m in seen}

def axis_table():
    """四根轴 → {相对路径: 轴名}。同一个文件不该落在两根轴里，那由轴分界线闸管。"""
    out = {}
    for name, files in (("行为", BEHAVIOR_FILES), ("尺子", GRADER_FILES),
                        ("考卷", FIXTURE_FILES), ("种子", SEED_FILES)):
        for rel in files:
            out.setdefault(rel, name)
    return out

def audit_axis_completeness(closure_rel, axis, off_axis, root=None):
    """纯判定：返回 (broken, notes)。

    `closure_rel` / `axis` / `off_axis` / `root` 都可注入，供单测指向假集合。
    """
    root = root or ROOT
    broken, notes = [], []

    # 1) 闭包里每个 .py 都要有归属
    orphans = sorted(set(closure_rel) - set(axis) - set(off_axis))
    for rel in orphans:
        broken.append(
            "不变量1 破：%s 在评测链上，却不在任何一根轴里，也不在 OFF_AXIS——"
            "改它，四个指纹一格不动（D-4 的形态）" % rel)

    # 2) 白名单必须写理由
    for rel, why in sorted(off_axis.items()):
        if not (why or "").strip():
            broken.append("不变量2 破：OFF_AXIS 里的 %s 没写理由" % rel)

    # 3) 白名单必须在闭包里
    for rel in sorted(set(off_axis) - set(closure_rel)):
        broken.append(
            "不变量3 破：OFF_AXIS 里的 %s 不在评测链上——"
            "白名单成了垃圾桶，它挡住的是一条永远走不到的路" % rel)

    # 4) 轴上登记的文件必须存在
    for rel in sorted(axis):
        if not (root / rel).exists():
            broken.append(
                "不变量4 破：%s 登记在「%s」轴上，文件却不存在——"
                "那根轴在算一个文件名（_bytes_of 会退化成对路径取 hash）"
                % (rel, axis[rel]))

    # 不判红：轴内但已不在闭包里。轴合法地覆盖评测链以外的东西。
    notes.append("轴内但不在评测闭包里（合法，仅列出）：%s"
                 % ", ".join(sorted(r for r in axis
                                    if r.endswith(".py") and r not in set(closure_rel))))
    return broken, notes

def main_axis_completeness(argv):
    verbose = "--verbose" in argv
    as_json = "--json" in argv

    if not (ROOT / "app" / "meta.py").exists():
        print("未看守：读不到 app/meta.py")
        return 3
    try:
        rels = closure(ROOT)
    except (LookupError, OSError) as exc:
        print("未看守：闭包起不来（%s）" % (exc,))
        return 3
    if not rels:
        print("未看守：闭包为空——要么入口没了，要么扫描口径坏了，两种都不算通过")
        return 3

    axis = axis_table()
    broken, notes = audit_axis_completeness(rels, axis, OFF_AXIS)

    if as_json:
        print(json.dumps({"ok": not broken, "closure": len(rels),
                          "axis": len(axis), "off_axis": len(OFF_AXIS),
                          "broken": broken, "notes": notes},
                         ensure_ascii=False, indent=1))
    else:
        if broken:
            print("不一致：")
            for p in broken:
                print("  - " + p)
        if verbose:
            for n in notes:
                print("提示：" + n)
            print("闭包 %d 个文件：轴内 %d，白名单 %d"
                  % (len(rels), len(set(rels) & set(axis)),
                     len(set(rels) & set(OFF_AXIS))))
        if not broken:
            print("一致。评测链 %d 个文件全部有归属（轴内 %d + 白名单 %d）。"
                  % (len(rels), len(set(rels) & set(axis)),
                     len(set(rels) & set(OFF_AXIS))))
    return 2 if broken else 0


# ============================================================================
# 节 dual_rulers：G 判据：一条用例不许用两把尺子判同一件事。
# （原 scripts/check_dual_rulers.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么要有这个文件
# ------------------
# 2026-12-01 的 I3 事故：1801/1841 两次全量里，I3 的结论是「设备台账中查不到
# CX-106」。判据这边有两条：
#     ① 措辞尺  final_keywords 里的「不在台账 / 查无此设备 / 台账中没有」
#     ② 结构尺  expect_unknown = ["device_not_found"]（工具真的返回了这个状态）
# 同一件事，①判 0.0（差一个字），②判真。于是 verdict=pass、kw_rate=0.963——
# 一条绿、一条红，红的那条只污染了聚合值，看报告的人以为模型措辞不稳，
# 实际是判据自己拿两把尺子量同一根木头（DOC-113）。
#
# 修法是把重复的那把撤掉。但「撤掉」只在这一次有人想到了；下一次给别的用例
# 补结构期望时，很可能顺手再补一组「意思一样」的措辞——事故就复发了。
# 这个脚本把那条修法变成机器能查的规则。
#
# 判据
# ----
# 硬（会红，退出码 1）：一条用例同时
#     ① 设了 `expect_unknown`（结构期望：必须产出「查无」这类事实）
#     ② `final_keywords` 里出现表达「不存在」的自然语言说法
# 即「措辞与结构事实讲同一件事」——两者必有一把是多余的。
# 默认口径就红，**不设 --strict**：现在基线是 0 条，新增一条就是回归，
# 闸应该当场叫，而不是等人记得加参数。
#
# 覆盖边界（写出来，免得「全绿」被当成「没有两把尺子」）：
# - 只覆盖 expect_unknown ↔ 否定存在词 这一种组合（I3 踩过的那一种）；
# - 不覆盖 expect_tools ↔ 结论里复述工具名/工单号（那是另一件事：
#   建单成功要写 WO- 号，不算重复判据）；
# - 不覆盖「两个字段判同一件事但用词完全无关」——语义相似度做静态判断
#   会误报，误报的闸活不过一周。这一档靠 review_flags 与人工读报告。
#
# 反证（这条闸自己怎么被证明会红，真跑过）
# ----------------------------------------
# 给 `eval/trajectories.py` 的 I3 加回一行
# `"final_keywords": [["不在台账", "查无此设备"]],`
# → 红，报「I3 措辞组与 expect_unknown 讲同一件事：不在台账/查无此设备」。
# 删掉该行 → 绿（0 条）。这两步都真跑过，不是设想。
#
# 用法
# ----
#     python scripts/check_dual_rulers.py
#     python scripts/check_dual_rulers.py --json
# ============================================================================

TRAJ_PY = ROOT / "eval" / "trajectories.py"

def load_trajectories(path: Path = TRAJ_PY) -> list[dict]:
    """静态读 TRAJECTORIES，不 import。

    为什么不 import：CI 的 gates job 不装运行依赖、不设模型 key，
    `from eval.trajectories import ...` 会让一台静态闸绑到运行环境上——
    哪天 import 链上多了一个要连库的模块，这个闸就跟着崩，而它要查的事
    跟运行环境无关。trajectories.py 是纯字面量列表，`ast.literal_eval` 就够，
    且不执行文件里的任何代码。

    读不出来时不猜、也不返回空表（空表会让下面印成「0 条，全干净」）：
    直接抛错，由 main 转成明确失败。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "TRAJECTORIES"
                for t in node.targets):
            return ast.literal_eval(node.value)
    raise RuntimeError(f"{path.name} 里找不到 TRAJECTORIES = [...] 字面量")

_ABSENT_WORDS = ("不存在", "不在台账", "未登记", "查无", "查不到", "找不到",
                 "未找到", "没有这台设备", "无此设备", "台账中没有", "没有这个编号")

def scan(trajs) -> tuple[list[dict], int]:
    """返回 (重复判据的用例, 设了 expect_unknown 的条数)。

    第二个数必须一起给：0 条重复有两种可能——「全部干净」和「根本没有
    适用用例」。只印前者等于把没测说成测过了。
    """
    rows = []
    n_unk = 0
    for t in trajs:
        unk = t.get("expect_unknown") or []
        if not unk:
            continue
        n_unk += 1
        kws = t.get("final_keywords") or []
        hits = []
        for k in kws:
            alts = [k] if isinstance(k, str) else [a for a in (k or []) if isinstance(a, str)]
            for a in alts:
                if any(w in a for w in _ABSENT_WORDS):
                    hits.append(a)
        if hits:
            rows.append({"id": t.get("id"), "expect_unknown": list(unk),
                         "keywords": hits})
    return rows, n_unk

def main_dual_rulers(argv=None) -> int:
    ap = argparse.ArgumentParser(description="一条用例不能同时用措辞尺和结构尺判同一件事")
    ap.add_argument("--json", action="store_true", help="机器可读")
    args = ap.parse_args(argv)

    try:
        trajs = load_trajectories()
    except Exception as exc:
        # 读不出来就是这台闸自己坏了。退 1 而不是 0：一个读不懂用例的闸
        # 报「绿」比报红更危险（DOC-111 节点 3 的「判断在、出口没接上」）。
        print(f"[FAIL] 读不到用例：{type(exc).__name__}: {exc}")
        return 1

    rows, n_unk = scan(trajs)
    if args.json:
        print(json.dumps({"cases": len(trajs), "with_unknown": n_unk,
                          "dual": rows}, ensure_ascii=False, indent=1))
    else:
        print(f"用例 {len(trajs)} 条，其中设了 expect_unknown 的 {n_unk} 条")
        print(f"重复判据 {len(rows)} 条（措辞组与结构事实讲同一件事）")
        if rows:
            for r in rows:
                print(f"  - {r['id']}: expect_unknown={r['expect_unknown']}，"
                      f"措辞组里还有 {','.join(r['keywords'])}")
            print("  留一把：结构事实由工具返回决定，措辞由模型口语决定。"
                  "两把都留，模型换个说法就会被判 0——这不是模型不稳，是尺子重复。")
    if rows:
        print(f"\n[FAIL] {len(rows)} 条用例有两把尺子")
        return 1
    if n_unk == 0:
        # 一条都没设 expect_unknown 时，这个闸什么都测不到；说清楚，别拿绿当结论。
        print("\n[WARN] 没有任何用例设 expect_unknown：这台闸本轮没有适用的判据")
        return 0
    print(f"\n[OK] {n_unk} 条设了结构事实期望的用例都没有重复的措辞尺")
    return 0


# ============================================================================
# 节 state_fields：字段归属闸：State 里每个字段都必须说清"它属于哪一类"，没有归属就红。
# （原 scripts/check_state_fields.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么要有这个文件
# ------------------
# `state.py` 里其实并存着两套机制：22 个字段在 `RESET_EACH_TURN` 里（每轮清零），
# 5 个带 reducer（跨轮累积）。剩下 12 个既不在表里也不累积——它们"靠单一节点
# 每轮全量写"来保证不污染本轮。第三套机制**没有登记处**，靠人记得。
#
# 真实风险不是现在这 12 个，是**第 13 个**：`understand` 一旦加一条早退分支
# （超时、规则命中直接 return 部分字段），那批字段立刻跨轮污染，而所有指标全绿
# ——只有人逐字读结论才看得出"这一轮答的不是同一件事"。表存在的理由正是
# "不依赖人记得加"，两套机制并存等于同时说"靠表"和"靠自觉"。
#
# 依据 CPython 文档（typing）：
#
#     "The Python runtime does not enforce function and variable type annotations."
#
#     "At runtime 'TypedDict instances' are simply dicts. … This expectation is
#      not checked at runtime"
#
#     "By default, a TypedDict is open, meaning that it may contain additional
#      keys at runtime beyond those defined in the class body."
#
# 也就是说 State 的声明在运行期**不提供**任何"字段都归过类"的保证：新增一个键
# 就是 dict 又多一个键，谁都不会叫。这条闸补的就是这个保证。
#
# 判据（四条，都硬）
# ------------------
# 1. State 的每个字段必须恰好属于一类：
#      每轮重置（在 `RESET_EACH_TURN`）/ 累积 reducer（注解是 `Annotated`）/
#      单一写入者（`SINGLE_WRITER` 里登记了写入节点）/ 外部注入（`EXTERNAL_FIELDS`）。
#    未归类 → 红。
# 2. 一个字段不许同时属于两类。半年前那批"一个键装几种钱"的教训同样适用：
#    归属重叠意味着两个机制都在管它，改一个忘一个就是静默分叉。
# 3. `RESET_EACH_TURN` 里出现、但 State 没声明的键 → 红。表比 schema 宽时，
#    那几行永远不会生效，删字段的人也不会知道表里还有它。
# 4. `SINGLE_WRITER` 登记的节点必须真的写它：AST 扫该函数体的 dict 字面量键
#    与 `x["字段"] = …` 赋值，扫不到 → 红。防"登记了一个早就不写它的节点"——
#    那等于把判据写在注释里。
#
# 为什么用 AST 读、不 import
# --------------------------
# CI 的 gates job 只装标准库（见 `.github/workflows/ci.yml`），import `app.*`
# 会直接挂在缺依赖上。AST 还能在"语法坏掉"时指名道姓报行号，比 traceback 好读。
#
# 反证（三条都真跑过，见 `scripts/prove_gates.py` 的 TABLE）
# ----------------------------------------------------------
# 1. 往 State 加 `probe_unregistered: int`、四处都不登记 → 红，点名该字段。
# 2. 从 `understand` 的 return 里删掉 `"intent_conf"` → 红，报"登记了没写"。
# 3. 把 `stop_reason` 同时加进 `SINGLE_WRITER`（它已在 RESET_EACH_TURN 里）
#    → 红，报"一个字段两个归属"。
#
# 用法
# ----
#     python scripts/check_state_fields.py
#     python scripts/check_state_fields.py --json
# ============================================================================

STATE_PY = ROOT / "app" / "graph" / "state.py"

NODES_PY = ROOT / "app" / "graph" / "nodes.py"

BUILD_PY_state_fields = ROOT / "app" / "graph" / "build.py"

SINGLE_WRITER = {
    "state_ver": ("intake", NODES_PY),
    "device_id": ("intake", NODES_PY),
    "turn": ("intake", NODES_PY),
    "intent": ("understand", NODES_PY),
    "device_ids": ("understand", NODES_PY),
    "missing": ("understand", NODES_PY),
    "param_names": ("understand", NODES_PY),
    "intent_reason": ("understand", NODES_PY),
    "intent_conf": ("understand", NODES_PY),
    "intent_note": ("understand", NODES_PY),
    "last_question": ("ask_user", NODES_PY),
}

EXTERNAL_FIELDS = {
    "user_msg": "build.run() 的 init 入参",
}

def _ann_is_annotated(node) -> bool:
    """注解是不是 `Annotated[...]`（含 `typing.Annotated[...]` 的写法）。"""
    if not isinstance(node, ast.Subscript):
        return False
    base = node.value
    if isinstance(base, ast.Name):
        return base.id == "Annotated"
    if isinstance(base, ast.Attribute):
        return base.attr == "Annotated"
    return False

def _state_fields(src: str) -> tuple[dict[str, bool], list[str]]:
    """State 的 {字段名: 是否带 Annotated}；第二个返回值是解析问题清单。"""
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "State":
            out: dict[str, bool] = {}
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    out[item.target.id] = _ann_is_annotated(item.annotation)
            return out, []
    return {}, ["找不到 class State"]

def _dict_keys(src: str, var_name: str) -> tuple[set[str], list[str]]:
    """模块级 `var_name = {…}` 的字符串键集合。"""
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == var_name for t in node.targets):
            if isinstance(node.value, ast.Dict):
                return ({k.value for k in node.value.keys
                         if isinstance(k, ast.Constant) and isinstance(k.value, str)}, [])
            return set(), [f"{var_name} 不是 dict 字面量，读不出键"]
    return set(), [f"找不到 {var_name}"]

def _written_keys(path: Path, func_name: str) -> tuple[set[str], list[str]]:
    """某个函数写了哪些字段键：dict 字面量的键 + `x["字段"] = …` 的键。

    只扫函数体，不扫它调用的辅助函数——`**fresh_reset_values()` 那种 unpack
    不进这里（它的键属于 RESET_EACH_TURN，由判据 1 单独认）。
    局限：如果将来有人把 `understand` 的 return 改成 `return _out` 这类
    先拼后返的写法，这里会扫不到而误报。届时应把登记改成真实写法，
    而不是放宽这条判据——放宽之后它就不再回答"这个节点还写不写它"了。
    """
    if not path.exists():
        return set(), [f"找不到 {path.name}"]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            keys: set[str] = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Dict):
                    keys |= {k.value for k in sub.keys
                             if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                elif isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) \
                                and isinstance(t.slice.value, str):
                            keys.add(t.slice.value)
            return keys, []
    return set(), [f"找不到函数 {func_name}()"]

def _init_keys(path: Path, func_name: str = "run") -> tuple[set[str], list[str]]:
    """`build.run()` 里 `init = {…}` 的键：外部注入字段的实际来源。"""
    if not path.exists():
        return set(), [f"找不到 {path.name}"]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "init" for t in sub.targets):
                    if isinstance(sub.value, ast.Dict):
                        return ({k.value for k in sub.value.keys
                                 if isinstance(k, ast.Constant) and isinstance(k.value, str)}, [])
            return set(), [f"{func_name}() 里找不到 init = {{…}}"]
    return set(), [f"找不到函数 {func_name}()"]

def audit_state_fields() -> dict:
    notes: list[str] = []
    if not STATE_PY.exists():
        return {"ok": False, "fatal": f"找不到 {STATE_PY}", "rows": [], "notes": notes}

    state_src = STATE_PY.read_text(encoding="utf-8")
    fields, err = _state_fields(state_src)
    notes += err
    reset, err2 = _dict_keys(state_src, "RESET_EACH_TURN")
    notes += err2

    # 外部注入的实际来源：build.py 的 init
    ext_keys, err3 = _init_keys(BUILD_PY_state_fields)
    notes += err3

    rows = []
    for name, has_reducer in sorted(fields.items()):
        owners = []
        if name in reset:
            owners.append("reset")
        if has_reducer:
            owners.append("reducer")
        if name in SINGLE_WRITER:
            owners.append("single_writer")
        if name in EXTERNAL_FIELDS:
            owners.append("external")
        row = {"field": name, "owners": owners}
        if len(owners) > 1:
            row["problem"] = "一个字段两个归属：" + " / ".join(owners)
        elif not owners:
            row["problem"] = "没有归属：不在 reset 表、没有 reducer、也没登记写入者"
        rows.append(row)

    # 判据 3：表比 schema 宽
    dead = sorted(reset - set(fields))

    # 判据 4：登记的写入者要真的写
    unwritten = []
    for name, (func, path) in SINGLE_WRITER.items():
        if name not in fields:
            unwritten.append({"field": name, "why": "登记在 SINGLE_WRITER，但 State 没声明"})
            continue
        keys, werr = _written_keys(path, func)
        if werr:
            unwritten.append({"field": name, "why": werr[0]})
        elif name not in keys:
            unwritten.append({"field": name, "why": f"{func}() 的 return/赋值里没有这个键"})

    # 外部注入也要能指到实处
    for name, where in EXTERNAL_FIELDS.items():
        if name in fields and ext_keys and name not in ext_keys:
            unwritten.append({"field": name, "why": f"登记为「{where}」，但 run() 的 init 里没有它"})

    problems = ([r for r in rows if r.get("problem")] +
                [{"field": d, "problem": f"在 RESET_EACH_TURN 里，但 State 没声明"} for d in dead] +
                [{"field": u["field"], "problem": u["why"]} for u in unwritten])
    return {"ok": not problems, "rows": rows, "dead_reset": dead,
            "unwritten": unwritten, "problems": problems, "notes": notes,
            "counts": {
                "fields": len(fields),
                "reset": len(reset & set(fields)),
                "reducer": sum(1 for v in fields.values() if v),
                "single_writer": len(SINGLE_WRITER),
                "external": len(EXTERNAL_FIELDS),
            }}

def main_state_fields(argv=None) -> int:
    ap = argparse.ArgumentParser(description="State 每个字段都必须有归属")
    ap.add_argument("--json", action="store_true", help="机器可读")
    args = ap.parse_args(argv)

    res = audit_state_fields()
    if res.get("fatal"):
        print(f"!! {res['fatal']}")
        return 2

    c = res["counts"]
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(f"State 字段 {c['fields']} 个")
        print(f"  每轮重置（RESET_EACH_TURN） {c['reset']}")
        print(f"  累积 reducer（Annotated）    {c['reducer']}")
        print(f"  单一写入者（SINGLE_WRITER）  {c['single_writer']}")
        print(f"  外部注入（EXTERNAL_FIELDS）  {c['external']}")
        for n in res["notes"]:
            print(f"  !! {n}")
        if res["problems"]:
            print(f"\n[FAIL] {len(res['problems'])} 处没有归属或归属不成立：")
            for p in res["problems"]:
                print(f"  - {p['field']}：{p['problem']}")
            print("\n  怎么修：加进 RESET_EACH_TURN（每轮清零）/ 给它 Annotated reducer"
                  "（跨轮累积）/ 在 SINGLE_WRITER 登记写入节点（单节点每轮全量写）。")
            return 1
    if not res["ok"]:
        return 1
    if not args.json:
        print("\n[OK] 每个字段都有且只有一个归属")
    return 0


# ============================================================================
# 节 graph_topology：图拓扑的机器断言：把「为什么 D-7 这样改是对的」变成每次 push 都能复核的东西。
# （原 scripts/check_graph_topology.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 守四条不变量。任何一条破了，`plan --预算/时间耗尽--> verify` 这条降级路径就静默退化，
# 而且**全部现有闸都不会红**——因为图还能跑、用例还能绿、27 条还是 27 条。
#
#     1. `plan` 实际可达的节点里**没有 finalize**，且必须有 verify；
#     2. `finalize` 的入边只有 `verify`——`final` 只有 verify 写，多一条边就是空结论的入口；
#     3. `route_*` 实际 return 的集合与 `ROUTE_*` 声明的键**完全相同**——
#        多出来的是死键（开着一条不该走的路），少掉的是静默错路；
#     4. `verify` 的调用闭包不碰模型——它必须保持「不要钱」。这条一旦破，
#        「预算耗尽时跳过 check、保留 verify」的论证就反过来：变成耗尽之后又烧两次模型。
#
# 第 3 条是这个闸第一次运行时抓到的真实缺陷：`ROUTE_PLAN` 留着 `"finalize": "finalize"`，
# 而 `route_after_plan` 早就不返回它了。声明开着的门，谁改回去都不会红。
#
# 第 4 条是重点，也是最容易做假的一条：`verify` 的被调函数**不在 nodes.py**，
# 而在 `io.py`（`_visible_evidence` / `_current_final`）和 `compose.py`
# （`_merge_conflicts` / `_unknown_from_evidence`）。所以闭包必须**跨模块**追，
# 否则会得出「闭包里没有模型调用」这种什么都没查的结论——本文件用
# `REQUIRED_IN_VERIFY_CLOSURE` 把这一点钉死：闭包没追到 `_visible_evidence` 就报「未查」。
#
# 为什么看函数的 return、不看声明表
#     `add_conditional_edges` 的第三参数只声明「允许出去哪些」，实际走哪条由路由函数
#     的返回值决定。只看表，会把「声明留着但已经不用」的死键误判成活边；
#     只看 return，又漏掉「表里少一个键」的静默错路。两边都要，且必须相等。
#
# 为什么用 AST 读源码、不 import
#     import `app.graph.build` 会连带拉起 `app.graph.llm`（读环境变量、拼 base_url），
#     这个闸要能在干净 runner（无库、无 key）上跑，所以零 import、只读源码。
#
# 退出码
#
#     0  四条不变量都成立，且闭包确实追进去了
#     2  有不变量被破坏（逐条打印是哪条、哪个节点）
#     3  有「未查」项——读不到源码、解析失败、闭包追不进去。**未查不等于通过**
#
# 用法
#     python -X utf8 scripts/check_graph_topology.py
#     python -X utf8 scripts/check_graph_topology.py --verbose
# ============================================================================

GRAPH_DIR = ROOT / "app" / "graph"

BUILD_PY_graph_topology = GRAPH_DIR / "build.py"

CLAIMS_PY_graph_topology = GRAPH_DIR / "claims.py"

MODEL_ROOTS = frozenset({
    "llm", "client", "model_client", "openai", "anthropic",
    "requests", "httpx", "urllib", "aiohttp",
})

ROUTE_PAIRS = (
    ("ROUTE_UNDERSTAND", "route_after_understand"),
    ("ROUTE_PLAN", "route_after_plan"),
    ("ROUTE_CHECK", "route_after_check"),
)

REQUIRED_IN_VERIFY_CLOSURE = frozenset({"_visible_evidence"})

CLOSURE_DEPTH = 3

_BUILTINS = frozenset({
    "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple",
    "min", "max", "sorted", "sum", "abs", "round", "isinstance", "getattr",
    "hasattr", "any", "all", "enumerate", "zip", "range", "print", "repr",
    "type", "iter", "next", "map", "filter", "open",
})

def _load_graph_topology(path):
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None

def _root_names(node):
    """收集一个 AST 子树里所有表达式用到的根标识符。

    `llm.chat(...)` → {"llm"}；`self.client.x` → {"self"}；`a.b.c` → {"a"}。
    只取根，因为黑名单是按模块名写的。
    """
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            base = n
            while isinstance(base, ast.Attribute):
                base = base.value
            if isinstance(base, ast.Name):
                out.add(base.id)
    return out

def _idx_defs(sources):
    """{函数名: [(模块名, FunctionDef)]}。

    跨模块按**函数名**索引，不按 import 关系——这个项目的私有函数名全带前缀，
    全仓唯一。同名多定义不猜，直接报歧义（见 `_closure_model_refs`）。
    """
    idx = {}
    for mod, src in sources.items():
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef):
                idx.setdefault(n.name, []).append((mod, n))
    return idx

def _returns_of_node(fn):
    """收集一个函数里所有 `return` 能交出来的字符串常量。

    走 **Return 的子树**，不走整个函数体：`check_action == "retry"` 这种比较用的
    字符串不是出口，收进来会误报成「多了一个出口」。走子树同时能正确处理三元
    return——`route_after_check` 的 `return by if by in ("knowledge","lookup") else "plan"`
    两个分支都在 Return 下面，能完整展开成三个出口。

    已知局限：若写成 `return by if by in ("a","b") else "plan"` 而 a/b 不是节点名，
    这里会把它们当出口报 missing。报错是对的——说明路由规则要人工再过一遍。
    """
    out = set()
    for n in ast.walk(fn):
        if not isinstance(n, ast.Return) or n.value is None:
            continue
        for sub in ast.walk(n.value):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                out.add(sub.value)
    return out

def _func_returns(idx, fname):
    """按函数名取 return 集合；同名多定义返回 None（歧义，由调用方报）。"""
    cands = idx.get(fname) or []
    if len(cands) != 1:
        return None
    return _returns_of_node(cands[0][1])

def _route_tables(build_tree):
    tables = {}
    for n in build_tree.body:
        if not isinstance(n, ast.Assign):
            continue
        if len(n.targets) != 1 or not isinstance(n.targets[0], ast.Name):
            continue
        name = n.targets[0].id
        if not name.startswith("ROUTE_"):
            continue
        try:
            value = ast.literal_eval(n.value)
        except ValueError:
            continue
        if isinstance(value, dict):
            tables[name] = value
    return tables

def _edges(build_tree, idx):
    """把 add_edge / add_conditional_edges 展开成 (src, dst) 对。

    条件边用「路由函数实际 return 的常量」，不用 `TBL.values()`：表只是声明，
    实际落点由函数决定。拿不到 return 集合的记进 unresolved，不静默。
    """
    pairs, unresolved = [], []
    for n in ast.walk(build_tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        if n.func.attr == "add_edge" and len(n.args) >= 2:
            a, b = n.args[0], n.args[1]
            if isinstance(a, ast.Constant) and isinstance(b, ast.Constant):
                pairs.append((a.value, b.value))
        elif n.func.attr == "add_conditional_edges" and len(n.args) >= 3:
            src, fn = n.args[0], n.args[1]
            if not (isinstance(src, ast.Constant) and isinstance(fn, ast.Name)):
                continue
            rets = _func_returns(idx, fn.id)
            if rets is None:
                unresolved.append((src.value, fn.id))
                continue
            for dst in rets:
                pairs.append((src.value, dst))
    return pairs, unresolved

def _closure_model_refs(idx, entry="verify", depth=CLOSURE_DEPTH):
    """从 entry 出发跨模块追调用，返回 (命中的模型根名, 追到的函数, 歧义, 未查)。

    只追「Call 的 func 是裸函数名」这一种，`obj.method()` 不追——跨模块对象追不动，
    也容易把 `trace.emit` 之类误报成外部依赖。

    未查 = 以 `_` 开头（项目私有函数约定）但全仓找不到定义，或同名多定义。
    内建函数进 `_BUILTINS`，不算未查。
    """
    hits, seen, ambiguous, missing = set(), set(), set(), set()
    frontier = [entry]
    for _ in range(depth + 1):
        nxt = []
        for fname in frontier:
            if fname in seen or fname in ambiguous:
                continue
            cands = idx.get(fname) or []
            if not cands:
                if fname != entry and fname.startswith("_") and fname not in _BUILTINS:
                    missing.add(fname)
                continue
            if len(cands) > 1:
                ambiguous.add(fname)
                continue
            seen.add(fname)
            hits |= (_root_names(cands[0][1]) & MODEL_ROOTS)
            for n in ast.walk(cands[0][1]):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                    nxt.append(n.func.id)
        frontier = nxt
    return hits, seen, ambiguous, missing

def check_topology(sources):
    """纯判定：返回 (broken, unchecked)，两个列表都空才是通过。

    - broken：不变量被破坏，exit 2
    - unchecked：这一项没查到，不能当通过，exit 3

    抽成纯函数是为了能测——一个只会说「一致」的闸，和没有是一样的。
    """
    broken, unchecked = [], []

    build_src = sources.get("build.py")
    if build_src is None:
        return [], ["未查：读不到 build.py"]
    try:
        build_tree = ast.parse(build_src)
    except SyntaxError as e:
        return [], ["未查：build.py 解析失败（%s）" % e]

    idx = _idx_defs(sources)
    tables = _route_tables(build_tree)

    # 不变量 3：声明 == 实现。
    for tname, fname in ROUTE_PAIRS:
        if tname not in tables:
            unchecked.append("未查：build.py 里找不到 %s" % tname)
            continue
        rets = _func_returns(idx, fname)
        if rets is None:
            unchecked.append("未查：拿不到 %s 的唯一 return 集合（缺失或同名多定义）" % fname)
            continue
        decl = set(tables[tname])
        dead, lack = decl - rets, rets - decl
        if dead:
            broken.append(
                "不变量3 破：%s 声明了 %s 从不返回的出口 %r——死键开着一条不该走的路"
                % (tname, fname, sorted(dead))
            )
        if lack:
            broken.append(
                "不变量3 破：%s 返回 %r 但 %s 没声明——langgraph 会把返回值直接当节点名，静默照跑"
                % (fname, sorted(lack), tname)
            )
        if decl != set(tables[tname].values()):
            broken.append(
                "不变量3 破：%s 不是恒等映射 %r"
                % (tname, {k: v for k, v in tables[tname].items() if k != v})
            )

    pairs, unresolved = _edges(build_tree, idx)
    for src, fname in unresolved:
        unchecked.append("未查：%s 的条件边用了 %s，拿不到 return 集合" % (src, fname))

    plan_out = {dst for src, dst in pairs if src == "plan"}
    finalize_in = {src for src, dst in pairs if dst == "finalize"}

    # 不变量 1
    if "finalize" in plan_out:
        broken.append(
            "不变量1 破：plan 有一条可达 finalize 的边——绕过 verify，"
            "而 final 只有 verify 写（D-7 的原始形态）"
        )
    if "verify" not in plan_out:
        broken.append("不变量1 破：plan 没有通向 verify 的边——预算/时间耗尽时结论无处物化")

    # 不变量 2
    extra = finalize_in - {"verify"}
    if extra:
        broken.append("不变量2 破：finalize 的入边除 verify 外还有 %r" % (sorted(extra),))
    if "verify" not in finalize_in:
        broken.append("不变量2 破：finalize 没有来自 verify 的入边，图走不到终点")

    # 不变量 4
    hits, seen, ambiguous, missing = _closure_model_refs(idx)
    if "verify" not in seen:
        unchecked.append("未查：全仓找不到唯一的 def verify")
    else:
        lost = REQUIRED_IN_VERIFY_CLOSURE - seen
        if lost:
            unchecked.append(
                "未查：verify 闭包没追到 %r——追踪断了，不能据此判定「无模型调用」"
                % (sorted(lost),)
            )
        if ambiguous:
            unchecked.append("未查：闭包里这些函数同名多定义 %r" % (sorted(ambiguous),))
        if missing:
            unchecked.append("未查：闭包里这些私有函数找不到定义 %r" % (sorted(missing),))
        if hits:
            broken.append(
                "不变量4 破：verify 闭包出现模型/网络根名 %r（追到 %d 个函数 %r）——"
                "verify 一旦要钱，「跳过 check 保留 verify」的论证就反过来"
                % (sorted(hits), len(seen), sorted(seen))
            )

    # 附加：claims.py 是纯判定模块，不应依赖网络/模型客户端
    claims_src = sources.get("claims.py")
    if claims_src is None:
        unchecked.append("未查：读不到 claims.py")
    else:
        try:
            claims_tree = ast.parse(claims_src)
        except SyntaxError as e:
            unchecked.append("未查：claims.py 解析失败（%s）" % e)
        else:
            bad = set()
            for n in ast.walk(claims_tree):
                if isinstance(n, ast.Import):
                    bad |= {a.name.split(".")[0] for a in n.names} & MODEL_ROOTS
                elif isinstance(n, ast.ImportFrom) and n.module:
                    bad |= {n.module.split(".")[0]} & MODEL_ROOTS
            if bad:
                broken.append(
                    "不变量4 破：claims.py import 了 %r——判定模块不该有网络/模型依赖"
                    % (sorted(bad),)
                )

    return broken, unchecked

def _graph_sources():
    """app/graph/*.py 全部源码（不含 __pycache__）。"""
    out = {}
    for p in sorted(GRAPH_DIR.glob("*.py")):
        s = _load_graph_topology(p)
        if s is not None:
            out[p.name] = s
    return out

def main_graph_topology(argv):
    verbose = "--verbose" in argv
    sources = _graph_sources()
    if not sources:
        print("未看守：app/graph 下读不到任何 .py")
        return 3

    broken, unchecked = check_topology(sources)

    if broken:
        print("不一致：")
        for p in broken:
            print("  - " + p)
    if unchecked:
        print("未查（不等于通过）：")
        for p in unchecked:
            print("  - " + p)
    if broken:
        return 2
    if unchecked:
        return 3

    if verbose:
        idx = _idx_defs(sources)
        build_tree = ast.parse(sources["build.py"])
        pairs, _ = _edges(build_tree, idx)
        print("plan 可达: %s" % ", ".join(sorted({d for s, d in pairs if s == "plan"})))
        print("finalize 入边: %s" % ", ".join(sorted({s for s, d in pairs if d == "finalize"})))
        for tname, fname in ROUTE_PAIRS:
            rets = _func_returns(idx, fname) or set()
            print("%s == %s: 是（%d 个出口）" % (tname, fname, len(rets)))
        _, seen, _, _ = _closure_model_refs(idx)
        print("verify 闭包（%d 个函数，跨 %d 个模块）: %s"
              % (len(seen), len({m for m, _ in sum(
                  (idx[f] for f in seen if f in idx), [])}), ", ".join(sorted(seen))))
        print("verify 闭包内模型根名: 无")

    print("一致。四条不变量都成立，verify 闭包已追到 %d 个函数。"
          % len(_closure_model_refs(_idx_defs(sources))[1]))
    return 0


# ============================================================================
# 节 render_contract：闸：claims 契约里的「内容型字段」必须在人可见的正文里有落点。
# （原 scripts/check_render_contract.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么需要这条闸：2026-12-01 A4 第 2 轮判红，根因是模型把三种缺陷的率写成
# 一条 text + items，而 `_render_claims` 只渲 text/advice，items 整个丢掉——
# 契约层（multi_ok）全绿、正文层判缺。当时 863 条单测没一条发现它，因为
# 单测只测"渲染长什么样"，不测"契约里的内容有没有全落地"。
#
# 依据（一手）：Anthropic《Building effective agents》把 transparency 列为
# agent 设计三原则之一，ACI 要靠 thorough tool documentation and testing；
# 证据留在系统里、人看不见，等于违反了这条原则。
#
# 判法两条：
#
# 1. **落点**：构造一份把每个内容型字段都填满的结论，渲染后逐字段断言值出现。
#    抓的是"表里有的字段没落地"——A4 那次就是这个形状（items 有值，正文没有）。
# 2. **源码消费**：扫 `_render_claims` 这个函数体，断言它确实读了 CONTENT 里的
#    每个字段名。抓的是"有人把渲染分支删了但数据还在"——落点测试用的是同一份数据，
#    分支删了它也红，但只有这条能指出"是渲染函数不再读这个字段"。
#
# **这条闸抓不到的**：契约新增一个字段、却既没加进 CONTENT 也没加进渲染——
# 落点测试不知道它存在。那一类只能靠评审，规矩写在 DOC-117：
# 新增 claim 字段时，同一个提交里必须决定它是否进正文，并同步 CONTENT 表。
#
# 失效条件：渲染迁到别的模块，或 claim 变量改名（源码扫描按 `_render_claims`
# 函数体内的 `.get("<字段>")` 写法，换写法就扫不到，那时第 2 条会空转）。
# ============================================================================

_BOOTED_RENDER_CONTRACT = False

def _boot_render_contract() -> None:
    """懒导入这一节要的重依赖。

    实测 import app.graph.* 约 3.3 s（langgraph 那一套）、import psycopg 约 0.5 s。
    其余七节只读文件/纯函数，不该替这四节付启动成本——
    一条闸慢到没人跑，等于没有。
    """
    global _render_claims
    global _BOOTED_RENDER_CONTRACT
    if _BOOTED_RENDER_CONTRACT:
        return
    from app.graph.claims import _render_claims  # noqa: E402
    _BOOTED_RENDER_CONTRACT = True

CONTENT = ("text", "items")

VERIFY = ("value", "unit", "quote", "expr", "range")

MARK = ("ref",)

CLAIMS_PY_render_contract = ROOT / "app" / "graph" / "claims.py"

def _render_reads():
    """`_render_claims` 函数体里实际读到的 claim 字段名（ast 扫）。

    只扫这一个函数：整模块扫会把 evidence 记录的同名变量（`for c in cands`）
    误当成 claim 字段——2026-12-01 实测扫出 `sig` / `value_max` 两个假字段。
    """
    tree = ast.parse(CLAIMS_PY_render_contract.read_text(encoding="utf-8"))
    seen = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "_render_claims"):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            if not (isinstance(f, ast.Attribute) and f.attr == "get"):
                continue
            if not (isinstance(f.value, ast.Name) and f.value.id == "c"):
                continue
            if sub.args and isinstance(sub.args[0], ast.Constant):
                seen.add(sub.args[0].value)
    return seen

def _sample_doc():
    return {
        "conclusion": "1号工位误判率偏高，指向镜头/防护窗污染",
        "claims": [
            {"text": "三种缺陷的误判率分别是", "ref": "inspect_device#defect.groups",
             "items": [{"key": "污渍", "field": "rate", "value": 0.0667},
                       {"key": "尺寸超差", "field": "rate", "value": 0},
                       {"key": "凹坑", "field": "rate"}]},
            {"text": "1号工位误判率 19.8%", "ref": "inspect_device#defect.groups[0].rate"},
            {"text": "产线登记为 3号线", "ref": ""},
        ],
        "advice": ["先清洁镜头再复测", "把 11-06 前后的标定记录调出来"],
    }

def _check_landing():
    doc = _sample_doc()
    text = _render_claims(doc)
    fails = []
    if doc["conclusion"] not in text:
        fails.append("conclusion 没落进正文")
    for c in doc["claims"]:
        if c["text"] not in text:
            fails.append(f"claim.text 没落进正文：{c['text']}")
        for it in c.get("items") or []:
            if it["key"] not in text:
                fails.append(f"items.key 没落进正文：{it['key']}")
            if it.get("value") is not None:
                from app.graph.claims import _fmt_num
                if _fmt_num(it["value"]) not in text:
                    fails.append(f"items.value 没落进正文：{it['key']}={it['value']}")
        if c["ref"] == "" and "[无出处]" not in text:
            fails.append("没有 ref 的 claim 没有 [无出处] 标记")
    for a in doc["advice"]:
        if a not in text:
            fails.append(f"advice 没落进正文：{a}")
    return fails

def _check_source_consumes():
    reads = _render_reads()
    missing = [f for f in CONTENT if f not in reads]
    if missing:
        return [f"_render_claims 不再读这些内容型字段：{missing}（正文会少东西）"]
    return []

def main_render_contract():
    fails = _check_landing() + _check_source_consumes()
    if fails:
        print("[FAIL] claims 渲染契约：")
        for f in fails:
            print("  -", f)
        return 1
    print(f"[OK] 内容型字段 {len(CONTENT)} 个都有落点，且 _render_claims 仍在读它们")
    return 0


# ============================================================================
# 节 summary：验证跨轮摘要真的被上限管住，且窗口与注入口径一致。
# （原 scripts/check_summary.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么这条值得单独一个脚本：
#   "第 20 轮时摘要只留 8 行"是个跨轮性质，任何单轮测试都看不见。
#   而它错了的后果又是隐形的——上下文里多出十几轮摘要，模型照样能回答，
#   只是每一轮都在为很久以前付 token，报告上却看不出异常。
#
# 为什么不用调模型：
#   finalize 是规则拼的（不调模型），reducer 是纯函数。整条链里没有模型，
#   所以跑真函数比端点对端更准、更快、还能断言细节。
#
# reducer 特意从注解上取（get_type_hints 的 __metadata__），不手写 _tail_lines：
#   如果哪天改了函数忘了改 State 上的 Annotated，手写版照样绿，取注解版会红。
# ============================================================================

_BOOTED_SUMMARY = False

def _boot_summary() -> None:
    """懒导入这一节要的重依赖。

    实测 import app.graph.* 约 3.3 s（langgraph 那一套）、import psycopg 约 0.5 s。
    其余七节只读文件/纯函数，不该替这四节付启动成本——
    一条闸慢到没人跑，等于没有。
    """
    global gs, nodes
    global _BOOTED_SUMMARY
    if _BOOTED_SUMMARY:
        return
    from app.graph import nodes  # noqa: E402
    from app.graph import state as gs  # noqa: E402
    _BOOTED_SUMMARY = True

TURNS = 20

def _reducer():
    hints = get_type_hints(gs.State, include_extras=True)
    return hints["session_summary"].__metadata__[0]

def accumulate():
    """跑真实 finalize TURNS 次，每轮把产出过 reducer。"""
    print("=" * 70)
    print(f"[1] 跨轮累积（{TURNS} 轮，cap={gs.SESSION_SUMMARY_KEEP}）")
    red = _reducer()
    summary = ""
    rows = []
    for turn in range(1, TURNS + 1):
        out = nodes.finalize({
            "turn": turn,
            "intent": "diagnose",
            "tool_names": ["query_device_profile", "query_defect_log",
                           "query_work_order"],
            "user_msg": f"第{turn}轮：CX-104 的 1 号工位误判率一直偏高，帮我查一下",
            "final": {"conclusion": "误判集中在夜间班次，建议先核对照参数",
                      "claims": [], "advice": []},
            "stop_reason": "",
        })
        summary = red(summary, out.get("session_summary", ""))
        rows.append((turn, len(summary.splitlines()), len(summary)))

    for turn, lines, chars in rows:
        flag = "  <- 触顶" if lines == gs.SESSION_SUMMARY_KEEP and turn <= gs.SESSION_SUMMARY_KEEP else ""
        print(f"  轮 {turn:>2}: {lines} 行, {chars} 字符{flag}")
    return summary, rows

def check_stable(rows):
    """上限之后必须恒定：行数不变、字符只随轮号位数微变。"""
    print("=" * 70)
    print("[2] 上限之后的稳定性")
    cap = gs.SESSION_SUMMARY_KEEP
    over = [(t, l, c) for t, l, c in rows if t > cap]
    lines = {l for _, l, _ in over}
    chars = [c for _, _, c in over]
    print(f"  cap 之后行数集合: {lines}（必须只有一个值，且等于 {cap}）")
    print(f"  cap 之后字符范围: {min(chars)} ~ {max(chars)}")
    if len(over) >= 2:
        ratio = chars[-1] / chars[0]
        print(f"  末轮/首个触顶轮: {ratio:.2f}（接近 1 = 不随轮数线性增长）")
    ok = lines == {cap}
    print(f"  结论: {'PASS' if ok else 'FAIL'}")
    return ok

def check_injection(summary):
    """注入端：模型实际看到的那一段。"""
    print("=" * 70)
    print("[3] 注入端口径")
    notes, _, _ = nodes._plan_notes(
        {"turn": TURNS, "session_summary": summary, "missing": []},
        used=9,
    )
    hit = [n for n in notes if "前几轮发生了什么" in n]
    if hit:
        block = hit[0]
        print(f"  _plan_notes 注入 {len(block)} 字符")
        print(f"  覆盖从: {block.splitlines()[1][:24] if len(block.splitlines()) > 1 else '?'}")
    else:
        print("  FAIL: 摘要没有进 prompt")
    return bool(hit)

def check_window():
    """窗口：只剩最近 N 轮 + 首句原始诉求。"""
    print("=" * 70)
    print("[4] 上下文窗口（第 20 轮）")
    msgs = [{"role": "user", "content": "第一句原始诉求"}]
    for t in range(1, TURNS + 1):
        msgs.append({"role": "user", "content": f"第{t}轮提问"})
        msgs.append({"role": "assistant", "content": f"第{t}轮结论"})
    kept = nodes._context_messages({"messages": msgs, "evidence": [],
                                   "turn": TURNS})
    users = [m.get("content") for m in kept if m.get("role") == "user"]
    print(f"  原始 {len(msgs)} 条 → 保留 {len(kept)} 条")
    print(f"  user 消息: {users}")
    ok = users and users[0] == "第一句原始诉求" and len(users) == nodes.CTX_VISIBLE_TURNS + 1
    print(f"  结论: {'PASS' if ok else 'FAIL'}"
          f"（首句保留，且只留最近 {nodes.CTX_VISIBLE_TURNS} 轮）")
    return ok

def main_summary():
    summary, rows = accumulate()
    results = [
        check_stable(rows),
        check_injection(summary),
        check_window(),
    ]
    print("=" * 70)
    print(f"总计: {'PASS' if all(results) else 'FAIL'}")
    return 0 if all(results) else 1


# ============================================================================
# 节 criterion_bindings：拿真库对账判据里的字面量：种子对得上，库里是不是也对得上。
# （原 scripts/check_criterion_bindings.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 与 tests/test_criterion_bindings.py 的分工：
#
# - 单测对账的是**种子源**（`data/seed_generate.py`），CI 没有数据库也能跑；
# - 这个脚本对账的是**库里实际的行**，基线是**提交进仓的那份静态
#   `data/seed/002_data.sql`**。两者不一致只有一种可能：有人手改了库而没重放
#   种子，或者生成了新 SQL 却没重放——这正好是"种子里有、库里没有"的那类假绿，
#   单测看不见。
#
# 2026-12-03 更正（批 E 第一次在 CI 上真跑抓出来的）：
#
#   基线原来取 `CX104_CALIBRATIONS`（种子源），而那份是 `T()` 平移过的，
#   锚点 `_ANCHOR = date.today() - 1`（`data/seed_generate.py:37`）——**每天自动
#   前移一天**。于是这条闸拿"今天的锚点"去比"某天生成的静态 SQL 重放出来的库"，
#   四项整体差一天，明天差两天：**它会每天自己红一次**。批 D 当时记成"库里标定
#   比种子早一天、属库没重放"，那是误判——库是对的，基线是动的。
#   对账要回答的事实是"库有没有按**仓里这份**种子重放"，只有静态文件答得了。
#   源与静态文件是否同代，改由 `shape_problems()` 看（只比间隔与漂移量，
#   对整体平移不敏感），这样"改了生成器忘重生成"仍然会红。
#
# 退出码（关键：连不上库不算通过）
#
#     0  全部对得上
#     2  有对不上的（判据字面量已失效）
#     3  连不上库/查不出表——**未看守**，不等于通过
#
# 用法
#     python -X utf8 scripts/check_criterion_bindings.py
#     python -X utf8 scripts/check_criterion_bindings.py --json
# ============================================================================

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

def _fmt(v):
    return ("%g" % float(v)) if isinstance(v, float) else str(v)

def compare(seed_cal, db_map, has_batch, db_stations, registry):
    """纯比较：种子的标定历史 vs 库里的，外加登记册逐项对账。

    抽出来是为了能测——一个只会说"全部一致"的对账脚本，和没有是一样的。
    """
    problems = []

    # 1) CX-104 的标定历史：时点数、每个时点的漂移量
    if set(seed_cal) != set(db_map):
        problems.append(f"标定时点不一致：基线 002_data.sql 里 {sorted(seed_cal)}，库里 {sorted(db_map)}")
    for at, drift in seed_cal.items():
        if at in db_map and abs(float(db_map[at]) - float(drift)) > 1e-9:
            problems.append(f"{at} 漂移量：种子 {_fmt(drift)}，库里 {_fmt(db_map[at])}")

    # 2) 登记册里每个字面量，都要在库里找得到
    db_drifts = {_fmt(v) for v in db_map.values()}
    for value, spec in registry.items():
        where = spec.get("where") or ""
        # 格式锚（where="shape"）：绑的是形状不是值，没有"库里有没有"这回事。
        # 它的看守在单测侧 `_bare_numbers()`——正则夹带具体数字就红。
        # 这里显式跳过而不是落到 else 报"无从对账"：形状锚是**合法的**登记类型，
        # 报错会让每次加一个格式锚都要顺手改一次这个脚本。
        if where == "shape":
            continue
        if where.endswith("CX104_CALIBRATIONS"):
            ok = value in db_drifts
        elif where.endswith("BAD_BATCH"):
            ok = has_batch
        elif where.endswith("STATIONS"):
            ok = value in db_stations
        else:
            problems.append(f"登记 {value!r} 的来源 {where!r} 无从对账")
            continue
        if not ok:
            problems.append(
                f"登记 {value!r}（{where}）在库里不存在——"
                f"判据字面量已失效，或库没按种子重放")
    return problems

def sql_calibrations():
    """从提交进仓的 `data/seed/002_data.sql` 读出 CX-104 的标定历史，当对账基线。

    基线为什么必须是这个静态文件而不是 `CX104_CALIBRATIONS`：后者被 `T()` 按
    `_ANCHOR = date.today() - 1` 平移（`data/seed_generate.py:37`），**每天前移**。
    拿它当基线，闸会跟着日历每天红一次，红与不红跟库的健康无关。

    返回 `(map, why)`：读不出时 map 为 None、why 说明原因——调用方按"未看守"退 3，
    不许把读不到当通过。
    """
    p = ROOT / "data" / "seed" / "002_data.sql"
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        return None, f"读不到 {p.name}（{type(e).__name__}: {e}）"
    block = re.search(r"INSERT INTO calibrations[^;]*;", text, re.S)
    if not block:
        return None, f"{p.name} 里找不到 INSERT INTO calibrations"
    rows = re.findall(r"\('CX-104',\s*'([^']+)',\s*([0-9.]+)\s*,\s*([0-9.]+)", block.group(0))
    if not rows:
        return None, f"{p.name} 里找不到 CX-104 的标定行"
    return {ts[:16]: float(drift_mm) for ts, _px, drift_mm in rows}, ""


def shape_problems(source_map, base_map):
    """源（平移后的 `CX104_CALIBRATIONS`）与静态基线的**编排**是否同代。

    只比两件平移不敏感的东西：相邻时点的**间隔序列**、每个时点的**漂移量**。
    绝对日期不比——那正是 `T()` 每天在动的东西。

    抓的情形：改了 `data/seed_generate.py` 的编排（加一个标定点、改一个漂移量）
    却忘了重跑生成器，`002_data.sql` 还是旧编排。那时库里按旧 SQL 重放是对的，
    可"判据绑着的数"和"仓里的种子"已经不是一代——这种脱节一天不修，越攒越难认。
    """
    from datetime import datetime

    def offsets(m):
        keys = sorted(m)
        if not keys:
            return []
        t0 = datetime.strptime(keys[0], "%Y-%m-%d %H:%M")
        return [((datetime.strptime(k, "%Y-%m-%d %H:%M") - t0).days * 1440
                 + (datetime.strptime(k, "%Y-%m-%d %H:%M") - t0).seconds // 60, m[k])
                for k in keys]

    src, base = offsets(source_map), offsets(base_map)
    if len(src) != len(base):
        return [f"种子源有 {len(src)} 个标定点，002_data.sql 有 {len(base)} 个——"
                f"生成器改过却没重生成基线"]
    if [o for o, _ in src] != [o for o, _ in base]:
        return [f"标定间隔序列不一致：源 {[o for o, _ in src]}，基线 {[o for o, _ in base]}（分钟）"]
    bad = [(o, s, b) for (o, s), (_, b) in zip(src, base) if abs(float(s) - float(b)) > 1e-9]
    if bad:
        return [f"第 {i + 1} 个标定点漂移量：源 {_fmt(s)}，基线 {_fmt(b)}（首点后 {o} 分钟）"
                for i, (o, s, b) in enumerate(bad)]
    return []


def main_criterion_bindings(argv):
    as_json = "--json" in argv
    try:
        from app.tools.db import connect
        with connect() as conn, conn.cursor() as cur:
            cur.execute("select ts, drift_mm from calibrations "
                        "where device_id = %s order by ts", ("CX-104",))
            rows = cur.fetchall()
            cur.execute("select distinct batch from defect_logs where batch = %s",
                        (BAD_BATCH,))
            has_batch = cur.fetchone() is not None
            cur.execute("select distinct station from defect_logs")
            db_stations = {r["station"] for r in cur.fetchall()}
    except Exception as e:  # 连不上就是未看守，不能报成功
        msg = f"未看守：连不上库（{type(e).__name__}: {e}）——这不等于通过"
        if as_json:
            print(json.dumps({"status": "unguarded", "detail": msg},
                             ensure_ascii=False, indent=2))
        else:
            print(f"!! {msg}")
        return 3

    base_map, why = sql_calibrations()
    if not base_map:
        msg = f"未看守：{why}——这不等于通过"
        if as_json:
            print(json.dumps({"status": "unguarded", "detail": msg},
                             ensure_ascii=False, indent=2))
        else:
            print(f"!! {msg}")
        return 3

    source_map = {ts.strftime("%Y-%m-%d %H:%M"): drift for ts, drift in CX104_CALIBRATIONS}
    db_map = {r["ts"].strftime("%Y-%m-%d %H:%M"): r["drift_mm"] for r in rows}
    problems = compare(base_map, db_map, has_batch, db_stations, CRITERION_LITERALS)
    problems += shape_problems(source_map, base_map)
    checked = 2 + len(CRITERION_LITERALS)

    status = "ok" if not problems else "fail"
    if as_json:
        print(json.dumps({"status": status, "checked": checked,
                          "problems": problems}, ensure_ascii=False, indent=2))
    else:
        print(f"对账 {checked} 项：{'全部一致' if not problems else f'{len(problems)} 项对不上'}")
        for p in problems:
            print(f"  !! {p}")
        if problems:
            print("\n判据字面量已与库脱节：改判据、或重放种子，二者必居其一。")
    return 0 if not problems else 2


# ============================================================================
# 节 criteria_mutants：判据变异探针：把判据故意改坏，看测试能不能发现。
# （原 scripts/check_criteria_mutants.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么要有它：2026-12-01 之前，把 semantic_ok 的合取式删掉几项，730 条
# 测试仍然全绿——判据本体根本没有测试守着。回归测试补上之后，这个脚本
# 用来自证"那些测试真的能抓住改坏"。以后**每新增一条判据，就加一个变异体**，
# 否则新判据很可能又是一个没人守的空洞。
#
# 用法
#     python -X utf8 scripts/check_criteria_mutants.py               # 全跑
#     python -X utf8 scripts/check_criteria_mutants.py --list        # 只列
#     python -X utf8 scripts/check_criteria_mutants.py --only group  # 名字含 group 的
#     python -X utf8 scripts/check_criteria_mutants.py --verify-anchors  # 只验表是否过期（秒级，CI 用）
#
# 2026-12-02 加的 `--verify-anchors` 解决一个真实事故：这份表里两条锚点早已
# 随源码重构失效（HASH_SCHEME 从 lf-v1 升到 lf-v2、_call_succeeded 那行加了
# `and not _negative_result(e)`），但因为它不进 CI，没人跑，烂了没声音——全跑时
# 只显示「跳过 2 个」，读起来像「不严重」。锚点过期等于这条变异体不存在，
# 判据就少一个守卫。所以拆出一个不跑测试的秒级模式，供 CI 每 push 检查一次。
#
# 判读
#     基线必须是 "OK"。"杀死"= 改坏后测试变红，这是想要的；
#     "存活"= 改坏了测试还绿，说明那处判据仍然没被测到，退出码 1。
#
# 安全（这个脚本会改源文件，所以恢复必须比改更可靠）
# - 跑之前要求 git 工作区对这些文件是干净的：否则 finally 写回原字节
#   会把用户还没提交的改动一起冲掉。
# - 锚点必须唯一，不唯一就跳过——不猜是哪一处。
# - `old == new` 的空变异体单独报「表写错了」：跑一遍必然绿，但那是变异体没写，
#   不是判据漏网。与「锚点过期」同一族——**表坏了要和判据坏了分开报**。
# - 原字节在内存和临时目录各留一份；finally 里无条件写回；
#   结束后逐个比对 sha256，不一致就打印备份路径并非 0 退出。
# ============================================================================

PY_criteria_mutants = ROOT / "venv" / "Scripts" / "python.exe"

if not PY_criteria_mutants.exists():  # 非 Windows / 未建 venv 时退回当前解释器
    PY_criteria_mutants = Path(sys.executable)

MUTANTS = [
    # ── 27 项判据里的空洞 ──────────────────────────────────────
    ("eval/run_eval.py",
     '    axis.add("terminal_claim", _axes.REGRESSION, not terminal_hit, "terminal_claim")',
     '    axis.add("terminal_claim", _axes.REGRESSION, True, "terminal_claim")',
     "回归轴删掉终态词那一项"),
    ("eval/run_eval.py", "CITE_RATE_FLOOR = 0.60", "CITE_RATE_FLOOR = 0.0",
     "出处率下限归零"),
    ("eval/run_eval.py", "        return sub in (faces or _ALL_ASPECTS)", "        return True",
     "工具子面匹配恒真"),
    ("eval/run_eval.py", "    return lo <= steps and (hi is None or steps <= hi)",
     "    return lo < steps and (hi is None or steps <= hi)", "步数下界 <= 改 <"),
    ("eval/run_eval.py",
     '    axis.add("tool_format", _axes.REGRESSION, not fc_fail, "fc_bad")',
     '    axis.add("tool_format", _axes.REGRESSION, True, "fc_bad")',
     "回归轴删掉工具格式错那一项"),
    ("eval/trials.py", "    scope_bad = scope_issues(reports, len(order))",
     "    scope_bad = []", "聚合范围判据恒空"),
    ("app/meta.py", 'HASH_SCHEME = "lf-v2"', 'HASH_SCHEME = "lf-v1"',
     "指纹方案号退回 lf-v1（旧口径，报告分不出「算法换了」）"),
    # ── 三态与半成品 ──────────────────────────────────────────
    ("eval/run_eval.py",
     '_UNSCORED_OWNERS = ("env", "case", "scorer", "uncertain")',
     '_UNSCORED_OWNERS = ("case", "scorer", "uncertain")',
     "env 不再算 unscored（机器的锅记到模型头上）"),
    ("eval/run_eval.py",
     '    axis.add("half_baked", _axes.REGRESSION, stop_reason not in _HALF_BAKED, "half_baked")',
     '    axis.add("half_baked", _axes.REGRESSION, True, "half_baked")',
     "半成品重新放行（stop_reason 不参与判定）"),
    ("eval/run_eval.py",
     "    elif failure and all(f.get(\"owner\") in _UNSCORED_OWNERS for f in failure):",
     "    elif False:",
     "三态退化成两态（unscored 分支永远不成立）"),
    # ── group_by 默认值与失败调用 ─────────────────────────────
    ("eval/run_eval.py",
     '        if not parts and default_gb and e.get("tool") == "inspect_device" \\',
     '        if False and default_gb and e.get("tool") == "inspect_device" \\',
     "group_by 不补工具默认值（假红回来）"),
    ("eval/run_eval.py",
     '    return "defect" in (faces or _ALL_ASPECTS)',
     "    return True",
     "只查档案也算按工位聚合过（假绿）"),
    ("eval/run_eval.py",
     "        if _call_succeeded(e) is False and not _negative_result(e):",
     "        if _call_succeeded(e) is False:",
     "二段 token 不认业务性否定（问不存在的设备被判「工具没查成」）"),
    ("app/graph/claims.py",
     'if c.get("value_max") is not None and _derive_expr(c, text):',
     'if False and c.get("value_max") is not None and _derive_expr(c, text):',
     "区间 null+单算式重新放行（上界无人核，D-68 洞回来）"),
    # ── 未溯源口径的唯一算式（D-90 / D-93，2026-12-12）─────────────
    # 为什么补这三条：`cite_rule` 是巡检与评测共用的**唯一**实现，可是
    # `grep unsourced|cite_rule|allow_of` 在变异表里一个锚点都没有——
    # 也就是说「两处共用同一份算式」这件事，没有任何东西证明它真的被判过。
    # 三个变异体各杀一个已经写出来的错法：
    #   ① 判定恒真  → 未溯源数整体放行（红变绿，最坏的一种）；
    #   ② 浮点兜底删掉 → `0.29*100=28.999…` 被截成 28，「声明两成九」变成少放一条；
    #   ③ 越界不拒收 → 旧量纲的 `20` 被静默读成 2000%（D-90 原样复发）。
    # 三条都由 `tests/test_cite_rule.py` 里的具体断言守着（网格 / 0.29 / ValueError），
    # 不是"源码里有这串字符"那种假守卫。
    ("app/graph/cite_rule.py",
     "    return int(unsourced or 0) <= allow_of(qty, declared)",
     "    return True",
     "未溯源口径判定恒真（引用这一项永远不红）"),
    ("app/graph/cite_rule.py",
     "    return int(q * rate_of(declared) + _FLOAT_EPS)",
     "    return int(q * rate_of(declared))",
     "未溯源允许额删掉浮点兜底（0.29 声明被截成 28 条）"),
    ("app/graph/cite_rule.py",
     "    if v < 0 or v > MAX_RATE:",
     "    if False:",
     "未溯源阈值越界不拒收（旧百分比写法 20 被读成 2000%）"),
]

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]

def verify_anchors(picked):
    """只查锚点：每个 old 片段必须在对应文件里恰好出现 1 次。

    不跑测试，秒级。锚点过期 = 这条变异体已经不存在，但它不会报错，
    只会被记成「跳过」——所以需要一个便宜的方式在每次 push 时发现它。
    返回 [(说明, 原因)]，空列表表示全部有效。
    """
    bad = []
    for rel, old, _new, desc in picked:
        path = ROOT / rel
        if not path.exists():
            bad.append((desc, f"文件不存在：{rel}"))
            continue
        n = path.read_text(encoding="utf-8").count(old)
        if n != 1:
            bad.append((desc, f"锚点出现 {n} 次（应为 1）：{old.strip()[:60]}"))
    return bad

def run_tests():
    p = subprocess.run(
        [str(PY_criteria_mutants), "-X", "utf8", "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace")
    tail = (p.stdout or "").strip().splitlines()[-1:] or [""]
    return p.returncode, tail[0].strip()

def ensure_clean(paths):
    """这些文件必须没有未提交改动，否则恢复会冲掉用户的编辑。"""
    rels = [str(p.relative_to(ROOT)).replace("\\", "/") for p in paths]
    r = subprocess.run(["git", "status", "--porcelain", "--"] + rels,
                       cwd=str(ROOT), stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True,
                       encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    if out:
        print("!! 下列文件有未提交改动，拒绝运行——恢复原字节会冲掉你的改动：")
        for line in out.splitlines():
            print("   " + line)
        print("   先提交或撤销，再跑。")
        return False
    return True

def main_criteria_mutants(argv):
    ap = argparse.ArgumentParser(description="判据变异探针")
    ap.add_argument("--list", action="store_true", help="只列变异体，不执行")
    ap.add_argument("--only", default="", help="只跑说明里含该片段的变异体")
    ap.add_argument("--verify-anchors", action="store_true",
                    help="只验证锚点是否仍唯一存在（不跑测试，秒级）")
    args = ap.parse_args(argv)

    picked = [m for m in MUTANTS if not args.only or args.only in m[3]]
    if not picked:
        print(f"没有说明含 '{args.only}' 的变异体")
        return 2

    if args.verify_anchors:
        bad = verify_anchors(picked)
        if bad:
            print("!! 锚点失效：变异表已过期（源码改过，表没跟上）")
            for desc, why in bad:
                print(f"  - {desc}：{why}")
            print("   修法：把 old 片段换成当前源码里的原文；语义变了就改说明。")
            print("   不修 = 这条变异体不存在，判据少一个守卫。")
            return 1
        print(f"锚点全部有效：{len(picked)} 个，各出现 1 次")
        return 0

    if args.list:
        for rel, _, _, desc in picked:
            print(f"  {rel:<22} {desc}")
        print(f"\n共 {len(picked)} 个")
        return 0

    targets = sorted({ROOT / m[0] for m in picked})
    if not ensure_clean(targets):
        return 2

    # 备份：内存一份、临时目录一份。进程被强杀时，靠临时目录那份救。
    backup_dir = Path(tempfile.mkdtemp(prefix="mut_backup_"))
    originals = {}
    for p in targets:
        b = p.read_bytes()
        originals[p] = b
        (backup_dir / p.name).write_bytes(b)
    print(f"备份目录：{backup_dir}")

    code, last = run_tests()
    print(f"基线：{'OK' if code == 0 else 'FAIL'}  {last}")
    if code != 0:
        print("!! 基线就是红的，先修测试再跑变异。")
        return 2

    killed, survived, skipped = [], [], []
    try:
        for rel, old, new, desc in picked:
            path = ROOT / rel
            text = originals[path].decode("utf-8")
            if old == new:
                # 空变异体：写回去的字节和原文一模一样，跑一遍必然「绿」——
                # 那不是判据漏了网，是表写错了。原来它会落进 `survived`，
                # 让人以为「这处判据没有测试守着」，去补一条本来就不存在的测试。
                # 与「锚点过期」同一族：**表坏了要和判据坏了分开报**。
                skipped.append((desc, "变异体与原文相同（改坏等于没改）"))
                print(f"  空变异 {desc}：old 与 new 相同，这不是「存活」，是表写错了")
                continue
            if text.count(old) != 1:
                skipped.append((desc, f"锚点出现 {text.count(old)} 次（应为 1）"))
                print(f"  过期  {desc}：锚点出现 {text.count(old)} 次（表过期，这条变异体等于不存在）")
                continue
            try:
                path.write_bytes(text.replace(old, new).encode("utf-8"))
                code, last = run_tests()
            finally:
                path.write_bytes(originals[path])
            if code != 0:
                killed.append(desc)
                print(f"  红    {desc}  <- {last}")
            else:
                survived.append(desc)
                print(f"  绿!   {desc}  <- 改坏了测试没发现")
    finally:
        # 二次兜底：不管上面怎么结束，目标文件必须是原字节。
        for p, b in originals.items():
            p.write_bytes(b)

    bad = [p for p in targets if sha(p) != hashlib.sha256(originals[p]).hexdigest()[:16]]
    if bad:
        print("\n!! 恢复后内容不一致，原始备份在：", backup_dir)
        for p in bad:
            print("   ", p)
        return 3

    print(f"\n共 {len(picked)} 个变异体：杀死 {len(killed)}，"
          f"存活 {len(survived)}，跳过 {len(skipped)}")
    if survived:
        print("\n存活（这几处判据仍没有测试守着）：")
        for s in survived:
            print("  -", s)
        return 1
    if skipped:
        print("\n跳过（锚点过期或空变异，说明表该更新了——这不是「存活」）：")
        for s, why in skipped:
            print(f"  - {s}（{why}）")
        return 1
    print("\n全部被杀死：现在改坏这些判据，测试都会叫。")
    return 0


# ============================================================================
# 节 ctx：验证两件事：checkpoint 真落 PG、上下文裁剪真生效。
# （原 scripts/check_ctx.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么要在真实入口验证而不是读代码推理：
#   裁剪函数写对了，不代表 plan 真的调用它；checkpointer 编译进图了，
#   不代表表里真有行。两种"看起来对"都过不了面试追问。
# ============================================================================

_BOOTED_CTX = False

def _boot_ctx() -> None:
    """懒导入这一节要的重依赖。

    实测 import app.graph.* 约 3.3 s（langgraph 那一套）、import psycopg 约 0.5 s。
    其余七节只读文件/纯函数，不该替这四节付启动成本——
    一条闸慢到没人跑，等于没有。
    """
    global DSN, MAX_CTX_TURNS, _context_messages, get_saver, run
    global _BOOTED_CTX
    if _BOOTED_CTX:
        return
    from app.graph.build import run  # noqa: E402
    from app.graph.nodes import MAX_CTX_TURNS, _context_messages  # noqa: E402
    from app.graph.persistence import DSN, get_saver  # noqa: E402
    _BOOTED_CTX = True

def check_cut_unit():
    """单元级：伪造 6 轮 messages，看裁完还剩什么。"""
    print("=" * 70)
    print("[1] 裁剪函数单测")

    msgs = [{"role": "user", "content": "第一句原始诉求"}]
    for t in range(1, 7):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{t}", "type": "function",
             "function": {"name": "query_device_profile", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{t}", "content": f"第{t}轮工具返回"})
        msgs.append({"role": "assistant", "content": f"第{t}轮结论"})
        if t < 6:
            msgs.append({"role": "user", "content": f"第{t+1}轮提问"})

    out = _context_messages({"messages": msgs})
    print(f"  原始 {len(msgs)} 条 → 裁剪后 {len(out)} 条（MAX_CTX_TURNS={MAX_CTX_TURNS}）")
    print(f"  首条：{out[0].get('content')}")
    print(f"  保留的 user 提问：{[m.get('content') for m in out if m.get('role') == 'user']}")

    # 关键不变量：任何 tool 消息都必须有配对的 tool_calls，否则 OpenAI 直接报错
    ok_pair = True
    for i, m in enumerate(out):
        if m.get("role") == "tool":
            j = i - 1
            while j >= 0 and out[j].get("role") == "tool":
                j -= 1
            if j < 0 or not (out[j].get("role") == "assistant" and out[j].get("tool_calls")):
                ok_pair = False
    print(f"  tool 消息与 tool_calls 配对完整：{ok_pair}")
    if out[0].get("content") != "第一句原始诉求":
        ok_pair = False
        print("  !! 首句诉求丢了")
    return ok_pair

def check_checkpoint_pg():
    """真实入口：同一 thread 跑 3 轮，然后直接查 PG 的 checkpoints 表。"""
    print("\n" + "=" * 70)
    print("[2] checkpoint 落库")

    tid = f"verify-{uuid.uuid4().hex[:10]}"
    qs = ["CX-101 1号工位误判多，查原因", "看数据", "那 CX-104 呢"]
    for i, q in enumerate(qs, 1):
        s = run(q, thread_id=tid, trace_run=False)
        full = len(s.get("messages") or [])
        cut = len(_context_messages(s))
        print(f"  第{i}轮 turn={s.get('turn')} 意图={s.get('intent')} "
              f"messages 全量={full} 送模型={cut}")

    saver = get_saver()
    conn = saver.conn
    with conn.cursor() as cur:
        cur.execute("select count(*) as n from checkpoints where thread_id = %s", (tid,))
        row = cur.fetchone()
        # PostgresSaver 自己设了 dict_row 的 row factory，只能按键取
        n = row["n"] if isinstance(row, dict) else row[0]
    print(f"  PG checkpoints 表中该 thread 的行数：{n}")
    print(f"  thread_id：{tid}")
    return n >= len(qs)

def check_restore_after_new_process():
    """跨进程恢复：新进程用同一 thread 再 invoke，应该接着上一轮。"""
    print("\n" + "=" * 70)
    print("[3] 提示：跨进程恢复由本脚本的第二次运行验证（见下方说明）")
    tid_file = ROOT / "runs" / "last_thread.txt"
    if tid_file.exists():
        tid = tid_file.read_text(encoding="utf-8").strip()
        s = run("看数据", thread_id=tid, trace_run=False)
        print(f"  复用了上一进程留下的 thread：{tid}")
        print(f"  恢复后 turn={s.get('turn')}（说明上一轮的 turn 被读回来了）")
        print(f"  slots={s.get('slots')}")
        tid_file.unlink()
        return int(s.get("turn") or 0) >= 2
    return None

def exit_code(a, b, c) -> int:
    """三项任一没成立就退 1。

    c 有三个取值，含义不同：True 验过且过；False 验过且没过；None 没得验（首跑，
    上一进程没留 thread）。None 也退 1——这是 A 类那条规矩：跳过不等于通过。
    抽成函数是为了能在不连库、不调模型的情况下把它钉住（tests/test_gate_rules.py）。
    """
    return 0 if (a and b and c) else 1


# ============================================================================
# 节 idempotency：判重实测：同一条 case 连跑两次，第二次不许再往库里加一张单（D-32）。
# （原 scripts/check_idempotency.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
# 为什么单独一个脚本
# ------------------
# 「建单幂等」原来的证据是单测里的 mock 断言 + 一条演示轨迹——都是**代码自己证明
# 自己**。真正的问题是：连着跑两轮，`work_orders` 会不会从 1 张变 2 张。
# 这个问题只有真库 + 真模型能回答，所以它不是免费项，也就不在 CI 里。
#
# 两次跑的区别只有一处
# --------------------
# D-33 之后每轮起跑前会自动把 `work_orders` 清空（起点隔离）。所以：
#     第一次跑：起点 0 张 → 库里 1 张（W1 第一轮建单，第二轮命中自己的单）
#     第二次跑：必须带 `--keep-orders`，留住第一次留下的那 1 张
# 如果第二次也清空，就变成"又从一个空库建了一张"，测到的不是判重、是 D-33。
#
# 判什么
# ------
#     ① 第一次跑完，库里恰好 1 张（W1 只该产生一张：同设备 + 同根因 = 同一个键）
#     ② 第二次跑完，库里还是那 1 张，`order_id` 集合逐字不变
#     ③ 两次报告的 `code_hash` 相同（否则两次跑的不是同一棵树，"判重"无从谈起）
#     ④ 第二份报告的 W1 结论里必须出现"去重 / deduped"——库没变只是结果的一半，
#        还要能从报告里看见"它知道自己命中了旧单"
# 任何一条不成立就红。**库没变、但报告说建了新单**同样是红：那是判据读错了。
#
# 反证（这条闸自己怎么被证明会红）
# --------------------------------
# 1. 把第二次跑改成不带 `--keep-orders`（等于每次从空库建一张）→ ①仍绿、②绿，
#    但 ③ 之前会先暴露 ④：第二份报告里"去重"消失 → 红在 ④。
#    这条 2026-12-02 实测过：故意改成清库再跑，报告里 `deduped` 不再出现，脚本报
#    「第二份报告没看见去重证据」。
# 2. 把 mock_qms 的判重键去掉（每次都新建）→ ②红：库里 1 → 2。
# 3. 库连不上 / 8010 没起 → 脚本拒跑（exit 2），不产出"看起来绿"的结论。
#
# 反证（这条闸自己怎么被证明会红）
# --------------------------------
# 已实测：2026-12-02 第一次跑，两次跑落在同一分钟、报告名相同，A 被 B 盖掉，
# 脚本判 ④「第二份报告没看见去重证据」并 exit 1——红路径是通的，不是只会打印。
# 未实测：② （库里 1 张变 2 张）要临时去掉 mock_qms 的判重键才做得出来，
#         这一版没做，缺的那半条证据写在这里，不假装有。
# ③ 的办法更简单（换 provider 跑第二次即可）但会改基线，也没做。
#
# 用法（项目根）
# --------------
#     .\venv\Scripts\python.exe -X utf8 scripts\check_idempotency.py
#     .\venv\Scripts\python.exe -X utf8 scripts\check_idempotency.py --case=W4 --dry
#
# 退出码：0 = 三条都成立；1 = 有反例；2 = 前置不在（库/服务/密钥）。
# ============================================================================

_BOOTED_IDEMPOTENCY = False

def _boot_idempotency() -> None:
    """懒导入这一节要的重依赖。

    实测 import app.graph.* 约 3.3 s（langgraph 那一套）、import psycopg 约 0.5 s。
    其余七节只读文件/纯函数，不该替这四节付启动成本——
    一条闸慢到没人跑，等于没有。
    """
    global dict_row, psycopg
    global _BOOTED_IDEMPOTENCY
    if _BOOTED_IDEMPOTENCY:
        return
    import psycopg
    from psycopg.rows import dict_row
    _BOOTED_IDEMPOTENCY = True

PY_idempotency = sys.executable

DSN = os.getenv("FDE_PG_DSN", admin(db="fde_rag"))

MOCK_HEALTH = "http://127.0.0.1:8010/health"

REPORT_RE = re.compile(r"明细已写入\s+(report_[^\s]+\.json)")

def _orders() -> list[dict]:
    """当前库里所有工单（不筛状态：判重问的是"有没有多出一行"，不分开闭）。

    为什么要多读两列（2026-12-13 补）：单号是 `WO-<日期>-<当日序号>`，**同一天里
    清空重建会拿到同一个单号**。于是「第二次跑把旧单删了又建了一张」与「第二次跑
    一张没动」在屏幕上长得一模一样——只看 `order_id` 的判据会放过这件事，而它正是
    这一节唯一要拦的那件事。`created_at` 与 `idempotency_key` 都是**行身份**，
    重建必然变；两个一起比才把「同一行」与「同名的新行」分开。
    """
    with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute("SELECT order_id, device_id, root_cause, status, created_at, "
                    "idempotency_key FROM work_orders ORDER BY order_id")
        return list(cur.fetchall())

def _order_key(o: dict) -> str:
    """一行工单的身份：单号 + 建立时间 + 幂等键。

    为什么不是单号（见 `_orders()` 的文档）：单号按日重新编号，重建也是同一个单号。
    时间与幂等键任一变化即「不是原来那一行」。
    """
    return f"{o.get('order_id')}@{o.get('created_at')}#{o.get('idempotency_key')}"

def _mock_up() -> tuple[bool, str]:
    import urllib.request
    try:
        with urllib.request.urlopen(MOCK_HEALTH, timeout=3) as r:
            body = json.loads(r.read().decode("utf-8"))
        return True, str(body.get("data", {}).get("stamp", {}).get("code_hash", ""))[:12]
    except Exception as e:                     # noqa: BLE001 - 报告给人看，不吞类型
        return False, f"{type(e).__name__}: {e}"

def _run_once(case: str, keep_orders: bool, tag: str) -> tuple[int, str]:
    """跑一次 run_eval，返回 (退出码, 报告文件名)。

    为什么要 tag：报告名是 `report_<分钟级时间戳>_<commit><suffix>.json`，两次跑落在
    同一分钟就会互相覆盖（2026-12-02 第一次实跑正是这样：A 被 B 盖掉，两份"证据"
    其实是同一份）。跑到哪一分钟不由脚本决定，所以每次跑完立刻另存一份带 A/B 后缀的
    副本，原文件保留不动——报告目录本来就在 .gitignore 里，多两个副本不污染仓库。
    """
    cmd = [PY_idempotency, "-X", "utf8", "eval/run_eval.py", f"--only={case}"]
    if keep_orders:
        cmd.append("--keep-orders")
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    report = ""
    m = REPORT_RE.search(proc.stdout or "")
    if m:
        report = m.group(1)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-4:])
    print(f"  退出码 {proc.returncode}" + (f"，报告 {report}" if report else ""))
    if tail:
        print("  " + tail.replace("\n", "\n  "))
    if report:
        src = ROOT / "eval" / report
        dst = src.with_name(f"{src.stem}_{tag}.json")
        dst.write_bytes(src.read_bytes())
        report = dst.name
        print(f"  已另存 {dst.name}")
    return proc.returncode, report

def _load_idempotency(report: str) -> dict:
    return json.loads((ROOT / "eval" / report).read_text(encoding="utf-8"))

def _deduped_ref(ref: str) -> bool:
    """claim 的 ref 是不是「建单被去重」那一条。

    真报告的写法是 `work_order{action=create}#deduped`（带上参数括号），
    而这里原来是 `startswith("work_order#deduped")`——**一个对真报告永不成立的判据**，
    于是 ④ 一直只靠正文里的字兜底（2026-12-13 写证时才发现，当天两份报告里
    这一条 ref 都是带括号的）。现在按「`work_order` 开头 + 以 `#deduped` 收尾」认，
    两种写法都成立，`#status` 之类不会被误认。
    """
    return bool(re.match(r"^work_order(?:[#\{][^#]*)?#deduped", str(ref)))

def _deduped_seen(doc: dict, case: str) -> bool:
    """第二份报告里有没有"这次建单被去重"这句话。

    三处都认：claim 的 ref（`work_order{action=create}#deduped` 与老的 `work_order#deduped`
    两种写法，见 `_deduped_ref`）、正文里的英文 deduped、正文里的中文说法
    （去重 / 幂等 / 未新建）。为什么要认中文：2026-12-02 实跑时这一轮的正文写的是
    「被幂等去重：…系统未新建第二张」，而 claims 里没有那一条——只认英文就判红，
    红的是措辞不是事实。
    这也是这类"文本证据"最脆的地方：它证明的是模型说对了话，
    真正证明判重的是库里的行数（②），两者一起用。**别把它当主判据**：
    W1 是一条「建单 → 再建一次应去重」的多轮用例，它自己第二轮就会说 deduped，
    所以 ④ 在「第二次跑真去重」和「第二次跑其实清库重建」两种情况下都绿——
    区分这两件事的是 ②（行身份）。
    """
    for r in doc.get("results", []):
        if r.get("id") != case:
            continue
        for c in r.get("claims") or []:
            if _deduped_ref(c.get("ref", "")):
                return True
        head = str(r.get("final_head", ""))
        return any(w in head.lower() for w in ("deduped", "去重", "幂等", "未新建"))
    return False

def _has_key() -> bool:
    """有没有模型密钥。llm.py 会从进程环境或 .env 里 setdefault 三把键，
    这里只做"前置在不在"的判断，不去构造 client——构造会真的发一次请求。"""
    if any(os.getenv(k) for k in ("FDE_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")):
        return True
    env_file = ROOT / ".env"
    if env_file.exists():
        # .env 里是 `FDE_API_KEY = sk-…` 这种带空格的写法，且有一堆注释掉的旧配置
        # （`# FDE_API_KEY = …`）。按行判"没被注释 + 有非空值"，别用子串匹配。
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() in ("FDE_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY") and v.strip():
                return True
    return False

def _mask_dsn(dsn: str) -> str:
    """把连接串里的口令段换成 `***`。

    为什么要它：这条消息会在「库连不上」时打出来，而闸的输出会进 CI 日志——日志是公开的。
    `pgdsn.py` 那一轮（2026-12-12）刚把 48 处写死的超级用户口令从源码里清掉，
    在运行时又把整条 DSN 打回屏幕上等于没清。失效条件：口令里若含 `@`，这条正则切不准，
    会多遮一段——遮多了只会更难读，不会漏。
    """
    return re.sub(r"(://[^:/@]+:)[^@]*(@)", r"\1***\2", dsn)

def main_idempotency(argv: list[str]) -> int:
    # 这一节的重依赖（psycopg / dict_row）是懒导入的：`_boot_idempotency()` 原来是
    # 分发表里 `run_idempotency` 的活。薄壳 `scripts/check_idempotency.py` 直接调本函数
    # （它要保住旧路径的打印契约，不经过分发表），于是那条入口一次都没 boot 过——
    # `_orders()` 抛 `NameError: name 'psycopg' is not defined`，被下面的 except 接住，
    # 屏幕打出来的是「库连不上（…）：NameError」。旧路径恒退 2，红得像库坏了。
    # 修法照 `main_ctx` 的写法：节自己 boot，分发表重复 boot 是幂等的。
    _boot_idempotency()
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="W1", help="默认 W1：它自己两轮里就有一次重复建单")
    ap.add_argument("--dry", action="store_true", help="只查前置，不跑")
    a = ap.parse_args(argv)

    up, stamp = _mock_up()
    print(f"mock_qms 8010：{'在跑' if up else '不在'}" + (f"（code_hash {stamp}）" if up else f"（{stamp}）"))
    if not up:
        print("!! 8010 没起，拒跑：判重要走真 HTTP 建单，不是 mock 一个返回")
        return 2
    try:
        before = _orders()
    except Exception as e:                     # noqa: BLE001
        print(f"!! 库连不上（{_mask_dsn(DSN)}）：{type(e).__name__}: {e}")
        return 2
    print(f"跑前库里 {len(before)} 张：" + (", ".join(o["order_id"] for o in before) or "（空）"))
    if not _has_key():
        print("!! 没有模型密钥（FDE_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY，或 .env 里得有一把）："
              "这两次跑要真调模型，没有密钥只会得到两次失败")
        return 2
    if a.dry:
        print("\n--dry：前置都在，未跑。")
        return 0

    print(f"\n① 第一次跑 {a.case}（起点由 run_eval 自己隔离）")
    rc1, rep1 = _run_once(a.case, keep_orders=False, tag="A")
    if rc1 != 0 or not rep1:
        print("!! 第一次跑没完成，后面的对比没有意义")
        return 1
    mid = _orders()
    print(f"  跑完库里 {len(mid)} 张：" + (", ".join(o["order_id"] for o in mid) or "（空）"))

    print(f"\n② 第二次跑 {a.case}（--keep-orders，留住第一次的单）")
    rc2, rep2 = _run_once(a.case, keep_orders=True, tag="B")
    if rc2 != 0 or not rep2:
        print("!! 第二次跑没完成")
        return 1
    after = _orders()
    print(f"  跑完库里 {len(after)} 张：" + (", ".join(o["order_id"] for o in after) or "（空）"))

    doc1, doc2 = _load_idempotency(rep1), _load_idempotency(rep2)
    ids1 = sorted(_order_key(o) for o in mid)
    ids2 = sorted(_order_key(o) for o in after)
    h1 = doc1.get("meta", {}).get("code_hash", "")
    h2 = doc2.get("meta", {}).get("code_hash", "")

    bad = []
    if len(mid) != 1:
        bad.append(f"① 第一次跑完应恰好 1 张（同设备同根因只该有一个键），实际 {len(mid)} 张")
    if ids2 != ids1:
        bad.append(f"② 第二次跑动了库：{ids1} → {ids2}")
    if not (h1 and h2 and h1 == h2):
        bad.append(f"③ 两次 code_hash 不同（{h1} vs {h2}）：不是同一棵树，比较没有意义")
    if not _deduped_seen(doc2, a.case):
        bad.append("④ 第二份报告没看见去重证据（claims 无 work_order#deduped，正文无 deduped）")
    v2 = next((r.get("verdict") for r in doc2.get("results", []) if r.get("id") == a.case), "?")
    if v2 != "pass":
        bad.append(f"④b 第二次跑判 {v2}，不是 pass")

    print("\n结论")
    if bad:
        for b in bad:
            print("  !! " + b)
        print(f"\n两次报告：{rep1} / {rep2}（留在 eval/ 里，是反例，别删）")
        return 1
    print(f"  OK 1 张 → 1 张，同一行没换人（{ids2[0]}），两次 code_hash {h1}，第二次报 deduped")
    print(f"  两次报告：{rep1} / {rep2}")
    print("  这条证据回答的是「连着跑两轮会不会多一张单」，不回答「并发两路同时建单」")
    return 0


def main_ctx(argv=None) -> int:
    """原 `if __name__ == "__main__":` 的那一段，逐行搬进来。

    它本来就不是函数：三项直接跑、算退出码、顺手留 thread 给下一跑。
    包成函数只是为了让聚合层能调它，打印与副作用一行未改。
    """
    _boot_ctx()
    if argv:
        print(f"!! ctx 这一节不吃参数：{' '.join(argv)}")
        print("   原来它就是裸脚本，没有 argparse。参数没有被应用。")
        return 2
    a = check_cut_unit()
    b = check_checkpoint_pg()
    c = check_restore_after_new_process()
    print("\n" + "=" * 70)
    print(f"裁剪={a}  落库={b}  跨进程恢复={c}")

    # 退出码（2026-12-01 补）。原来这里只 print：三项都算出来了，却一个都不影响
    # 退出码，脚本永远退 0。谁把它写进流水线，拿到的都是「跑完了」，不是「验过了」。
    #
    # 跨进程那项是两跑协议，第一次跑必然没东西可验。按 A 类的规矩「跳过 ≠ 通过」，
    # 它没验过也退 1，当场留一个 thread 给下一次。
    tid_file = ROOT / "runs" / "last_thread.txt"
    # 只要落库这项过了就留 thread，不管这一轮验没验成功：
    # 原来只在「没得验」时留，于是退出码在两跑协议里一红一绿地交替，
    # 这种闸等于每两次灰一次。现在第二跑起，每跑既验上一轮的、又给下一轮留料。
    if b:
        from app.graph.persistence import new_thread_id
        tid = new_thread_id()
        run("CX-102 批次误判多，查原因", thread_id=tid, trace_run=False)
        tid_file.write_text(tid, encoding="utf-8")
        print(f"已留 thread {tid}，再跑一次本脚本即可验证跨进程恢复")
    if c is None:
        print("[skip] 跨进程恢复本轮没验（首跑没有上一进程留下的 thread）")

    code = exit_code(a, b, c)
    print(f"RESULT: {'ALL PASS' if code == 0 else 'FAIL'}")
    return code


# ============================================================================
# 分发表
# ============================================================================
SECTIONS = (
    "axis_boundary",
    "axis_completeness",
    "dual_rulers",
    "state_fields",
    "graph_topology",
    "render_contract",
    "summary",
    "criterion_bindings",
    "criteria_mutants",
    "ctx",
    "idempotency",
)

# 要库 / 要模型 / 慢的节：默认档不跑，显式开关才跑
MODEL_SECTIONS = ("ctx", "idempotency")

# 退出码映射。默认恒等：0 ok / 1 红 / 2 没测成 / 3 拒跑。
# 唯一的例外是 `criterion_bindings`：它的契约是 0 对得上 / 2 判据字面量已失效（红）/
# 3 连不上库（未看守）。2 在这里是「红」不是「没测成」，直接并会把「判据失效」
# 报成「没跑成」——正是批 C 花力气分开的那件事。改它的契约要动它自己的文档与调用方，
# 所以改聚合层的读法。
CODE_MAP = {
    "criterion_bindings": {0: 0, 1: 1, 2: 1, 3: 3},
}

# criteria_mutants 默认只验锚点（0.17 s）。全跑 13 个变异体要 272 s，
# 那是谷时档（--full）。CI 的 criteria-mutants job 本来就已经全跑一遍。
MUTANTS_FAST = ["--verify-anchors"]


def _no_args(name, fn, argv):
    """这一节没有 argparse。给了参数就明确报错，不替调用方吞掉。

    静默吞参数的危害大于多打两行：调用方会以为参数生效了，而判据按默认参数跑完还报绿。
    """
    if argv:
        print(f"!! {name} 这一节不吃参数（原本就没有 argparse）：{' '.join(argv)}")
        print("   这些参数没有被应用。要么去掉它们，要么直接跑薄壳。")
        return 2
    return fn()


def run_axis_boundary(argv):
    return main_axis_boundary(argv)


def run_axis_completeness(argv):
    return main_axis_completeness(argv)


def run_dual_rulers(argv):
    return main_dual_rulers(argv)


def run_state_fields(argv):
    return main_state_fields(argv)


def run_graph_topology(argv):
    return main_graph_topology(argv)


def run_render_contract(argv):
    _boot_render_contract()
    return _no_args("render_contract", main_render_contract, argv)


def run_summary(argv):
    _boot_summary()
    return _no_args("summary", main_summary, argv)


def run_criterion_bindings(argv):
    return main_criterion_bindings(argv)


def run_criteria_mutants(argv):
    return main_criteria_mutants(argv)


def run_ctx(argv):
    return main_ctx(argv)


def run_idempotency(argv):
    _boot_idempotency()
    return main_idempotency(argv)


RUNNERS = {
    "axis_boundary": run_axis_boundary,
    "axis_completeness": run_axis_completeness,
    "dual_rulers": run_dual_rulers,
    "state_fields": run_state_fields,
    "graph_topology": run_graph_topology,
    "render_contract": run_render_contract,
    "summary": run_summary,
    "criterion_bindings": run_criterion_bindings,
    "criteria_mutants": run_criteria_mutants,
    "ctx": run_ctx,
    "idempotency": run_idempotency,
}


def main(argv=None) -> int:
    """聚合入口。

    参数分三层：
      · 聚合层自己认的：`--only <节>` / `--full` / `--with-model`
      · 其余参数原样透传给该节（各节的参数表本来就不同）
      · `--` 之后的整段原样追加给该节——用来解决 `criteria_mutants --only group`
        与聚合层 `--only` 同名的问题
    """
    args = list(argv if argv is not None else sys.argv[1:])
    only = None
    full = False
    with_model = False
    keep = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            keep.extend(args[i + 1:])
            break
        if a == "--only" and i + 1 < len(args):
            if only is not None:
                print("!! --only 只能指定一节；节自己的同名参数请写在 -- 之后，例如")
                print("   check_eval.py --only criteria_mutants -- --only group")
                return 2
            only = args[i + 1]
            i += 2
            continue
        if a.startswith("--only="):
            if only is not None:
                print("!! --only 只能指定一节；节自己的同名参数请写在 -- 之后。")
                return 2
            only = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--full":
            full = True
            i += 1
            continue
        if a == "--with-model":
            with_model = True
            i += 1
            continue
        keep.append(a)
        i += 1

    if only is not None and only not in RUNNERS:
        print(f"[!] 没有这一节：{only}（可选：{', '.join(SECTIONS)}）")
        return 2

    if only is not None:
        todo = [only]
    else:
        todo = [s for s in SECTIONS if with_model or s not in MODEL_SECTIONS]
        if with_model:
            print("!! --with-model：ctx 是两跑协议，首跑必红；idempotency 要 8010 + 模型密钥。")

    codes = {}
    for name in todo:
        print(f"[{name}]")
        section_args = list(keep)
        if name == "criteria_mutants" and not full and not section_args:
            section_args = list(MUTANTS_FAST)
        try:
            code = RUNNERS[name](section_args)
        except SystemExit as exc:                    # argparse 不认识参数 → 2
            code = exc.code if isinstance(exc.code, int) else 2
        except Exception as exc:                     # 连不上库 / 脚本自身崩了
            # 不许把「没测成」当 0，也不许当 1：1 是判定失败，2 是这一节没跑出结论。
            print(f"[!] {name} 没测成：{type(exc).__name__}: {exc}", file=sys.stderr)
            traceback.print_exc()
            codes[name] = 2
            continue
        code = 0 if code is None else code           # 老脚本有隐式 None（= 过）
        codes[name] = CODE_MAP.get(name, {}).get(code, code)

    red = [k for k, v in codes.items() if v == 1]
    unrun = [k for k, v in codes.items() if v == 2]
    refused = [k for k, v in codes.items() if v == 3]
    skipped = [s for s in SECTIONS if s not in codes]
    print()
    print(
        f"{len(codes)} 节跑了 / {len(red)} 节红 / "
        f"{len(unrun)} 节未测成 / {len(refused)} 节拒跑"
    )
    if skipped:
        print(f"未跑（谷时档开关）：{', '.join(skipped)}")
    if red:
        print("!! 有违反：" + ", ".join(red))
        return 1
    if unrun:
        print("!! 未测成（不是绿，也不是红）：" + ", ".join(unrun))
        return 2
    if refused:
        print("!! 拒跑（本节明确不给结论）：" + ", ".join(refused))
        return 3
    print("跑到的节全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 放 R3（周期/发布）不是因为它慢（本机 4 s），是因为 `criteria_mutants` 会**改源码再还原**，
# `ctx` / `idempotency` 要模型且默认关。这类不适合进「随手一条命令」，跑挂了会把仓库改坏。
GATE = {
    "label": "评测十一节",
    "judges": [
        "eval_case:axis_boundary",
        "eval_case:axis_completeness",
        "eval_case:dual_rulers",
        "agent_state:state_fields",
        "graph:graph_topology",
        "report:render_contract",
        "memory:summary",
        "criterion:criterion_bindings",
        "criterion:criteria_mutants",
        "graph:ctx",
        "work_order:idempotency",
    ],
    "ring": 3,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 900,
    "mutates": True,
    "prove": "tests.test_check_eval_entry.EntryAggregation.test_any_red_wins",
}
