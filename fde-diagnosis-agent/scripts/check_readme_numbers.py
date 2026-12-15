# -*- coding: utf-8 -*-
"""首页数字闸：README 里写的数，必须能从仓库里现算出来。

## 为什么需要它

2026-12-01 一天之内，首页被写错过五次：用例数 26（实为 27）、单测 603（实为 800）、
工具 8 个（实为 4 个）、白送词 67（实为 60）、已知限制 11 条（实为 21 条），
还有一次把 `kw_rate` 当成「设备事实回指」，宣布了一个并不存在的退步。

共同点：**全都是人写、人看、没人算**。其中两处不是「过期」，是「从来不对」。

所以把首页当成被测对象：每个数字都从报告/目录/测试里现算，逐一比对。
对不上就退出码 1，CI 直接红。

## 它挡得住什么、挡不住什么

挡得住：能机器复算的数（比例、条数、指纹、篇数、耗时）。
挡不住：判断性的说法（「这是 Agent 不是 workflow」「机制比数字可信」）。
后者只能靠人写，所以它不保证首页全对，只保证**数字那部分不再靠记性**。

## 用法

    python -X utf8 scripts/check_readme_numbers.py
    python -X utf8 scripts/check_readme_numbers.py --no-test-count   # 不数测试条数（省 1~2 s）
"""

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]        # fde-diagnosis-agent
REPO = ROOT.parent                                # 仓库根
sys.path.insert(0, str(ROOT))

ROOT_README = REPO / "README.md"
SUB_README = ROOT / "README.md"


def flat(text):
    """去掉所有空白再比：Markdown 表格里的空格不是事实的一部分。

    第一版对账脚本就在这儿误报过：它拿 `336/341=98.5%` 硬匹配，
    而 README 里是 `336/341 = 98.5%`，于是报了 4 项假红，
    差点让人去改本来正确的 README。
    """
    return re.sub(r"\s+", "", text)


def declared_baseline():
    """README 里**点名**的那份基线报告（第一次出现的 report_…json）。

    2026-12-02 21:30 实测的坑：`eval/trials.py --n=3` 的三轮各写一份完整报告
    `report_<ts>_<commit>.json` 到 `eval/` 根目录，命名与手工全量**一模一样**。
    于是三份 k=3 轮次报告按字典序成了"最新报告"，首页的 370.0 s / 13.7 s/条
    被第 3 轮的 397 s / 14.7 s/条顶掉，闸报红——而 README 一个字都没错。

    修法不是再加一串后缀黑名单（`_only` / `_cap` 已经各踩一次），而是换口径：
    **README 自己点名了哪份，就核哪份**。首页写「这一组数字属于哪次跑」这件事
    本来就在正文里明说，闸按声明取数，才不会因为目录里多了一次跑就翻脸。

    退路：README 没点名或点名的文件不在库里，才回到"扫最新"的老逻辑。
    失效条件：若 README 声明了一份已被替换的旧基线，这道闸不会报——那是
    `eval/报告状态.md` 的登记与人工复核管的，不是这里能判的。
    """
    for readme in (ROOT_README, SUB_README):
        try:
            text = readme.read_text(encoding="utf-8")
        except Exception:
            continue
        m = re.search(r"report_2[0-9]{7}_[0-9]{4}_[0-9a-f]{7,}\.json", text)
        if m and (ROOT / "eval" / m.group(0)).is_file():
            return ROOT / "eval" / m.group(0)
    return None


def latest_report():
    # `--only` 验证跑的命名是 `report_YYYYMMDD_HHMM_<commit>_only.json`，它只跑
    # 一两条用例，汇总口径与全量不同。2026-12-02 实测：跑完 `--only=H1` 后，
    # 这份单条报告按字典序成了"最新报告"，README 的 15/15、22.0s、code_hash
    # 全被它带偏，闸直接红——而 README 一个字都没错。
    # 排除 `_only`：验证跑可以随便跑，不该动首页数字。
    # 2026-12-02 再改一次：判重脚本会把同一份 `_only` 报告另存成 `…_only_A/_B`
    # （两次跑撞同一分钟会互相覆盖），`endswith("_only")` 拦不住它们，
    # 结果又是"单条报告按字典序成了最新"。改成 `"_only" not in stem`，
    # 所有由 --only 派生的副本一律不进对账。
    # 排除 `_only` 与 `_cap`：前者是单条验证跑，后者是能力套（另一套口径，
    # 且当前为空——空的更不该冒充"最新全量"）。D-36 拆两套时漏了这一处，
    # 2026-12-02 的 `report_*_cap.json` 按字典序成了"最新报告"，首页 15/15
    # 会被一份 0 条报告顶掉。
    # 第三次（2026-12-02 21:30）：k=3 的三轮报告命名与手工全量相同，同样会顶掉
    # 首页数字。三次同类问题说明黑名单这条路走不通，所以先看 README 点名的那份
    # （见 `declared_baseline`），扫最新只当退路。
    declared = declared_baseline()
    if declared is not None:
        return declared, json.loads(declared.read_text(encoding="utf-8"))
    cands = sorted(
        p for p in (ROOT / "eval").glob("report_2*.json")  # 只认 report_YYYYMMDD_HHMM
        if "_only" not in p.stem and "_cap" not in p.stem
    )
    if not cands:
        raise SystemExit("找不到正式报告（eval/report_YYYYMMDD_HHMM*.json），无法对账")
    p = cands[-1]
    return p, json.loads(p.read_text(encoding="utf-8"))


