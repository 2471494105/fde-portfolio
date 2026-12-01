# 这个仓库怎么改：一份给人和给 AI 的同一份规矩

> 规矩不是洁癖。2026-12-01 一天之内，首页（`README.md`）上的数被写错五次——
> 用例 26（实为 27）、单测 603（实为 800，现 809）、工具 8 个（实为 4 个）、
> 白送词 67（实为 60）、已知限制 11 条（实为 21）；还有一次把 `kw_rate`
> 当成「设备事实回指」，宣布了一个不存在的退步。
>
> 那天单测闸、判据闸、契约闸、索引闸**全绿**——因为没有任何一关在看首页。
> 下面每条规矩都对应上面某一次事故。事故编号见 `fde-diagnosis-agent/docs/00_文档索引.md`。

## 一、数字只许现算，不许凭记忆

写进 `README.md` 的每个数，必须先算出来再写；写完由闸再算一遍比对。

```powershell
cd <仓库根>
.\fde-diagnosis-agent\venv\Scripts\python.exe -X utf8 fde-diagnosis-agent\scripts\check_readme_numbers.py
```

它读最新一份 `eval/report_YYYYMMDD_HHMM*.json`、数 `docs/*.md`、数 `tests/` 里的用例、
读 `scripts/check_criteria_mutants.py` 的 `MUTANTS`，逐项比对两份 README。对不上退出码 1。
CI 的 `numbers` job 跑同一条命令。

口径主要是 `summary` 里没有、只能从逐条明细加总的那些（`fact_checked`、`fact_refs_n`、
`quote_ok`）：它们现在也写进 `summary` 了，就是为了不再有人去「找个数顶替」。

**它会打一行 `[warn]`：报告里的词数 ≠ 当前题表。** 那不是故障，是「改过判据、还没重跑全量」
的合法中间态。三条路，没有第四条：

1. 接受它，并在这份 DOC 里写明「报告未重跑、首页数字滞后一拍」；
2. 夜里跑一次全量，warn 自己消失；
3. **不许为了消 warn 去改报告里的数字**——那正是这道闸存在的理由。

失效条件：这行 warn 跨过了一次全量还在，说明全量根本没跑；那时该红的是「27×3 未跑」这条欠账。

## 二、指标的中文定义在代码里，不在嘴里

`fde-diagnosis-agent/eval/metrics_glossary.py` 是唯一来源：每个字段有中文名（≤12 字）、
口径说明、单位，易错项还有 `note`。

- **加一个 summary 字段，必须同时登记它**，否则 `tests/test_metrics_glossary.py` 红。
- 那个测试还有一条反向断言：`kw_rate` 的中文名里不许出现「设备事实」，「设备事实回指」
  只能归 `fact_checked`。它就是把「张冠李戴」变成一条会红的断言。
- 每次解释数字之前先读这份定义，不要即兴编一个说法。

## 三、报红之后，第一个动作是问「是不是尺子坏了」

一天里踩过两次：对账脚本拿 `336/341=98.5%` 硬匹配（README 里是 `336/341 = 98.5%`，表格有空格），
报了 4 项假红；`verify_logs` 的 L7 用裸词子串断言，把 `id="logs-sum"` 改成 `logs-sum-broken` 照样全绿。

所以：**闸报红先查闸，闸报绿先查闸**。新加的闸必须做一次反证（故意弄坏被测对象，
看它会不会红），没有反证的闸不算装好。

## 四、历史数字不许改写成今天的

README 里两类数字要分开处理：

| 类型 | 处理 |
|---|---|
| 声称「当前口径」的 | 必须改成新报告的数 |
| 标了「某日实测」的历史条目（603 条、648 全绿、304/308） | **保留原样**，只在后面补一句「当日口径，现为 N 条」 |

把历史数字改成今天的才是造假——那天的 603 条是真的，改成 800 反而对不上账。

**已经写错的内容不删，标更正。** `DOC-107` 里那段「设备事实回指掉到 25/27」就留着原文加更正说明：
留下错误才能看出错在哪一步，抹掉就只剩一个正确结论。

## 五、留档四层，缺一层就等于没留

1. **Git**：改了什么、为什么这么取舍，写在提交信息里。
2. **`docs/` + 索引**：状态放这儿。索引由 `scripts/check_docs_index.py` 守三方一致。
3. **轨迹**：每次跑带 `commit` / 四轴指纹；报告带 `meta`。
4. **报告**：`eval/report_*.json` 里能逐条看到判据、证据、失败归因。

写文档先跑 `python -X utf8 fde-diagnosis-agent/scripts/check_docs_index.py`，改完再跑一遍。

## 六、常量要写清来源，写不清就标 TODO

阈值、上限、区间（`requirements.txt` 的版本区间、`MAX_STEPS=12`、`TOTAL_BUDGET=300`、
告警阈值 24h）必须注明：约束来自哪里、依据是什么、什么情况下失效。
写不出这三句，就在旁边标 `TODO`，不要留一个孤零零的魔法数字。

## 七、提交前

```powershell
cd fde-diagnosis-agent
.\venv\Scripts\python.exe -X utf8 -m unittest discover -s tests   # 全量单测
.\venv\Scripts\python.exe -X utf8 eval\check_verdict.py           # 动过判据/夹具就跑这个
cd ..
.\fde-diagnosis-agent\venv\Scripts\python.exe -X utf8 fde-diagnosis-agent\scripts\check_readme_numbers.py
.\fde-diagnosis-agent\venv\Scripts\python.exe -X utf8 fde-diagnosis-agent\scripts\check_docs_index.py
```

- 中文路径加 `git -c core.quotepath=false`。
- 只 `git add` 本轮动过的文件，别把 `data/sandbox/from_csv/` 里的临时脏文件带上去。
- 提交信息先写临时文件，再 `git commit -F`。
- 已发布的 tag 不改写。

## 八、禁语

下面这些话说出来就等于把风险藏起来：

- 「准确率 96.3%」——本次口径是 27 条全过，不是 96.3%，也不是稳定性。
- 「基本没问题」——要么给数，要么说没测。
- 「再多跑几轮就能到 100%」——没跑就不推演。
- 「这条不影响主流程」——影响与否由判据说，不由人判。
- 「27/27」旁边必须带「单次，不是稳定性」

## 九、加一道闸之前，先找有没有现成的那道

2026-12-01 又踩了一次：看见首页闸不比对「报告 vs 当前题表」，就动手重新写一遍。
函数早就在脚本里（`current_bank_words` / `report_vs_bank`），连 4 条看守测试都齐了。
多写的那一份不会更可靠，只会让单测从 813 变 817，再逼着去改首页的数。

以后冒出「我要加个检查 / 告警 / 断言」的念头，先搜两遍再动手：

```powershell
Select-String -Path fde-diagnosis-agent\scripts\*.py  -Pattern "词数|bank|drift|warn"
Select-String -Path fde-diagnosis-agent\tests\test_*.py -Pattern "bank|drift|warn"
```

找到了就先用它、先信它；只有它确实没接线（函数写好了但 `main()` 没调）才补接线——
补接线比重写一遍有用，而且不会动单测总数。**「我刚才加了个东西」要先证明它原来不在。**。
