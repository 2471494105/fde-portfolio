# -*- coding: utf-8 -*-
"""变异表：每条闸都要真的红过一次，才算「证明过自己」。

为什么要有这个文件
------------------
`audit_gates.py` 判「反证句」用的是 docstring 里有没有「反证」/「反例」两个字。
那条判据只测「写没写字」：抄一句话就过，跟这闸到底会不会红没有关系。
2026-12-01 晚的清单是 44 个闸里 10 个有句子、34 个没有——补 34 句人的话，
是给形式判据灌形式答案。

所以把「反证」从一句话变成一次执行：
    ① 在临时副本里把闸要看的东西弄坏（只动副本，不动工作区）；
    ② 跑那条闸，它必须退出非零；
    ③ 同一份副本不改之前先跑一次，必须是绿的（控制组）。
只有 ②③ 同时成立，这条闸才算「证明过」。

控制组不能省。少了它，一条本来就常红的闸（比如环境坏了）会被记成
「反证成功」——那是把故障当证据。

三个坑，都在这里拦
------------------
1. **替换串没匹配上**：`str.replace` 匹配不到时静默返回原文，闸于是照样绿，
   看起来像「弄坏了它也不红」。本文件每个 mutate 函数都自己断言「内容变了」，
   变了才继续；没变就当场 raise，报「变异没落到文件上」。
2. **闸红在别的地方**：控制组只保证「不改时绿」，不保证「改了就因为这件事红」。
   所以每条还带 `stdout_has`——红的时候必须打出预期的那个词，否则算没证明。
3. **在真实工作区里弄坏**：绝不在仓库里改。副本建在系统临时目录，退出时删。

第四个坑：控制组不可能是绿的
----------------------------
`time_alignment` 这类闸对着真实数据，而真实数据本身就是错的（工单 1 月、缺陷 4 月、
告警 6 月，消费面 11-18~12-01，五个时间线互不重叠）。控制组永远红，于是
「变异后也红」什么都没证明——它可能红在数据上，也可能红在任何别的地方。

所以条目可以带 `pre`：**先把副本修成绿的**（换一张跟参考线自比的表，必然 100% 落入窗口），
控制组因此成立，再拿 touch 把它弄坏。pre 和 touch 都记进 `touched`，一起还原；
pre 没落到文件上同样当场 raise。

代价必须写出来，不然这条会被读成「它已经证明自己会响」：
- 它证明的是**判定逻辑会红**，不是**当前数据会让它红**。后者由闸每个真实轮次的
  输出自己回答，且当前答案是「会，三张 disjoint」。
- 它用的是改登记表、不是改库。「库读不出来时会不会红」不在这条变异的射程内，
  那条由 `unmeasured` 分支和 tests/test_time_alignment.py 的纯函数用例管。

覆盖边界（写出来，免得「表里有 N 条」被读成「N 个闸都安全」）
- 只证明「能被这条变异弄红」，不证明「能抓住所有缺陷」——一张变异表不是
  完备性证明，它是「至少有一种坏法它会叫」。
- 需要库 / 需要 8010 / 需要模型 key 的闸（`check_data_contract`、
  `verify_patrol`、`check_db_floor` 等）在副本里跑不出真结论，本表**不收**，
  由 `audit_gates` 单独计为「需环境，未证」，不混进分子。
- 副本只拷仓库文件，不拷 `.git`/`venv`/`__pycache__`；闸若依赖这些路径会失败，
  那是闸自己的问题，不是表的问题。

反证（这张表自己怎么被证明会红，真跑过）
--------------------------------------
把 `TABLE` 里任意一条的 `stdout_has` 改成一个不会出现的词（如 `zzz-不会出现`），
→ 该条红，报「红了，但没说 expected」。把某条的 mutate 换成不改内容（直接
`return []`）→ 红，报「变异没落到文件上」。两步都在 2026-12-01 晚真跑过。

用法
----
    python -X utf8 scripts/prove_gates.py              # 跑全表
    python -X utf8 scripts/prove_gates.py --list       # 只列条目
    python -X utf8 scripts/prove_gates.py --only dual  # 按子串挑
    python -X utf8 scripts/prove_gates.py --keep       # 留着副本给人看
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent

# 副本里不要的东西：版本库、虚拟环境、缓存、构建产物。
# 失效条件：哪天某条闸开始依赖 .git 里的东西（比如读 commit 号），
# 这里就会把它弄红——那时要显式把需要的那一小块拷进来，不是把整个 .git 拷进来。
_SKIP = {".git", "venv", "__pycache__", ".idea", ".pytest_cache",
         "node_modules", "chroma_db", "dist", "build", ".mypy_cache"}


def _mutate_text(path: Path, pattern: str, repl, what: str) -> None:
    """按正则改一处文本，并断言真的改动了。

    这就是「str.replace 静默不改」那个坑的补丁：改完立刻比一遍，
    没变就 raise。没有这一步，一次没匹配上的变异会被读成「闸抓不住缺陷」。
    """
    text = path.read_text(encoding="utf-8")
    new, n = re.subn(pattern, repl, text, count=1)
    if n != 1 or new == text:
        raise RuntimeError(f"变异没落到文件上（{what}）：{path.name} 里找不到 {pattern!r}")
    path.write_text(new, encoding="utf-8", newline="\n")


# ---- 变异函数：每个只负责把一处改成「明显该红」的样子 -------------------
# 全部用正则/结构改，不写死当前数字：写死 114 篇的话，文档加到 115 篇这天
# 变异就静默失效——那时红的是表，而不是被证明的闸。

def _under_proof(root: Path, rel: str, name: str):
    """从**副本**里加载一个口径模块，返回它。

    用 `importlib` 按文件路径加载，而不是 `sys.path` + `import`：后者会命中真仓里
    已经导入的同名模块，常量 `ROOT` 指向真仓，变异就会落到工作区上。
    常量由模块自己的 `__file__` 推出，因此这里拿到的路径天然指向副本。
    """
    spec = importlib.util.spec_from_file_location(name, root / "fde-diagnosis-agent" / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _declared_baseline(root: Path) -> Path:
    """README 点名的那份基线报告（口径在 `check_readme_numbers`，这里不抄正则）。"""
    mod = _under_proof(root, "scripts/check_readme_numbers.py",
                       "check_readme_numbers_under_proof")
    p = mod.declared_baseline()
    if p is None:
        raise RuntimeError("README 没点名任何基线报告，这条变异没有落点")
    return p


def _living_doc(root: Path, suffix: str) -> Path:
    """活文档里以 `suffix` 结尾的那一份（口径在 `check_docs.DR_LIVE`，这里不抄文件名）。"""
    mod = _under_proof(root, "scripts/check_docs.py", "check_docs_under_proof")
    sub = root / "fde-diagnosis-agent"
    for name in mod.DR_LIVE:
        if not name.endswith(suffix):
            continue
        for cand in (sub / name, sub / "docs" / name):
            if cand.is_file():
                return cand
    raise RuntimeError(f"DR_LIVE 里没有以 {suffix} 结尾的活文档，这条变异没有落点")


def mut_series_partition_back(root: Path) -> list[str]:
    """把中控台的 SQL 退回单列分区：身份闸必须当场红。

    S5 的第一条「文件级」变异体：不改闸、不改测试，只改**被判的那份源码**。
    它验的是「闸真的盯着源码」，而不是「闸的判据自己会不会红」——后者由 prove 字段管。
    """
    p = root / "fde-diagnosis-agent" / "app" / "ds" / "board.py"
    text = p.read_text(encoding="utf-8")
    # 拼出这两个词而不是写整句：`check_series_identity` 会扫 `scripts/**/*.py`，
    # 变异函数里若出现完整的坏写法，它会被自己的台架判红（第一次跑就是这么红的）。
    two_col = "PARTITION BY " + "check_id, coalesce(dataset, '')"
    one_col = "PARTITION BY " + "check_id"
    new, n = re.subn(re.escape(two_col), one_col, text, count=1)
    if n != 1 or new == text:
        raise RuntimeError(f"变异没落到文件上（单列分区）：{p.name} 里找不到两列分区")
    p.write_text(new, encoding="utf-8", newline="\n")
    # 台架靠这个清单判「变异真的落地了」，并且 finally 会拿它按「相对仓根」还原副本；
    # 返回绝对路径的话还原那一步会去找 root/绝对路径，直接 PermissionError。
    return [str(p.relative_to(root))]


def mut_docs_index_drop_one(root: Path) -> list[str]:
    """索引标题的篇数减 1：表格行数与 docs 文件数都对不上，必须红。"""
    p = root / "fde-diagnosis-agent" / "docs" / "00_文档索引.md"
    _mutate_text(p, r"(## docs/（)(\d+)( 篇）)",
                 lambda m: f"{m.group(1)}{int(m.group(2)) - 1}{m.group(3)}",
                 "索引篇数 -1")
    return ["fde-diagnosis-agent/docs/00_文档索引.md"]


def mut_readme_unit_tests(root: Path) -> list[str]:
    """首页「单元测试」那一行的条数 -1：与现数的条数不符，必须红。"""
    p = root / "README.md"
    _mutate_text(p, r"(\| 单元测试 \| )(\d+)( 条)",
                 lambda m: f"{m.group(1)}{int(m.group(2)) - 1}{m.group(3)}",
                 "README 单测条数 -1")
    return ["README.md"]


def mut_coverage_short_reason(root: Path) -> list[str]:
    """把「无班次」的理由缩成「暂不接」：进这张表等于关掉一条监测，必须红。

    挑 `time_alignment` 而不是 `data_health`：它是真实事故那只（`#15` 挂了 171 小时），
    改它的理由最像「有人想快点把告警压掉」——这正是这道闸要拦的动作。
    """
    p = root / "fde-diagnosis-agent" / "app" / "ds" / "coverage.py"
    _mutate_text(p, r'("time_alignment":\s*)(?:"[^"]*"\s*)+,',
                 lambda m: f'{m.group(1)}"暂不接",',
                 "无班次理由缩成两个字")
    return ["fde-diagnosis-agent/app/ds/coverage.py"]


def mut_lock_out_of_range(root: Path) -> list[str]:
    """锁里的 openai 推到声明上界之外（`>=3.51.0,<4` → 锁写 4.1.0）。

    挑 openai 不挑别的：它的版本是三段纯数字，改成 `4.1.0` 只触发"区间外"那一条，
    不会撞上 `check_lock.py` 里"非数字段退 3"的分支。变异要落在**判据**上，
    落在解析器上就只能证明解析器会报错，证明不了闸认得这个错。
    """
    p = root / "fde-diagnosis-agent" / "requirements.lock.txt"
    _mutate_text(p, r"(?m)^openai==\S+$", lambda m: "openai==4.1.0", "锁里 openai 推过上界")
    return ["fde-diagnosis-agent/requirements.lock.txt"]


def mut_egress_unregistered_meta(root: Path) -> list[str]:
    """往入库报告的 meta 里塞一个 `operator_phone`——F-16 的坏法本身。

    为什么不改白名单而去改报告：改白名单只能证明"表少了会红"，那是判据 5（死名单）
    的地盘；F-16 要防的是**产物多长了一个字段**。所以变异必须长在产物那一侧。

    为什么挑这份：原先写死 `report_20261204_2241_544e74b.json`（"入库报告里最新的一份"）。
    2026-12-13 全表复跑证明这个理由会过期：跑批一旦换点名，这份旧报告就成了"没人看的
    文件"，变异落上去控制组绿、变异后也绿。现在按 `declared_baseline()` 取——口径只一处。

    值故意写成真手机号：这样它会同时撞上判据 3。锚仍取 `operator_phone`，
    因为键名是这道闸独有的信号，命中"手机号"三个字的路径太多，锚不稳定。
    """
    p = _declared_baseline(root)
    _mutate_text(
        p,
        r'("meta"\s*:\s*\{)',
        lambda m: m.group(1) + '\n  "operator_phone": "13812345678",',
        "meta 里加未登记键 operator_phone",
    )
    return [str(p.relative_to(root))]


def mut_baseline_partial(root: Path) -> list[str]:
    """把基线报告的 `evaluated` 从 27 改成 5——**拿子集冒充全量**。

    这是 F-18 在本项目里的具体坏法，不是假想：`--only=H1` 跑完写出的报告，
    文件名与手工全量一模一样，只差 `meta.evaluated` 这一个数（`check_readme_numbers`
    的注释里记着 2026-12-02 两次被它顶掉首页数字）。

    为什么改 `evaluated` 而不是改 `scope`：`scope` 是"声明"，`evaluated` 是"事实"。
    声明与事实打架时，闸要能自己发现；只改声明（subset）证明的是闸认得那个字符串，
    改事实证明的是闸真去数了条数。

    为什么不再写死文件名（2026-12-13 全表跑出来的 rot）：这条证原先钉在
    `report_20261204_2241_544e74b.json` 上，而闸读的是 README **点名**的那份；
    点名文件换了之后，变异改的是一份没人看的旧报告，闸照样绿——证还在，被测对象
    已经飘走了。现在按 `check_readme_numbers.declared_baseline()` 同一口径取，
    口径仍然只有一处（不许在这里再抄一遍正则）。
    失效条件：README 不再点名任何 `report_2*.json` 时，这里会 raise，台架记 FAIL，
    那是对的——没有点名基线，这道闸本来就无从证明。
    """
    scripts = root / "fde-diagnosis-agent" / "scripts"
    spec = importlib.util.spec_from_file_location(
        "check_readme_numbers_under_proof", scripts / "check_readme_numbers.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)          # 常量由 __file__ 推出，因此指向副本而不是真仓
    p = mod.declared_baseline()
    if p is None:
        raise RuntimeError("README 没点名任何基线报告，这条变异没有落点")
    _mutate_text(p, r'("evaluated":\s*)(\d+)',
                 lambda m: m.group(1) + str(min(5, int(m.group(2)) - 1)),
                 "基线只跑 5 条")
    return [str(p.relative_to(root))]


def mut_topology_dead_key(root: Path) -> list[str]:
    """把 ROUTE_PLAN 里那条已经删掉的 finalize 死键加回去。

    这就是 2026-12-02 拓扑闸第一次运行时抓到的真实形态：`route_after_plan` 的
    return 已经改成 "verify"，但声明层面那条路还开着——谁把 return 改回去都不会红。
    不变量 3（声明 == 实现）必须当场叫，否则它只是句口号。
    """
    p = root / "fde-diagnosis-agent" / "app" / "graph" / "build.py"
    _mutate_text(
        p,
        r'(ROUTE_PLAN = \{"act": "act", "check": "check")',
        lambda m: m.group(1) + ', "finalize": "finalize"',
        "ROUTE_PLAN 加回 finalize 死键",
    )
    return ["fde-diagnosis-agent/app/graph/build.py"]


def mut_axis_boundary_registry_back(root: Path) -> list[str]:
    """把判据字面量登记册加回尺子轴——D-27 的原始形态。

    `eval/criterion_literals.py` 不参与 judge()，改它不该动 grader_hash。
    加回 GRADER_FILES，轴分界线闸必须当场叫；否则这份账本又会变成
    "改一个时点就让基线不可比"。
    """
    p = root / "fde-diagnosis-agent" / "app" / "meta.py"
    _mutate_text(
        p,
        r'(GRADER_FILES = \(\n    "eval/run_eval\.py",)',
        lambda m: m.group(1) + '\n    "eval/criterion_literals.py",',
        "把 criterion_literals 加回 GRADER_FILES",
    )
    return ["fde-diagnosis-agent/app/meta.py"]


def mut_axis_overlap_unregistered(root: Path) -> list[str]:
    """清空诊断轴重叠的 allowlist——D-84 的原始形态。

    `app/graph/prompts.py` 同时在 code（可比性）与 prompt（诊断）两根轴上，
    是刻意的：prompt 变了模型看到的东西就变，基线必须作废（`meta.py` 写明
    「prompt_hash 变 ⇒ code_hash 必变」）。

    把理由删掉之后，这个重叠就没有人解释得清——闸必须报不变量4，
    而不是沉默地把它当成「没登记」。清空整个 dict 而不是删一项，
    是为了让不变量5（理由腐烂）不跟着响：只该有一条红。
    """
    p = root / "fde-diagnosis-agent" / "scripts" / "check_eval.py"
    _mutate_text(
        p,
        r"(?s)(AXIS_OVERLAP_OK = \{).*?(\n\}\n)",
        lambda m: m.group(1) + m.group(2),
        "清空 AXIS_OVERLAP_OK",
    )
    return ["fde-diagnosis-agent/scripts/check_eval.py"]


def mut_dual_ruler_reinstate(root: Path) -> list[str]:
    """给 I3 注回一组措辞尺：结构尺与措辞尺讲同一件事，必须红。

    这就是 DOC-113 撤掉的那一行。注回去等于把修法回滚，闸应该当场叫。
    """
    p = root / "fde-diagnosis-agent" / "eval" / "trajectories.py"
    _mutate_text(
        p,
        r'(\n\s*"expect_unknown": \["device_not_found"\],)',
        lambda m: m.group(1) + '\n        "final_keywords": [["不在台账", "查无此设备"]],',
        "I3 注回措辞尺")
    return ["fde-diagnosis-agent/eval/trajectories.py"]


def _mutate_json(root: Path, rel: str, pick, what: str) -> list[str]:
    """改夹具里的一个期望值：判据对不上期望，必须红。"""
    p = root / rel
    data = json.loads(p.read_text(encoding="utf-8"))
    if not pick(data):
        raise RuntimeError(f"变异没落到文件上（{what}）：夹具里找不到可改的期望值")
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    return [rel]


def mut_verdict_expect_rate(root: Path) -> list[str]:
    """把一条结论夹具的期望 kw_rate 改成一个必然不等于实测的值。"""
    def pick(data):
        for c in data["cases"]:
            exp = c.get("expect") or {}
            v = exp.get("kw_rate")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                # 0.0 与 1.0 互换：不管实测是哪个，都必然不等
                exp["kw_rate"] = 0.0 if v else 1.0
                return True
        return False
    return _mutate_json(root, "fde-diagnosis-agent/eval/fixtures/verdict_cases.json",
                        pick, "结论夹具期望 kw_rate")


def mut_criteria_expect_stat(root: Path) -> list[str]:
    """把一条引用夹具的期望计数 +1：实测计数不变，必须红。"""
    def pick(data):
        for c in data["cases"]:
            exp = c.get("expect") or {}
            for k in ("qty", "cited_ok", "multi_ok"):
                v = exp.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    exp[k] = v + 1
                    return True
        return False
    return _mutate_json(root, "fde-diagnosis-agent/eval/fixtures/criteria_cases.json",
                        pick, "引用夹具期望计数")


def mut_render_items_dropped(root: Path) -> list[str]:
    """让渲染层把 items 丢掉：正文少内容，check_render_contract 必须红。

    这就是 A4 第 2 轮的真实形态（契约合法、正文缺）。改成空串而不是删行，
    是为了让源码扫描那条也红——两条判法各有各的失败面。
    """
    p = root / "fde-diagnosis-agent" / "app" / "graph" / "claims.py"
    _mutate_text(p, r'items_txt = _fmt_items\(c\.get\("items"\)\)',
                 'items_txt = ""  # 变异：丢掉 items', "渲染丢 items")
    return ["fde-diagnosis-agent/app/graph/claims.py"]


def mut_meta_neg_emptied(root: Path) -> list[str]:
    """清空元否定表：H2 真实句会被判死，check_verdict 必须红。

    验的是「豁免不是装饰」——豁免一旦被删，那条曾误杀的真实句立刻回到
    "答反了"的判定里，reversed 期望 [] 与实际对不上。
    """
    p = root / "fde-diagnosis-agent" / "eval" / "conclusion_rules.py"
    _mutate_text(p, r"(_META_NEG = \()([^)]*)(\))",
                 lambda m: m.group(1) + m.group(3), "清空 _META_NEG")
    return ["fde-diagnosis-agent/eval/conclusion_rules.py"]


def mut_state_field_unregistered(root: Path) -> list[str]:
    """往 State 加一个哪儿都没登记的字段——第 13 个字段的原始形状。

    这就是 D-6 描述的那件事：新字段既不在 RESET_EACH_TURN，也没有 reducer，
    也没人登记它是某个节点的唯一写入者。运行期它只是 dict 里多一个键，
    所有指标全绿；只有字段归属闸能在这个时刻叫一声。
    """
    p = root / "fde-diagnosis-agent" / "app" / "graph" / "state.py"
    _mutate_text(
        p,
        r"(    svc_fail: str\n)",
        lambda m: m.group(1) + "    probe_unregistered: int\n",
        "State 加一个没登记的字段",
    )
    return ["fde-diagnosis-agent/app/graph/state.py"]


def mut_understand_drops_key(root: Path) -> list[str]:
    """把 understand 的 return 里 'intent_conf' 删掉 —— "登记了但没写"的形状。

    这是 `SINGLE_WRITER` 判据 4 守的东西：字段还挂在登记册上，写入它的节点
    却已经不写它了。真实版本不会删这一行，而是加一条早退 return 少写几个键；
    静态闸看不出"哪条分支会不会走"，只能看出"整个函数体里还有没有这个键"。
    所以变异必须把这个键从**所有** return/赋值里删掉——只删一处它仍会绿，
    这不是闸弱，是这条判据的已知上限（写在 check_state_fields.py 的局限里）。
    """
    p = root / "fde-diagnosis-agent" / "app" / "graph" / "nodes.py"
    _mutate_text(
        p,
        r'\n        "intent_conf": conf,',
        "",
        "understand 的 return 删掉 intent_conf",
    )
    return ["fde-diagnosis-agent/app/graph/nodes.py"]


def mut_state_field_dup_owner(root: Path) -> list[str]:
    """把一个已有单一写入者的字段也塞进 RESET_EACH_TURN——两个机制都在管它。

    判据 2 守的是"一个字段只能有一个归属"。真实版本不会给 device_id 加进
    reset 表，而是某个字段既登记了写入者、又悄悄有了 reducer；两者形状一样：
    两个机制都在改它，改一个忘一个就是静默分叉。
    """
    p = root / "fde-diagnosis-agent" / "app" / "graph" / "state.py"
    _mutate_text(
        p,
        r'(RESET_EACH_TURN = \{\n    "steps": 0,)',
        lambda m: m.group(1) + '\n    # 变异：给它加第二套机制\n    "device_id": "",',
        "reset 表里加 device_id",
    )
    return ["fde-diagnosis-agent/app/graph/state.py"]


def mut_axis_completeness_d40_back(root: Path) -> list[str]:
    """把 mock_qms/server.py 从行为轴里删掉——就是 D-4 没修的那个状态。

    它决定 W3 的建单判决（幂等键含不含日期、去重 WHERE 的状态黑名单、
    返回体 code 那套 200+业务码陷阱），删掉这一行之后，改它四个指纹一格不动。
    轴完整性闸必须当场点名，否则这道闸等于没装。
    """
    p = root / "fde-diagnosis-agent" / "app" / "meta.py"
    _mutate_text(p, r'\n    "mock_qms/server\.py",', "",
                 "把 mock_qms/server.py 从 BEHAVIOR_FILES 删掉")
    return ["fde-diagnosis-agent/app/meta.py"]


def mut_axis_whitelist_reason_blank(root: Path) -> list[str]:
    """把白名单里一条理由清空——"懒得写"是白名单腐化的起点。

    判据 2 守的只有「非空」，拦不住「写得漂亮但不对」。这个上限写在
    check_eval.py 的 axis_completeness 节的局限里；但「连写都不写」必须拦。
    """
    p = root / "fde-diagnosis-agent" / "scripts" / "check_eval.py"
    _mutate_text(p, r'"app/ds/base\.py":\n(?:        "[^"]*",?\n)+',
                 '"app/ds/base.py": "",\n', "清空白名单理由")
    return ["fde-diagnosis-agent/scripts/check_eval.py"]


def mut_axis_whitelist_phantom(root: Path) -> list[str]:
    """往白名单塞一条永远走不到的路——白名单变成垃圾桶。

    判据 3 守的是"白名单不许当仓库"：进了白名单的文件必须真的在评测链上，
    否则它挡住的是一条不存在的路径，而真正的漏项仍在链上没人管。
    """
    p = root / "fde-diagnosis-agent" / "scripts" / "check_eval.py"
    _mutate_text(p, r"(OFF_AXIS = \{\n)",
                 lambda m: m.group(1) + '    "app/ghost.py": "永远不用，先记着",\n',
                 "白名单加一条不存在的路径")
    return ["fde-diagnosis-agent/scripts/check_eval.py"]


def mut_ledger_status_flip(root: Path) -> list[str]:
    """反证用：标题说「已修」，状态行翻回「未做」。

    选 D-16 而不是 D-7：D-16 的状态行里带 commit 短号 `cd79bc9`，全仓库只此一处，
    正则不会误伤旁的行；换 D-7 那句会被 §22.2 的正文重述撞上（正文里也抄了一遍）。

    副本里没有 `.git`（`_SKIP` 里排除了它），所以判据 3 是「未看守」的——
    这条变异只许走判据 1。走成判据 3 就等于没验到「标题与状态行自相矛盾」这件事。

    落点按 `DR_LIVE` 取（活文档换了名字，闸和变异一起跟着换），不再写死文件名。
    """
    p = _living_doc(root, "待做总表.md")
    _mutate_text(p, r"\| 状态 \| \*\*已修（2026-12-02，`cd79bc9`）\*\*",
                 "| 状态 | **未做**", "已修条目的状态行翻回未做")
    return [str(p.relative_to(root))]


def mut_summary_drops_injection(root: Path) -> list[str]:
    """让 `_plan_notes` 不再把跨轮摘要写进提示。

    summary 这条闸到 2026-12-03 才第一次真正跑通：在此之前它的调用点还停在被测函数
    的旧签名上（`used=[]` 喂给一个收 int 的参数），每次都崩在 TypeError。
    一条从没红过的闸和一条不存在的闸，在"它到底能不能拦住"这句话上没有区别，
    所以这里补它的第一次反证。
    """
    p = root / "fde-diagnosis-agent" / "app" / "graph" / "compose.py"
    _mutate_text(p, r'notes\.append\("\[前几轮发生了什么\]\\n" \+ summary\)',
                 'pass  # 变异：摘要不再进提示', "摘要不再注入 prompt")
    return ["fde-diagnosis-agent/app/graph/compose.py"]


def mut_ids_contract_blind(root: Path) -> list[str]:
    """把夹具里第一条的 `locate` 拼成 `locat`：闸必须当场叫「该有 locate 却没有」。

    为什么不再改 `sample.locate_candidates`：那样要连库，而 CI 机器的 `fde_client`
    里没有 `gov_check_run`（表只在本地建过），控制组会红成「副本没有前提」。
    夹具里每行**只给 `locate`、不给旧的 `table` / `ids`**，所以这条变异同时
    证明一件事：闸认的是 `locate` 本身，不是「旧字段碰巧还在」。
    """
    p = root / "fde-diagnosis-agent" / "eval" / "ids_contract_fixture.json"
    _mutate_text(
        p,
        r'"locate": \[\s*\{\s*"table": "public\.biz_defect_record"',
        '"locat": [{"table": "public.biz_defect_record"',
        "夹具里 ref_integrity 的 locate 拼成 locat",
    )
    return ["fde-diagnosis-agent/eval/ids_contract_fixture.json"]


def _mutate_broken(root: Path) -> list[str]:
    """反证用：故意什么都不改，验证「没落到文件上」会被抓出来。"""
    return []


# ---- 2026-12-12 S2：权限读数（check_permissions.py）三道变异 --------------
# 三道的共同形状是「静默失效」：控制还在的时候一切照绿，一旦被移走/读错/写回常量，
# 没有任何东西会叫。这道闸的全部价值就是在这三种情况下叫出来。

def mut_permissions_drop_deny(root: Path) -> list[str]:
    """把 `fs.delete` 从 deny 名单里挪走：关键控制被静默移除，必须红。"""
    p = root / "ops" / "permissions.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    deny = data.get("deny") or []
    if "fs.delete" not in deny:
        raise RuntimeError("变异没落到文件上：deny 里本来就没有 fs.delete")
    data["deny"] = [a for a in deny if a != "fs.delete"]
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8", newline="\n")
    return ["ops/permissions.json"]


def mut_permissions_bad_mode(root: Path) -> list[str]:
    """把 mode 改成枚举外的值：读不懂的档位必须变 unknown，不许猜成最宽的那一档。"""
    p = root / "ops" / "permissions.json"
    _mutate_text(p, r'("mode":\s*)"[^"]*"', lambda m: f'{m.group(1)}"bypass"',
                 "mode 改成枚举外的值")
    return ["ops/permissions.json"]


def mut_permissions_self_report(root: Path) -> list[str]:
    """往被测代码里写一行权限常量：这次事故的原始形状，闸必须扫得到。"""
    p = root / "fde-diagnosis-agent" / "app" / "meta.py"
    text = p.read_text(encoding="utf-8")
    line = 'MODE = "full_access"  # 变异：把权限写成常量'
    if line in text:
        raise RuntimeError("变异没落到文件上：meta.py 里已经有这一行了")
    p.write_text(text + "\n" + line + "\n", encoding="utf-8", newline="\n")
    return ["fde-diagnosis-agent/app/meta.py"]


def mut_act_judge_bypassed(root: Path) -> list[str]:
    """把 act.py 的「deny/unknown 直接返回」整段短路掉：入口变成只看后面在不在 WIRED。

    这是 S3 最要命的失效形状——闸还在、自检还在跑，但判完不拦。必须红在
    `--selftest` 的「deny 既不执行也不删」那一行上。控制组要绿。
    """
    p = root / "fde-diagnosis-agent" / "scripts" / "act.py"
    # 锚行首四空格：act.py 顶部的说明文字里提到过这一行，裸写法会先改中说明、
    # 代码原样，变异静默失效（本轮第一次跑就是这样：控制组和变异组都绿）。
    _mutate_text(p, r'\n    if d\.effect in \("deny", "unknown"\):',
                 '\n    if False:  # 变异：拒绝分支被短路', "act.py 的拒绝分支短路")
    return ["fde-diagnosis-agent/scripts/act.py"]


# ---- 表 -------------------------------------------------------------------
# gate    闸脚本（相对仓库根）
# args    跑它的参数
# touch   变异函数
# stdout  红的时候必须出现的词（证明它是因为这件事红的）
# why     一句话：这条变异在验什么
TABLE = [
    {
        # S5 第一条文件级变异体：改的是被判的源码（board.py 的 SQL），不是闸、不是测试。
        # 它回答的问题与前 30 条不同——不是「判据会不会红」，是「闸真的盯着源码吗」。
        "name": "series_identity",
        "gate": "fde-diagnosis-agent/scripts/check_series_identity.py",
        "args": [],
        "touch": "mut_series_partition_back",
        "stdout": "自己拼了身份",
        "why": "中控台 SQL 退回单列分区：身份闸必须当场红",
    },
    {
        "name": "docs_index",
        # 2026-12-02 批 A：三道文档闸并成 check_docs.py，一节一条变异。
        # `--only` 让每一节单独当控制组：否则副本没有 .git，账本节会把整入口拉成 3。
        "gate": "fde-diagnosis-agent/scripts/check_docs.py",
        "args": ["--only", "docs_index"],
        "touch": "mut_docs_index_drop_one",
        "stdout": "处不一致",
        "why": "索引标题篇数 -1：三方核对必须当场红",
    },
    {
        # 2026-12-03 批 E：覆盖率闸自己也要被证一次会红。
        # 只挑一节跑（`--only docs.docs_index`），因为副本没有库也没有 .git：
        # 整入口在这里会有一堆"跑不了"，控制组就不绿了——那不是闸坏，是副本缺环境。
        "name": "gate_coverage",
        "gate": "fde-diagnosis-agent/scripts/check_gate_coverage.py",
        "args": ["--only", "docs.docs_index"],
        "touch": "mut_docs_index_drop_one",
        "stdout": "有违反",
        "why": "被判的那一节红，汇总必须叫出来——否则它只是个漂亮的分母",
    },
    {
        "name": "readme_numbers",
        "gate": "fde-diagnosis-agent/scripts/check_readme_numbers.py",
        "args": [],
        "touch": "mut_readme_unit_tests",
        "stdout": "不一致",
        "why": "首页单测条数 -1：数字必须从现算来，不能靠记性",
    },
    {
        # 副本没有 `gov_check_run`，第 4 条（台账归属）在副本上永远「跑不了」，
        # 拿它当控制组必然是 3 而不是 0。所以只证静态三条——`--no-db` 是必要条件，不是偷懒。
        "name": "coverage_declared",
        "gate": "fde-diagnosis-agent/scripts/check_coverage_declared.py",
        "args": ["--no-db"],
        "touch": "mut_coverage_short_reason",
        "stdout": "下限",
        "why": "无班次理由缩成「暂不接」：进表等于关掉一条监测，不说清为什么必须红",
    },
    {
        # 2026-12-12，F-11：锁文件进了仓库三个月没人读，所以这道闸自己也得被证一次。
        # 纯标准库、不连库，副本上直接能跑——控制组绿是"真锁真声明"，变异组把
        # openai 推到 `<4` 之外，红必须出现在"声明和锁必须有一个改"那一句上。
        "name": "lock_selfconsistent",
        "gate": "fde-diagnosis-agent/scripts/check_lock.py",
        "args": [],
        "touch": "mut_lock_out_of_range",
        "stdout": "声明和锁必须有一个改",
        "why": "锁里 openai 推到声明上界之外：静默漂移必须当场被叫住",
    },
    {
        # 纯标准库 + 读 json，不连库，副本上跑判据 1-3（--with-db 那条留本机）。
        # 变异组往入库报告的 meta 塞 operator_phone，红必须出现在那个键名上。
        "name": "egress_fields",
        "gate": "fde-diagnosis-agent/scripts/check_egress_fields.py",
        "args": [],
        "touch": "mut_egress_unregistered_meta",
        "stdout": "operator_phone",
        "why": "出口 meta 里多一个未登记字段：客户数据进产物是这道闸唯一防的东西",
    },
    {
        # 只读 README 与一份 json，不连库。变异组把基线报告的 evaluated 改成 5，
        # 红必须落在"只跑了"那一句上。
        "name": "baseline_full",
        "gate": "fde-diagnosis-agent/scripts/check_baseline_full.py",
        "args": [],
        "touch": "mut_baseline_partial",
        "stdout": "只跑了",
        "why": "拿只跑 5 条的报告当基线：无部署系统里这就是没有金丝雀的意思",
    },
    {
        "name": "dual_rulers",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "dual_rulers"],
        "touch": "mut_dual_ruler_reinstate",
        "stdout": "两把尺子",
        "why": "把 DOC-113 撤掉的措辞尺注回 I3：重复判据必须被点名",
    },
    {
        "name": "verdict_fixture",
        "gate": "fde-diagnosis-agent/eval/check_verdict.py",
        "args": [],
        "touch": "mut_verdict_expect_rate",
        "stdout": "退化",
        "why": "结论夹具期望值改错：判据与期望对不上必须红",
    },
    {
        "name": "render_contract",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "render_contract"],
        "touch": "mut_render_items_dropped",
        "stdout": "没落进正文",
        "why": "渲染层丢掉 items：A4 那一轮的形态，正文缺内容必须被点名",
    },
    {
        "name": "verdict_meta_neg",
        "gate": "fde-diagnosis-agent/eval/check_verdict.py",
        "args": [],
        "touch": "mut_meta_neg_emptied",
        "stdout": "退化",
        "why": "清空元否定豁免：H2 真实句回到判死，漏掉的误杀必须被发现",
    },
    {
        "name": "criteria_fixture",
        "gate": "fde-diagnosis-agent/eval/check_criteria.py",
        "args": [],
        "touch": "mut_criteria_expect_stat",
        "stdout": "退化",
        "why": "引用夹具期望计数 +1：判据空转不能安静通过",
    },
    {
        "name": "graph_topology",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "graph_topology"],
        "touch": "mut_topology_dead_key",
        "stdout": "死键",
        "why": "ROUTE_PLAN 加回 finalize 死键：D-7 上一轮遗留的形态，声明与实现分叉必须当场红",
    },
    {
        "name": "axis_boundary",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "axis_boundary"],
        "touch": "mut_axis_boundary_registry_back",
        "stdout": "不变量3",
        "why": "把判据字面量登记册加回尺子轴：D-27 的形态，不参与 judge() 的账本混进 grader_hash",
    },
    {
        "name": "axis_boundary_overlap",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "axis_boundary"],
        "touch": "mut_axis_overlap_unregistered",
        "stdout": "不变量4",
        "why": "清空诊断轴重叠的 allowlist：D-84 的形态，prompts.py 同时属于 code 与 prompt "
               "却没人写为什么不是豁免（闸只说「重叠」不区分轴的性质，就会把这条刻意设计判成漏登记）",
    },
    {
        "name": "state_fields_new",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "state_fields"],
        "touch": "mut_state_field_unregistered",
        "stdout": "probe_unregistered",
        "why": "往 State 加一个四处都没登记的字段：字段归属闸必须当场点名",
    },
    {
        "name": "state_fields_unwritten",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "state_fields"],
        "touch": "mut_understand_drops_key",
        "stdout": "没有这个键",
        "why": "understand 不再写 intent_conf：登记了却没写，判据 4 必须红",
    },
    {
        "name": "state_fields_dup",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "state_fields"],
        "touch": "mut_state_field_dup_owner",
        "stdout": "一个字段两个归属",
        "why": "reset 表里也塞进 device_id：两个机制都在管同一字段，判据 2 必须红",
    },
    {
        "name": "axis_completeness_d4",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "axis_completeness"],
        "touch": "mut_axis_completeness_d40_back",
        "stdout": "不变量1",
        "why": "把 mock_qms/server.py 从行为轴删掉：D-4 没修的状态，链上文件无归属必须红",
    },
    {
        "name": "axis_completeness_reason",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "axis_completeness"],
        "touch": "mut_axis_whitelist_reason_blank",
        "stdout": "不变量2",
        "why": "清空白名单里的理由：白名单不许空着进",
    },
    {
        "name": "axis_completeness_phantom",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "axis_completeness"],
        "touch": "mut_axis_whitelist_phantom",
        "stdout": "不变量3",
        "why": "往白名单塞一条不存在的路径：白名单不许变成垃圾桶",
    },
    {
        "name": "ledger_self_contradiction",
        "gate": "fde-diagnosis-agent/scripts/check_docs.py",
        "args": ["--only", "ledger_status"],
        "touch": "mut_ledger_status_flip",
        "stdout": "判据1",
        "why": "标题说已修、状态行翻回未做：同一节里两个答案必须点名",
        # 副本里没有 `.git`（_copy_repo 的 _SKIP），账本闸的判据 3 只能报「未看守」→ 退出码 3。
        # 允许 3 是有代价的：这条变异从此只证判据 1。判据 3 的证在另一个地方——
        # tests/test_ledger_status.py 的 test_status_notdone_but_commit_mentions_is_red 喂假 commit 验它。
        # 别再往这条上加别的判据，除非副本开始带 .git（那会连带影响其余 15 条的控制组）。
        "allow_control_rc": 3,
    },
    {
        "name": "doc_refs_out_of_range",
        "gate": "fde-diagnosis-agent/scripts/check_docs.py",
        "args": ["--only", "doc_refs"],
        "touch": "mut_doc_refs_out_of_range",
        "stdout": "行号越界",
        "why": "往文档末尾加一句指向 nodes.py 第 99999 行的话：带行号的引用必须落得住",
    },
    {
        "name": "hygiene_secret_in_tree",
        "gate": "fde-diagnosis-agent/scripts/check_repo_hygiene.py",
        "args": [],
        "touch": "mut_hygiene_secret",
        "stdout": "密钥样式",
        "why": "往被跟踪的文档里塞一行 sk- 样式的假密钥：仓库卫生闸必须当场叫",
        # 副本没有 .git（_copy_repo 的 _SKIP），`git ls-files` 拿不到 → 判据 1/4 停在「未看守」，
        # 退出码 3。所以这条变异只证判据 2（纯文件扫描）。判据 1 的证在
        # tests/test_repo_hygiene.py 里喂假 ls-files 输出。
        "allow_control_rc": 3,
    },
    {
        "name": "summary_drops_injection",
        "gate": "fde-diagnosis-agent/scripts/check_eval.py",
        "args": ["--only", "summary"],
        "touch": "mut_summary_drops_injection",
        "stdout": "摘要没有进 prompt",
        "why": "摘要不再注入提示：这条闸 2026-12-03 前一直崩在调用点过期，从没红过一次",
    },
    {
        # 2026-12-04：第十五节落地时它天然是红的（真实数据五个时间线互不重叠），
        # 控制组不可能绿。所以这条带 pre：先把副本改成自比表修绿，再变异成三个月前的工单。
        # `--no-record` 不能省：那一节默认往真库运行台账写一行，副本跑出来的假 fail
        # 会混进 gate_coverage 读的历史里——比变异本身更容易骗人。
        "name": "time_alignment",
        "gate": "fde-diagnosis-agent/scripts/check_schema.py",
        "args": ["--only", "time_alignment", "--no-record"],
        "pre": "pre_time_alignment_self_compare",
        "touch": "mut_time_alignment_out_of_window",
        "stdout": "错位",
        "why": "自比表换成三个月前的工单：零行重叠必须判 disjoint，不许安静通过",
    },
    {
        # 2026-12-11 K-9：行级定位契约闸。
        # 走 `--fixture` 而不是连库：CI 机器的 `fde_client` 里没有 `gov_check_run`
        # （那张表只在本地建过），连库的控制组会红成「副本没有这个前提」，而那不是
        # 闸坏。夹具里两条行只给 `locate`、不给旧的 `table` / `ids`，所以变异改的是
        # 「闸能不能看见 locate 不合契约」，不是「旧字段碰巧还在不在」。
        # stdout 认「该有 locate 却没有」而不是「红」——后者太泛，任何异常都能凑。
        "name": "ids_contract",
        "gate": "fde-diagnosis-agent/scripts/check_ids_contract.py",
        "args": ["--fixture", "fde-diagnosis-agent/eval/ids_contract_fixture.json"],
        "touch": "mut_ids_contract_blind",
        "stdout": "该有 locate 却没有",
        "why": "夹具里 locate 拼成 locat：闸必须叫出「该有 locate 却没有」，否则它只是照着旧字段的形状绿",
    },
    {
        # 2026-12-12 S2：权限读数闸自己也要被证一次会红。
        # 三道变异各对应一种静默失效：关键控制被移走 / 档位读不懂 / 权限被写成常量。
        # 纯标准库 + 读 json，副本上直接能跑，控制组绿是「策略真写着 deny」。
        "name": "permissions_deny_removed",
        "gate": "fde-diagnosis-agent/scripts/check_permissions.py",
        "args": [],
        "touch": "mut_permissions_drop_deny",
        "stdout": "关键动作不在 deny 里",
        "why": "把 fs.delete 移出 deny：关键控制被静默移除必须当场红",
    },
    {
        "name": "permissions_bad_mode",
        "gate": "fde-diagnosis-agent/scripts/check_permissions.py",
        "args": [],
        "touch": "mut_permissions_bad_mode",
        "stdout": "bad-mode",
        "why": "mode 改成枚举外的值：读不懂的读数必须判红，不许猜成最宽的那一档",
    },
    {
        "name": "permissions_self_report",
        "gate": "fde-diagnosis-agent/scripts/check_permissions.py",
        "args": [],
        "touch": "mut_permissions_self_report",
        "stdout": "自述型权限常量",
        "why": "代码里写一行带引号的权限常量：这次事故的原始形状，闸必须扫得到",
    },
    {
        "name": "act_judge_bypassed",
        # S3 的闸：入口先问读数、再动手。这条变异把「问完就返回」短路成
        # 「问完照样往下走」，验的是**拦**而不是**判**。
        "gate": "fde-diagnosis-agent/scripts/act.py",
        "args": ["--selftest"],
        "touch": "mut_act_judge_bypassed",
        "stdout": "[selftest] FAIL",
        "why": "拒绝分支被短路：入口还在跑、还在打印，但已经不再拦任何东西",
    },
    {
        # 2026-12-13 DOC-184：第一次有闸同时读两本登记账（红账 / 覆盖账）。
        # 变异把 time_alignment 改回 fixable+due，而覆盖账仍是 registered——
        # 两本单独自洽、合起来两种说法，正是这次事故的形状。
        # 纯标准库读 JSON，副本上直接能跑；控制组绿是因为两本真的一致。
        "name": "registry_two_ledgers",
        "gate": "fde-diagnosis-agent/scripts/check_registry_consistency.py",
        "args": [],
        "touch": "mut_registry_time_alignment_fixable",
        "stdout": "两种说法并存",
        "why": "红账说要修、覆盖账说不判：改一本忘另一本必须当场红",
    },
]

def mut_doc_refs_out_of_range(root: Path) -> list[str]:
    """往账本末尾加一句"指向 nodes.py 第 99999 行"。

    为什么加在末尾而不是改现有行号：改现有行号要依赖"那一行还在、内容还是那样"，
    文档一改这个变异就静默失效（而失效只表现为控制组和变异组都红/都绿，很难看出来）；
    新增一句只依赖文件还在，判据也只依赖"行号在不在范围内"这一条，永远能触发。

    落点按 `DR_LIVE` 取：活文档换名字时这条证跟着换，不会悄悄落在一份没人读的旧文件上。
    """
    p = _living_doc(root, "待做总表.md")
    text = p.read_text(encoding="utf-8")
    p.write_text(text.rstrip("\n") + "\n\n变异：`app/graph/nodes.py:99999` 指向不存在的一行。\n",
                 encoding="utf-8")
    return [str(p.relative_to(root))]


def mut_hygiene_secret(root: Path) -> list[str]:
    """往一份文档末尾加一行假密钥（`sk-` + 36 位）。

    为什么挑文档而不是代码：代码文件在别的闸里被哈希（`code_hash`），改一下虽然会还原，
    但万一这条变异中途失败，留下的改动会让下一条控制组红在无关的地方。文档只被
    文档类闸读，且这份文档不在任何哈希清单里。
    """
    p = _living_doc(root, "待做总表.md")
    text = p.read_text(encoding="utf-8")
    # 字面量在运行期拼出来：直接写 `sk-xxx` 会让卫生闸把 prove_gates 自己判成泄密现场
    fake = "sk-" + "A" * 32
    p.write_text(text.rstrip("\n") + f"\n\n变异：{fake}\n", encoding="utf-8")
    return [str(p.relative_to(root))]


def _rewrite_time_tables(root: Path, tables: list[dict], what: str) -> list[str]:
    """改 time_alignment 登记表里的被检集合，并断言真的改了。

    不写死任何 id：写成「把 tables[0] 换成 X」的话，登记表哪天调整顺序，
    这个变异就静默落到另一张表上，红/绿都变成运气。
    """
    rel = "fde-diagnosis-agent/data/mapping/time_alignment.json"
    p = root / rel
    doc = json.loads(p.read_text(encoding="utf-8"))
    before = json.dumps(doc.get("tables"), ensure_ascii=False, sort_keys=True)
    after = json.dumps(tables, ensure_ascii=False, sort_keys=True)
    if before == after:
        raise RuntimeError(f"变异没落到文件上（{what}）：tables 与原文一致")
    doc["tables"] = tables
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8", newline="\n")
    return [rel]


def pre_time_alignment_self_compare(root: Path) -> list[str]:
    """前置：把它先修成绿的——只留一张跟参考线同一张表，自己跟自己比。

    为什么需要前置：这条闸对着真实数据，而真实数据就是错位的（工单 1 月、缺陷 4 月、
    告警 6 月 vs 消费面 11-18~12-01）。不对副本做任何处理，控制组必红，
    后面的「变异后也红」就证明不了任何事。

    自比为什么必然 100%：参考窗口就是它自己的 [min,max]，每一行都在里面。
    """
    return _rewrite_time_tables(root, [{
        "id": "rag.defect_logs",
        "dsn": "fde_rag",
        "table": "defect_logs",
        "time_column": "ts",
        "why": "变异前置：参考线自己跟自己比，必然 100% 落在窗口内——用来把这条闸修成绿的控制组。",
    }], "自比表")


def mut_time_alignment_out_of_window(root: Path) -> list[str]:
    """把自比表换成一张三个月前的业务表：与参考窗口零行重叠，必须判 disjoint。

    挑工单而不是别的：`opened_at` 是业务发生时间，不是资产属性——换成
    `md_device`/`light_usage` 这类会被 excluded 的理由挡回来，那测的是登记表，
    不是判定逻辑。工单全在 1 月，跟 11-18~12-01 一行都不沾，是最干净的错位。
    """
    return _rewrite_time_tables(root, [{
        "id": "client.work_order",
        "dsn": "fde_client",
        "table": "biz_work_order",
        "time_column": "opened_at",
        "why": "变异：故意拿一张三个月前的表对今天的窗口",
    }], "错位表")


def mut_registry_time_alignment_fixable(root: Path) -> list[str]:
    """把 `time_alignment` 从 external 改回 fixable + 旧到期日：两本账从此两种说法。

    这就是 2026-12-13 查到的形状——覆盖账已经判 `registered`（不判），红账还挂着
    `due 2026-12-20`（到期即阻断）。改一本忘另一本，两本单独都自洽，合起来错。
    """
    rel = "fde-diagnosis-agent/data/mapping/gate_states.json"
    p = root / rel
    data = json.loads(p.read_text(encoding="utf-8"))
    ent = (data.get("states") or {}).get("time_alignment")
    if not ent:
        raise RuntimeError("变异没落到文件上：gate_states.json 里没有 time_alignment")
    ent.pop("review_by", None)
    ent["state"] = "fixable"
    ent["due"] = "2026-12-20"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    return [rel]


_MUTATORS = {
    "mut_series_partition_back": mut_series_partition_back,
    "mut_docs_index_drop_one": mut_docs_index_drop_one,
    "mut_permissions_drop_deny": mut_permissions_drop_deny,
    "mut_permissions_bad_mode": mut_permissions_bad_mode,
    "mut_permissions_self_report": mut_permissions_self_report,
    "mut_act_judge_bypassed": mut_act_judge_bypassed,
    "mut_summary_drops_injection": mut_summary_drops_injection,
    "mut_readme_unit_tests": mut_readme_unit_tests,
    "mut_coverage_short_reason": mut_coverage_short_reason,
    "mut_lock_out_of_range": mut_lock_out_of_range,
    "mut_egress_unregistered_meta": mut_egress_unregistered_meta,
    "mut_baseline_partial": mut_baseline_partial,
    "mut_dual_ruler_reinstate": mut_dual_ruler_reinstate,
    "mut_verdict_expect_rate": mut_verdict_expect_rate,
    "mut_criteria_expect_stat": mut_criteria_expect_stat,
    "mut_render_items_dropped": mut_render_items_dropped,
    "mut_meta_neg_emptied": mut_meta_neg_emptied,
    "mut_topology_dead_key": mut_topology_dead_key,
    "mut_axis_boundary_registry_back": mut_axis_boundary_registry_back,
    "mut_axis_overlap_unregistered": mut_axis_overlap_unregistered,
    "mut_state_field_unregistered": mut_state_field_unregistered,
    "mut_understand_drops_key": mut_understand_drops_key,
    "mut_state_field_dup_owner": mut_state_field_dup_owner,
    "mut_axis_completeness_d40_back": mut_axis_completeness_d40_back,
    "mut_axis_whitelist_reason_blank": mut_axis_whitelist_reason_blank,
    "mut_axis_whitelist_phantom": mut_axis_whitelist_phantom,
    "mut_ledger_status_flip": mut_ledger_status_flip,
    "mut_doc_refs_out_of_range": mut_doc_refs_out_of_range,
    "mut_hygiene_secret": mut_hygiene_secret,
    "pre_time_alignment_self_compare": pre_time_alignment_self_compare,
    "mut_time_alignment_out_of_window": mut_time_alignment_out_of_window,
    "mut_registry_time_alignment_fixable": mut_registry_time_alignment_fixable,
    "mut_ids_contract_blind": mut_ids_contract_blind,
    "_mutate_broken": _mutate_broken,
}


def proven_gate_names() -> list[str]:
    """表里已经证明过的闸文件名（供 audit_gates 静态读取，不 import）。"""
    return sorted({Path(e["gate"]).name for e in TABLE})


def _run_gate(copy_root: Path, entry: dict, timeout: int = 600) -> subprocess.CompletedProcess:
    """在副本里跑一次闸。

    cwd 设成副本根：闸的 ROOT 由 `__file__` 算，所以它会去看副本里的文件，
    而不是工作区里的——这正是「不改工作区」的关键。
    """
    return subprocess.run(
        [sys.executable, "-X", "utf8", entry["gate"], *entry["args"]],
        cwd=str(copy_root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)


def run_one(copy_root: Path, entry: dict) -> dict:
    """前置（可选）+ 控制组 + 变异组。返回 {name, ok, why_fail, control_rc, mutant_rc}。"""
    res = {"name": entry["name"], "gate": entry["gate"], "ok": False, "why_fail": ""}

    # touched 同时装 pre 与 touch 改过的文件：两者都要还原，否则会污染下一条的控制组。
    touched: list[str] = []
    try:
        pre = entry.get("pre")
        if pre:
            try:
                touched = list(_MUTATORS[pre](copy_root))
            except Exception as exc:
                res["why_fail"] = f"前置失败：{type(exc).__name__}: {exc}"
                return res
            if not touched:
                res["why_fail"] = "前置没落到文件上（控制组因此不可能绿）"
                return res

        ctrl = _run_gate(copy_root, entry)
        res["control_rc"] = ctrl.returncode
        allow = entry.get("allow_control_rc")
        if ctrl.returncode != 0 and ctrl.returncode != allow:
            # 控制组红：副本里的副本本身就不干净，这条变异证明不了任何事
            res["why_fail"] = (f"控制组就红了（退出码 {ctrl.returncode}）："
                               f"{_tail(ctrl)}——先修副本，别拿它当证据")
            return res

        fn = _MUTATORS[entry["touch"]]
        try:
            touched.extend(fn(copy_root))
        except Exception as exc:
            res["why_fail"] = f"变异失败：{type(exc).__name__}: {exc}"
            return res
        # 只看 touch 落在哪儿，不能把 pre 的路径算成「变异落了地」——
        # 那样一次根本没匹配上的变异也会被当成功。
        if len(touched) == (1 if pre else 0):
            res["why_fail"] = "变异没落到文件上（改完内容与原文一致）"
            return res

        mut = _run_gate(copy_root, entry)
        res["mutant_rc"] = mut.returncode
        if mut.returncode == 0:
            res["why_fail"] = f"弄坏了它还是绿的（退出码 0）：{_tail(mut)}"
            return res
        if allow is not None and ctrl.returncode == allow and mut.returncode != 2:
            # 副本本来就「未看守」（退出码 3），变异后还是 3 = 它根本没看见这次改动
            res["why_fail"] = (f"副本未看守（控制组 {ctrl.returncode}），变异后 {mut.returncode}，"
                               f"应为 2（有违反）：{_tail(mut)}")
            return res
        if entry["stdout"] not in (mut.stdout + mut.stderr):
            res["why_fail"] = (f"红了，但没说 expected「{entry['stdout']}」（退出码 {mut.returncode}）："
                               f"{_tail(mut)}")
            return res
        res["ok"] = True
        return res
    finally:
        # 一定要还原：副本是全表共用的，上一条的变异留着会让下一条的控制组
        # 红在一个跟它无关的地方——「控制组就红了」的第一版就是这么来的。
        # pre 与 touch 可能改同一个文件（time_alignment 就是），去重后只还原一次。
        for rel in dict.fromkeys(touched):
            src, dst = REPO / rel, copy_root / rel
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)


def _tail(p: subprocess.CompletedProcess, n: int = 400) -> str:
    txt = ((p.stdout or "") + (p.stderr or "")).strip()
    return txt[-n:] if txt else "（无输出）"


def _copy_repo(dest: Path) -> None:
    def ignore(_dir, names):
        return [n for n in names if n in _SKIP]
    shutil.copytree(REPO, dest, ignore=ignore)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="变异表：每条闸都要真红过一次")
    ap.add_argument("--list", action="store_true", help="只列条目，不跑")
    ap.add_argument("--only", default="", help="按名字子串筛选")
    ap.add_argument("--keep", action="store_true", help="跑完不删副本")
    ap.add_argument("--json", action="store_true", help="机器可读")
    args = ap.parse_args(argv)

    picked = [e for e in TABLE if not args.only or args.only in e["name"]]
    if args.list:
        for e in TABLE:
            print(f"{e['name']:18} {e['gate']}")
            print(f"{'':18} 变异：{e['why']}")
        print(f"\n共 {len(TABLE)} 条（都已证明过：控制组绿 + 变异后红）")
        return 0
    if not picked:
        print(f"!! --only={args.only!r} 一条都没选中，表不背这个锅")
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="prove_gates_"))
    copy_root = tmp / "repo"
    print(f"副本: {copy_root}")
    results = []
    try:
        _copy_repo(copy_root)
        for e in picked:
            r = run_one(copy_root, e)
            results.append(r)
            mark = "OK  " if r["ok"] else "FAIL"
            print(f"[{mark}] {r['name']:18} 控制组={r.get('control_rc')} "
                  f"变异后={r.get('mutant_rc')}  {e['why']}")
            if not r["ok"]:
                print(f"        {r['why_fail']}")
    finally:
        if args.keep:
            print(f"保留副本: {copy_root}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    bad = [r for r in results if not r["ok"]]
    if args.json:
        print(json.dumps({"total": len(results), "failed": len(bad), "rows": results},
                         ensure_ascii=False, indent=1))
    if bad:
        print(f"\n[FAIL] {len(bad)}/{len(results)} 条没证明：这些闸「说自己会红」这件事还不成立")
        return 1
    print(f"\n[OK] {len(results)}/{len(results)} 条：控制组绿、弄坏后红、红在预期的那一处")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