def current_bank_words():
    """当前题表里 final_keywords 的词总数（现算，不读报告）。

    2026-12-01 发现的盲区：这道闸比的是「README vs 最新报告」，不比「报告 vs
    当前题表」。于是改完三条判据（词 60→69）之后，首页那几行仍然全绿——
    它们和一份跑在改判据之前的报告一致。绿得没错，但绿的不是现在。

    把这两个数并排量出来，时差就变成一行能被看见的字。
    """
    from eval.fixture_scan import _words
    from eval.trajectories import TRAJECTORIES
    return sum(len(_words(t.get("final_keywords"))) for t in TRAJECTORIES)


def report_vs_bank(report_n, bank_n):
    """报告里的词数 vs 当前题表现算：返回 (是否不一致, 提示文本)。

    为什么这里只 warn、不红：
    - 改词表之后不跑全量是合法中间态（全量约 345 s，只在夜间谷时跑）；
    - 硬红会逼人去改报告里的数来"对齐"，而那正是这套闸存在的理由。
    所以让 CI 每次把它打出来，让"首页数字滞后一拍"这件事一直可见。

    失效条件：如果这个 warn 跨过了一次全量还在，说明全量一直没跑——
    那时该红的是「27×3 未跑」这条欠账，不是这里。
    """
    if not report_n or bank_n is None:
        return False, ""
    if int(report_n) == int(bank_n):
        return False, ""
    return True, (f"报告里的关键词总数 {report_n} 与当前题表现算 {bank_n} 不等："
                  f"改过 final_keywords 但还没重跑全量。首页的词数与白送比例会滞后一拍，"
                  f"跑一次全量后自动对齐。")


def _per_row_sum(rs, path, default=0):
    """从逐条明细里加总某个嵌套字段（老报告没有汇总字段时的兜底）。"""
    total = 0
    for r in rs:
        node = r
        for k in path:
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(k)
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            total += int(node)
    return total


def collect(rep):
    """把首页可能引用的每个数都从报告里现算出来。"""
    s = rep["summary"]
    rs = rep["results"]
    meta = rep["meta"]

    def pick(key, path=None, agg=None):
        """summary 有就用；没有就从明细加总（并记住这次是兜底算的）。"""
        if key in s and s[key] is not None:
            return s[key], False
        if agg is not None:
            return agg, True
        return _per_row_sum(rs, path or []), True

    n, _ = pick("n")
    ok, _ = pick("semantic_ok")
    hit, _ = pick("cite_hit")
    qty, _ = pick("cite_qty")
    cover, _ = pick("cite_cover")
    derived, _ = pick("cite_derived")
    quote_ok, q1 = pick("quote_ok", ["cite_stats", "quote_ok"])
    quote_bad, q2 = pick("quote_bad", ["cite_stats", "quote_bad"])
    fact_checked, f1 = pick("fact_checked", agg=sum(int(r.get("fact_checked") or 0) for r in rs))
    fact_refs, f2 = pick("fact_refs_n", agg=sum(int(r.get("fact_refs_n") or 0) for r in rs))
    fact_bad, f3 = pick("fact_bad", agg=sum(
        1 for r in rs
        if any((c or {}).get("code") == "fact_unref" for c in (r.get("failure") or []))))
    kw_rate, _ = pick("kw_rate")
    kw_n, _ = pick("kw_n")
    elapsed, _ = pick("elapsed_s")

    kw_rates = [r["kw_rate"] for r in rs if r.get("kw_rate") is not None]
    kw_below = sum(1 for x in kw_rates if x < 1.0)

    fl = (meta.get("scans") or {}).get("fixture_leak") or {}

    return {
        "report": (n, ok, hit, qty, cover, derived, quote_ok, quote_bad,
                   fact_checked, fact_refs, fact_bad, kw_rate, kw_n, kw_below, elapsed),
        "meta": meta,
        "leak": fl,
        "fallback_fields": [k for k, v in
                            (("quote_ok", q1), ("quote_bad", q2),
                             ("fact_checked", f1), ("fact_refs_n", f2), ("fact_bad", f3))
                            if v],
    }


def table_rows(md, section_title):
    """取某个小节里第一张 Markdown 表格的数据行（跳过表头与分隔行）。"""
    m = re.search(r"^##\s*" + re.escape(section_title) + r"(.*?)(?=^##\s|\Z)", md, re.M | re.S)
    if not m:
        return []
    block = m.group(1)
    rows = []
    for line in block.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != 2:
            continue
        if set(cells[0]) <= set("-: "):      # 分隔行
            continue
        if cells[0] in ("指标", "项目"):
            continue
        rows.append((cells[0], cells[1]))
    return rows


def check_table(md, name, expect_by_label):
    """逐行比对：每行值的核心数字串，必须等于现算值。"""
    rows = table_rows(md, "核心数字")
    if not rows:
        return [f"{name}: 找不到「## 核心数字」下的表格"]
    errs = []
    seen = set()
    for label, value in rows:
        seen.add(label)
        if label not in expect_by_label:
            errs.append(f"{name}: 表格出现了未登记的指标行「{label}」（对账表不知道它该怎么算）")
            continue
        for want in expect_by_label[label]:
            if want not in flat(value):
                errs.append(f"{name}: 「{label}」应含 {want}，实际是 {value}")
    for label in expect_by_label:
        if label not in seen:
            errs.append(f"{name}: 表格里缺「{label}」这一行")
    return errs


def count_docs():
    d = ROOT / "docs"
    return len([p for p in d.glob("*.md") if p.name != "00_文档索引.md"])


def count_mutants():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "ccm", ROOT / "scripts" / "check_criteria_mutants.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return len(mod.MUTANTS)


def count_tests():
    """按模块逐个收集用例数，不执行——和 CI 里 `python -m unittest` 用的是同一套发现逻辑。

    不用 loader.discover(绝对路径)：它会要求 start 目录是可导入的包，
    在仓库根跑时还会撞上同名目录，报「Start directory is not importable」。
    """
    loader = unittest.TestLoader()
    total = 0
    for p in sorted((ROOT / "tests").glob("test_*.py")):
        total += loader.loadTestsFromName(f"tests.{p.stem}").countTestCases()
    guard = loader.loadTestsFromName("tests.test_guardrails").countTestCases()
    return total, guard


def ci_stale_counts(ci_text, total):
    """ci.yml 注释里写死的用例数，必须等于现算的条数。

    为什么管到 CI 文件：它的头注释写着「再跑 N 个用例」「在 N 条输出里翻」。
    这个 N 没人核对，于是从 813 一路落后到 832——而那条注释正是用来解释
    「这个 job 的覆盖范围有多大」的。过期注释比没注释更坑：它让人以为闸的
    覆盖面比实际小（或大），而且读的人不会去数。
    """
    import re
    errs = []
    for pat in (r"再跑\s*(\d+)\s*个用例", r"(\d+)\s*条输出"):
        for m in re.finditer(pat, ci_text):
            if int(m.group(1)) != total:
                errs.append(f"ci.yml: 「{m.group(0)}」与实际 {total} 条不符")
    return errs


def main(argv):
    no_tc = "--no-test-count" in argv
    path, rep = latest_report()
    data = collect(rep)

    # 报告与当前题表的时差（只 warn，不红；理由见 report_vs_bank 的注释）
    bank_n = None
    try:
        bank_n = current_bank_words()
    except Exception as e:
        print(f"[warn] 数不出当前题表的词数（{type(e).__name__}: {e}）")
    drift, why = report_vs_bank((data.get("leak") or {}).get("n_words"), bank_n)
    if drift:
        print(f"[warn] {why}")
    (n, ok, hit, qty, cover, derived, quote_ok, quote_bad,
     fact_checked, fact_refs, fact_bad, kw_rate, kw_n, kw_below, elapsed) = data["report"]
    meta = data["meta"]

    def pct(a, b):
        return f"{a / b * 100:.1f}%".replace(".0%", "%") if b else "—"

    expect = {
        "语义正确率": [f"{ok}/{n}"],
        "明确出处率": [f"{hit}/{qty}", pct(hit, qty)],
        "可核验率（含算式复算）": [f"{cover}/{qty}", pct(cover, qty)],
        "未溯源数字": [f"{qty - cover}/{qty}"],
        "引文逐字核对": [f"{quote_ok}处命中", f"{quote_bad}处不符"],
        "设备事实回指": [f"{fact_checked}条", f"{fact_bad}条指不回"],
        "结论要点覆盖": [f"{kw_rate * 100:.1f}%".replace(".0%", "%"), f"{kw_below}条未满"],
        "单次全量耗时": [f"{elapsed}s", f"{elapsed / n:.1f}s/条"],
    }
    expect["单元测试"] = []   # 先登记这一行：数不出来时只要求它存在，不比对值
    guard_want = None
    total = None
    if not no_tc:
        try:
            total, guard = count_tests()
            expect["单元测试"] = [f"{total}条"]
            guard_want = f"{guard}条护栏单测"      # 护栏条数在目录树那段，不在表格里
        except Exception as e:  # 缺依赖时不让整关挂掉，但要显式说出来
            print(f"[warn] 数不出测试条数（{type(e).__name__}: {e}），「单元测试」那一行这次只要求存在")

    axes = ["code_hash", "grader_hash", "cases_hash", "seed_hash"]
    expect["四轴指纹"] = [meta["code_hash"], meta["grader_hash"],
                          meta["cases_hash"], meta["seed_hash"], meta["commit"]]

    errs = check_table(ROOT_README.read_text(encoding="utf-8"), "README.md", expect)
    if total is not None:
        # ci.yml 的注释里也有用例数，一并核对（理由见 ci_stale_counts）
        ci_text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        errs.extend(ci_stale_counts(ci_text, total))

    # 正文里的数字（不在表格里，但同样会被外人核对）
    root_flat = flat(ROOT_README.read_text(encoding="utf-8"))
    fl = data["leak"]
    prose = {
        "白送词数": f"{fl.get('n_words')}个关键词",
        "白送泄漏": f"{fl.get('n_words_leaked')}个能直接从题面抄到",
        "白送比例": f"{fl.get('word_leak_ratio', 0) * 100:.1f}%".replace(".0%", "%"),
        "变异体个数": f"{count_mutants()}次",
        "文档篇数": f"{count_docs()}篇",
    }
    if guard_want:
        prose["护栏单测"] = guard_want
    for name, want in prose.items():
        if want not in root_flat:
            errs.append(f"README.md: 正文应含「{name}」= {want}")

    # 已知的错写法：不许再出现（这些是这次真实犯过的错）
    banned = {
        "67个可疑词": "实为 60（见 meta.scans.fixture_leak.n_words）",
        "漏了4个": "扫描器没有「漏检」这个概念，代码只做命中即报",
        "106篇": "加到 DOC-107 后应为 107 篇",
        "共11条": "子 README 已知限制实为 21 条",
        "25/27": "把 kw_rate 平均误写成通过率；设备事实回指是 fact_checked",
    }
    for bad, why in banned.items():
        for name, txt in (("README.md", root_flat), ("fde-diagnosis-agent/README.md",
                                                    flat(SUB_README.read_text(encoding="utf-8")))):
            if bad in txt:
                errs.append(f"{name}: 出现了已知错写法「{bad}」—— {why}")

    # 子 README 用「必须存在」的方式核对报告类数字（它是叙述式，没有统一表格）
    sub_flat = flat(SUB_README.read_text(encoding="utf-8"))
    must = [f"{ok}/{n}", f"{hit}/{qty}", pct(hit, qty), f"{cover}/{qty}", pct(cover, qty),
            f"{qty - cover}/{qty}", str(elapsed), f"{elapsed / n:.1f}s/条",
            meta["code_hash"], meta["grader_hash"], meta["cases_hash"], meta["seed_hash"]]
    for want in must:
        if want not in sub_flat:
            errs.append(f"fde-diagnosis-agent/README.md: 缺少现算值 {want}")

    print(f"报告: {path.name}（commit {meta['commit']}）")
    if data["fallback_fields"]:
        print(f"提示: {', '.join(data['fallback_fields'])} 不在该报告 summary 里，"
              f"已从逐条明细加总（下一份报告起会直接写进 summary）")
    print(f"核对: 表格 {len(expect)} 项 + 正文 {len(prose)} 项 + 子 README {len(must)} 项"
          f" + 禁写 {len(banned)} 条")

    if errs:
        print("\n不一致：")
        for e in errs:
            print("  -", e)
        return 1
    print("\n一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 7.2 s，
# 留约 8 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "README 数字现算",
    "judges": "readme:numbers",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "README.md",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_gate_rules.CiStaleCountTest.test_stale_number_is_caught",
}
