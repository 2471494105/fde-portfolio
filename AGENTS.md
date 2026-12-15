# 这个仓库怎么改：一份给人和给 AI 的同一份规矩

> 规矩不是洁癖。2026-12-01 一天之内，首页（`README.md`）上的数被写错五次——
> 用例 26（实为 27）、单测 603（实为 800；2026-12-01 当天 809）、工具 8 个（实为 4 个）、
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
.\venv\Scripts\python.exe -X utf8 -m unittest discover -s tests   # 全量单测（约 40 秒）
.\venv\Scripts\python.exe -X utf8 scripts\run_gates.py            # 静态闸一把跑（含数据面三道）
```

- **加一道闸，就在它自己文件末尾写 `GATE`（七字段）**——`ring / deps / severity / owner /
  promotion / budget_s / label`。`run_gates.py` 扫目录读门籍，不再维护手写清单；
  没门籍的闸测试直接红（`§二十五`）。
- 它把「没库」记成**未观测（exit 2）**，不记成绿——同 `DOC-185`。
- 原来这里只列了单测 + 三个脚本，数据面三道（认领 / 两本账 / 未来兼容提醒）不在里面，
  2026-12-13 才发现：**清单靠人记，等于没有清单**。先是补了 `run_gates.py`，再是把它
  从「手写清单」改成「闸自报门籍」——同一个病治了两遍，第二遍才治到根。

- 中文路径加 `git -c core.quotepath=false`。
- 只 `git add` 本轮动过的文件，别把 `data/sandbox/from_csv/` 里的临时脏文件带上去。
- 提交信息先写临时文件，再 `git commit -F`。
- 已发布的 tag 不改写。
- `fde-diagnosis-agent/eval/data_health.json` 与 `eval/facts_ledger.json` 是**巡检产物 + 跨轮基线**，不是测试垃圾：单测不写它们（2026-12-12 实测：全量 1916 条前后 `Get-FileHash` 一致），只有 `scripts/data_health.py` 会写（`data_health.json` 每轮覆盖、`facts_ledger.json` 只增不减、滚动 90 条）。
  - 提交时按**一次真实巡检**提交，信息里写巡检时刻与增量（例：「巡检产物入库：2026-12-12 12:00:33，facts_ledger +1」）。
  - 不想留就明确 `git checkout --` 丢掉，并在当日文档写一句「丢弃了 xx 点的巡检产物」——**不许因为「工作区看起来脏」就把基线当噪音静默丢掉**（丢了之后 `facts_drift` 的跨轮比较就断一代）。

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
多写的那一份不会更可靠，只会让单测从 843 变 847，再逼着去改首页的数。

以后冒出「我要加个检查 / 告警 / 断言」的念头，先搜两遍再动手：

```powershell
Select-String -Path fde-diagnosis-agent\scripts\*.py  -Pattern "词数|bank|drift|warn"
Select-String -Path fde-diagnosis-agent\tests\test_*.py -Pattern "bank|drift|warn"
```

找到了就先用它、先信它；只有它确实没接线（函数写好了但 `main()` 没调）才补接线——
补接线比重写一遍有用，而且不会动单测总数。**「我刚才加了个东西」要先证明它原来不在。**

## 十、每条规矩都要能被发现违反

一条规矩如果没人能发现违反，它就不存在。

2026-11-30 整理过 13 条「换 harness 也能用」的 agent 开发规矩，读的是 Anthropic、Claude Code memory、
Cursor rules、AGENTS.md 规范等一手材料——但那 13 条**只停在对话里，没落盘**，后面几天的代码一条也没被它们约束。
原文已无法逐字复原；下面 16 条按同一分组（写 / 取 / 改 / 放 / 验）按「能不能查」重写了一遍。
当时就判为不建议切入的三条（写不在热路径、反思缓冲 1–3 条、平台私有经验值）仍然不写。

| # | 规矩 | 怎么发现违反 | 现状 |
|---|---|---|---|
| 写1 | 写进文档的数必须现算 | 跑 `check_readme_numbers.py`，对不上退出 1 | 有闸 |
| 写2 | 常量写三句：约束从哪来、依据是什么、什么情况下失效；写不出标 `TODO` | `git diff` 里看新增数字旁有没有注释块 | 靠人 |
| 写3 | 一条规矩要落成会红的断言，不落成「大家注意」 | 每条规矩点名对应的测试；没有就标「口头」 | 部分 |
| 写4 | 加机制前先搜现成的（见第九节） | 两条 `Select-String` 先跑，提交信息写「已搜，原不在」 | 靠人 |
| 取1 | 指标定义唯一来源是 `eval/metrics_glossary.py` | `tests/test_metrics_glossary.py` 的覆盖断言 | 有闸 |
| 取2 | 不在词典里的术语＝新词，必须登记 | 同上，还有一条反向断言（`kw_rate` 名字里不许出现「设备事实」） | 有闸 |
| 取3 | 外部说法必须一手来源且能回查（文档名 + 段落），没有就标「口头」 | `docs/` 里的「依据」栏 | 靠人 |
| 改1 | 改一处，先把所有看守列出来逐条核对 | 提交信息里有「连带 N 处」，每处带验证命令 | 靠人 |
| 改2 | 历史数字不改写成今天的；错了保留原文加更正 | `check_readme_numbers.py` 的历史保留规则 + DOC 的更正段 | 半闸 |
| 改3 | 报红先查尺子；新闸必须反证一次（故意弄坏被测对象，看它红） | 闸的测试或 DOC 里有反证记录 | 有先例 |
| 改4 | 一根轴只登记只装该职责的文件；拆模块与修缺陷必须同批 | `check_eval` 不变量1/4/5（D-84，已装）：可比性轴共享即红、诊断轴重叠须登记、理由腐烂也红 | 有闸 |
| 放1 | 四层留档：Git 说取舍、docs 索引管状态、轨迹带 commit、报告带 meta | `check_docs_index.py`；DOC 里带 commit 号 | 有闸 |
| 放2 | 只在对话里的东西等于没有 | 提交信息末尾写「本轮未落盘：无」 | 靠人 |
| 验1 | 结论不许超出检查覆盖范围（「全部符合」只覆盖已检项） | DOC 的「验证」段写覆盖范围 | 靠人 |
| 验2 | 单次不是稳定性；`27/27` 旁边必须带「单次，不是稳定性」 | 第八节禁语清单 | 靠人 |
| 验3 | 判据要报分母：判了多少 / 总共多少 / 跳过多少，不许静默 `continue` | 找一个 `continue` 看它有没有对应计数器；报告里有没有每列的覆盖数（第十六节） | 靠人 |
| 验4 | 判据判原值不判渲染产物；每条判据写「什么时候会瞎」；新判据配一个改数据的渐变变异体 | docstring 有没有失效条件段；`prove_gates.py` 里有没有「合法 → 边界外」的数据变异体 | 靠人 |

标「靠人」的那 9 条不装闸，是因为它们要的是判断，不是计数——把判断硬塞进正则，只会得到一条
看起来严格、实际只会误报的闸。代价是它们只能靠提交信息与评审，所以每条都规定了**在哪写**：不写就是没做。

为什么这 16 条不改判据、也不改数字：它们约束的是「怎么写出来」，不是「写得多好」。
模型答得对不对，那是另一条成本线（人工抽检、三次重复），规矩管不到——这条边界不要模糊。

## 十一、Prompt 也是代码：改 SYSTEM_PROMPT 与工具描述的规矩

> 2026-12-04，D-65 防呆批：工具描述与 SYSTEM_PROMPT 各补一条 items 配对示例，
> 靶向 shape_off 11→0，但三轮全量各挂一条不同用例（A2 / I8+M1 / A1）。
> 归因不是三个 bug，是一个病：prompt 已堆到 156 行、38 处负面措辞、23 条特例 bullet、
> 7 个窄示例，**没有通用原则托底，模型拿窄示例过度泛化到相邻结构**。
> 本批还重犯两条老错：#66「可选变强制」、A3「修一处伤另一处」。
> 详见 `fde-diagnosis-agent/eval/报告状态.md`「D-65 防呆批三轮全量归因」节（commit 55548d9）。
>
> **2026-12-11 复测（更正，不改上文）**：`SYSTEM_PROMPT` 现为 135 行 / 21 处负面措辞 /
> 12 条 bullet / 1 个 json 代码块——**已经瘦了**，上面 156 / 38 / 23 是 2026-12-04 当日形态。
> 「7 个窄示例」不复测：窄示例不等于 json 块，拿新口径顶旧词就是第二节那个错。

1. **改 prompt 前先列约束清单。** 把负面措辞与契约 bullet 逐条提取成约束，对着判据与护栏核对，
   保留哪些、归类哪些、删哪些写进提交信息；丢一条 = 复发一个老错。
   不许为堵一次挂再加一条特例 bullet——第 24 道疤就是这么来的。
   怎么发现违反：提交信息没有约束清单；或新 bullet 只描述一个工具/一个字段、前面没有通用原则。
2. **通用原则在前，示例在后。** 示例只是原则的插图，且要写出原则的边界（什么时候不用）。
   无原则的窄示例就是泛化风险：A2 把 items 泛化到文本 chunks、A1 把身份键泛化到 `by_group.day`，都是这一个模式。
   怎么发现违反：prompt 里任一 JSON 示例指不出它插图的那句原则。
3. **正述、给动机、显式完整性。** 说「要做什么」，不堆「不要做什么」；每条约束写清为什么存在；
   取证要取到哪几个字段、结论要覆盖哪几个数，显式写出来，不靠模型自悟（I8/M1 就挂在这）。
   一手依据：Claude《Prompt engineering best practices》
   https://claude.com/es/resources/articles/best-practices-for-prompt-engineering 。
4. **示例先离线重判过判据，再进 prompt。** 拿真实快照 state 跑 `claims.verify_final` 通过才写；
   不凭想象编示例（D-64 示例与真实返回脱节是前车）。
   怎么发现违反：DOC / 提交信息里没有离线重判记录（命令 + 结果）。
5. **prompt 变更批按代码变更批走。** 契约测试守卫 → 重启服务（code_hash 变）→ `--only` 冒烟 → 全量 k≥2；
   `grader_hash` 全程冻结，不许边改 prompt 边动尺子。挂掉的用例不许以「k=1 噪声」结案：
   噪声也要归因（离线重判快照定位机制），噪声也要有排的地方。
   依据：Anthropic《Demystifying evals for AI agents》
   https://www.anthropic.com/research/demystifying-evals-for-ai-agents 。
   怎么发现违反：报告只有单次跑；或结案理由写「噪声」却没有归因节。
6. **改一处前先列所有看守**（呼应改1）。改工具描述时同步核对 prompt 示例、契约测试、输出模板三处对齐；
   「修一处伤另一处」是重犯的老错，不是新发现。
   怎么发现违反：提交信息没有「连带 N 处」清单。

以上六条现状都「靠人」：契约测试（LookupClaimsTest / ConflictPokaYokeTest）抓得住契约漂移，
抓不住 prompt 堆积——堆积是结构病，数 bullet 治不了。
将来若装闸，方向是「示例必须指向原则」的结构断言，不是行数上限：
行数上限写不出三句依据（约束从哪来 / 依据是什么 / 何时失效），见第六节。

## 十二、轴的边界就是模块的边界

> 2026-12-04。要给这一代 k=3 拿到的 100% 修两个小缺陷（复位链、`_fact_audit` 两层比对），
> 查下来两条都住在 `GRADER_FILES` 的文件里，一动手就把刚拿到的三代成绩作废。
> 量的结果：`eval/run_eval.py` 3115 行，真正管判定的是 `judge` 那约 950 行；
> `eval/trials.py` 680 行，真正管口径的是 `aggregate` 那约 200 行。
> 剩下的 2100 + 480 行是并发、落盘、CLI、起跑复位——它们每一行都在替尺子做决定。
> 详见 `fde-diagnosis-agent/docs/20261125_03_待做总表.md` 的 D-83 / D-84。

1. **一根轴只登记只装该职责的文件。** 判断标准不是「这份代码重不重要」，是
   **「它变了之后，该变的只有一根轴吗」**。一个文件里既有判定又有跑法，改跑法就等于改尺子。
   这不是洁癖：Sculley 等《Hidden Technical Debt in Machine Learning Systems》（NeurIPS 2015）
   把这种形态叫 CACE（Changing Anything Changes Everything），并判它不会自行衰减。
   对照解法是构建系统的 input-addressing（Nix）与 action cache key（Bazel）：
   **key 只覆盖真正读到的输入，粒度到 action，不到 workspace。**
   怎么发现违反：`scripts/check_eval.py` 不变量 1/4/5（D-84，已装）——同一文件出现在两根
   可比性轴里即红；诊断轴与可比性轴重叠必须在 `AXIS_OVERLAP_OK` 里写理由，理由空了也红。

2. **新职责先问「放哪个模块」，不问「放哪个文件」。** 按职责找位置，不按「最近改的是哪个文件」找。
   加一个判据辅助函数就落进判定侧；加一个重试就落进跑法侧。
   怎么发现违反：`git diff` 里新增的名字带 `judge` / `audit` / `verdict`，却落在跑法那一侧的文件里。

3. **拆模块和修缺陷同批做。** 每拆一次 `HASH_SCHEME` 升一级，历史报告全部不可横比；
   分两批就是废两代。攒够再动，一次付一次代价。
   怎么发现违反：一次提交里 `HASH_SCHEME` 变了，而同批只关掉一个 D 号。

4. **本质耦合不要试图消掉。** 判据口径一改，历史 verdict 就是不可比——这是定义问题，不是设计问题。
   拆模块只解决「无谓地多废一代」，不解决「废不废」；`app/autodiag` 那次拆解拆的也只是
   **无谓依赖**（写路径依赖读路径、形状和判定混住），不是「改了不影响历史」。
   怎么发现违反：有人在提交信息里写「解耦之后改判据不用重跑」——那句话本身就是错的，
   要当场改口，不许留成结论。

这四条现状都是「靠人」：第 1 条的可机器化部分是 D-84 那道闸，闸没装之前只有 `git diff` 可看。
第 2、3、4 条要的是判断，装不成闸——但每条都规定了**在哪写**：提交信息里。

## 十三、模块边界：IO 与判断分开，只留一个方向

> 2026-12-11。`app/autodiag/` 七个文件摆出来才看清：`sink`（写事件）要 import
> `source`（读事件）只为拿两个身份常量；`model.py` 一个文件同时装数据形状、
> 判定启发式和展示上限；`runner` 一个函数干六件事（拿锁、连库、清孤儿、挑候选、
> 调模型、写回）。DOC-151 定了改成五段式，DOC-152 定了代码怎么摆。
> 详见 `fde-diagnosis-agent/docs/20261211_152_自动诊断模块解耦：九个模块与单向依赖.md`。

1. **先分职责，再分文件。** 冒出一个新职责时先问两个问题：**它碰不碰 IO？它做不做判断？**
   - 碰 IO、不判断 → adapter 侧（`source` / `sample` / `sink` / `ledger` / `probe`）
   - 判断、不碰 IO → `judge` / `prompt`
   - 既不碰 IO 也不判断，只是数据形状 → `contract`
   - **既碰 IO 又判断** → 职责没拆干净，别新建文件，回去拆

2. **IO 模块之间不许互相 import。** `sink` 要用身份常量就去 `contract` 拿，不许 import `source`；
   `ledger` 不许 import `sink`。只有 `runner` 知道"先读后写"。这是把"写依赖读"从结构里拔掉的唯一办法，
   靠评审看不出来——两个模块互相 import 在 code review 里太像正常代码了。

3. **`runner` 不许有业务判断。** 判绿判红、判 env 还是 model，必须落在 `judge` / `probe`。
   `runner` 只剩：拿锁、按顺序调用、把 `RunReport` 拼出来。它的行数应该随模块数增长，
   不随业务规则增长——**涨了就说明规则漏进来了**。

4. **包外只能走 `__init__`。** `scripts/` 与测试只 import `app.autodiag` 暴露的那几个名字，
   不许 `from app.autodiag.runner import ...`。内部怎么摆是内部的事，今天能直接 import 内部模块，
   明天就会有人绕过 `runner` 自己拼一遍流程。

5. **常量之间的推导关系写成代码，不写成提醒。** 第六节要求常量写三句依据；如果两个常量
   必须同步（`LOCK_TTL_S` 与 `DIAG_TIMEOUT_S`），就写成 `LOCK_TTL_S = DIAG_TIMEOUT_S * 5`，
   不许两个数字各配一段"记得一起改"。同一个字面量出现在两处（`DEFAULT_DSN`）同理，收成一处。
   提醒是给人看的，表达式是给编译器和测试看的。

怎么发现违反：`tests/test_autodiag_layers.py`——用 `ast` 扫每个文件的 import，对照
DOC-152 第三节那张表，越界即红。七条断言：新增 `.py` 必须在表里声明（否则闸对它透明）、
表里声明但文件已删也要红（防表腐坏）、import 不出层、六个 IO 模块互不 import、
只有 `runner` / `__init__` 能 import `runner`、不许反向依赖 `evalgate` 与**包外**的 `app.patrol`
（巡检；`app.autodiag.patrol` 是包内 IO 模块，两者同名但不是一回事，闸按「模块前缀 + level」判，
不能只看名字）。

现状：**已装**（2026-12-11）。装闸当场抓到第一例真违规：`model.py` 这个过渡壳把
`judge` 的判定函数也一起 re-export 了，等于留着第二个真相源。处理是把壳收窄到只转形状，
判定函数由使用方直接 `from app.autodiag.judge import`。

反证：把 `ALLOWED["sink"]` 收紧成空集，闸精确报出 `sink.py -> contract` 并红。
没红过一次的闸不算装上了。

## 十四、改一处之前，先数清它有几条路

> 2026-12-11 夜，连着修六处（`6062e47` / `1d0e547` / `9b34ada` / `d9f2a0b` / `018bfb6` / `8188675`）。
> 其中三处的形状**完全一样**：代码里有 N 条路，补的时候只补了 N−1 条。
> 一次是加 error 分支只加了「产事件」没加「关事件」，事件因此永久挂在页面上；
> 两次是集合少了一个成员（静默题面只取历史、补推只认 `deferred` 不认 `ok=false`）。
> 三次都发生在「刚改完、觉得自己想清楚了」的时候，不是手滑。
>
> 下面四条是从这六次里抽出来的，每条对应一次具体事故，每条都写「怎么发现违反」。

1. **产与消成对。** 任何「新建 / 打开 / 报警 / 入队 / 占用」的分支，必须能**指名**谁把它结束。
   指不出来，就是造了个只能开不能关的东西——页面会一直挂着它，人慢慢学会忽略它。
   一手对照：Kubernetes 的 controller 不是「报告实际状态」，是**持续把实际状态收敛到期望状态**——
   「repeatedly compare the current state against the desired state, and take action to drive the
   actual state to match the desired state」（Burns, *How Kubernetes Changes Operations*,
   USENIX ;login: 2015）。报警是收敛失败之后的最后手段，不是收敛本身。
   怎么发现违反：提交信息里写一行 `产=<dedup_key / 分支>，消=<谁在哪关它>`；写不出「消」那一半，
   那就是这次要补的东西。

2. **枚举从结构出发，不从记忆出发。** 改 `if/elif/else`、改一个 `frozenset`、改一条正则分支时，
   先把**代码里实际有**的分支与消费点全部列出来，逐条标注「这条我处理了没有」。
   按「我记得有哪些」枚举，结果必然是 N−1。
   一手对照：Alertmanager 的通知流水线是显式编号的九站（gossip 稳定 → 抑制 → 静默 → 时间静默 →
   去重 → 发送并重试 → 写 notification log），每一站在代码里有一处、在文档里有一条。
   穷尽性不靠记性，靠「这段流程有几站」数得出来。
   怎么发现违反：`Select-String` 这个分支条件/这个键的全部出现处，数目与提交信息里列的条数对不上，即违反。

3. **失败要进重试集合，不能只留痕。** 「留痕」只让人事后看得见；「进重试」才是真的不丢。
   一次外发失败只写 `detail.delivery.ok=false` 而下一轮没有任何代码读它，那条消息就永久消失——
   页面上事件还在、`ok=false` 也在，但没人盯页面的时候等于没发生。
   一手对照：Alertmanager 把 **at-least-once delivery** 写进设计目标，并明写取舍方向——
   「prefers to send duplicate notifications rather than miss critical alerts」，
   `prometheus.io/docs/alerting/latest/high_availability/`。
   **宁可重复，不可以漏。**「防刷屏」管的是成功送达之后要不要重复，不管没送达该不该重试，两件事不能混。
   怎么发现违反：找到失败分支写 `ok=false` 的那一行，再找**第二处读它**的代码；找不到即违反。

4. **反向测试：这个改动如果改回去，哪条会红？** 写完实现再写的测试，验的是「我写的东西能跑」；
   抓得住错的是「如果把它改回错的，这条会红」。
   这次唯一真正抓住问题的断言就是这种：把 `needs_redelivery` 临时退回「只看 `deferred`」，
   `test_failed_delivery_is_owed` 红、其余 5 条绿——精准对着那个洞，不是顺带红。
   怎么发现违反：提交前做一次反事实（临时改回 → 看红 → 改回 → 复跑全绿），
   命令与结果写进提交信息。没做过反证的闸不算装上（呼应第三节）。

**为什么不是「更小心」就够了：三条真因都在认知层**

- **目标导向盲视**：带着一个具体问题读代码，找到答案就停止阅读。`upsert` 读过两遍，
  两遍都在找「会不会撞唯一索引」，`owed` 那一行就在下面三行，被当成噪音扫过去。
  对策不是「读仔细点」，是**先列这段代码的输出通道**（这里是 `events` / `closes` / `pushed` /
  `delivery` 四个），逐个问「这条路径我懂了吗」，而不是「我要找的那个点在哪」。
- **只问「能不能报出来」，不问「报出来之后怎么结束」**——第 1 条的由来。
- **按记忆枚举**——第 2 条的由来。

把上面四条变成**动手前的固定动作**，比事后复盘有用：它们恰好对应三次栽跟头的位置。

**这套东西拦不住什么**（写清边界，免得它被当成万能）：
判据口径本身错了、需求理解偏了、并发与时序竞争、以及「这条路径根本没想到要枚举」。
前两类要靠评审与评测，第三类要靠注入与压测，第四类没有机械办法——只能靠每次事故把它变成一条新规矩。

## 十五、先找一手方案，再动手

> 2026-12-11 夜，你问「解决方案有参考大厂文档吗」。盘点结果：连着七刀里，只有三刀有直接一手依据
> （题面声明化、`:self_error` 收敛关闭、失败进重试集合），另外四刀（负数边界、只读最近两行、
> error 落库、`:silent` 关闭归位）是我自己推的边界。「产消成对」这套骨架确实借自 K8s 与 Alertmanager，
> 但一到具体阈值、具体分支，我就没再回去看原文。
>
> 更糟的是：回去查了才发现，原文会**否掉自己的方案**。我给「哨兵 fail 零事件」想的修法是
> 「这一轮有失败就报 amber」；Alertmanager 官方 mixin 写的是失败率 > 1% **且持续 5 分钟**
> 才报（`AlertmanagerFailedToSendAlerts`，`> 0.01` / `for: 5m`）。一次抖动该交给重试，不该叫人
> ——而这正是我自己在第六刀里刚立过的规矩。

1. **列完问题表，逐条动手前，先给每条找对应的一手方案。**
   不是找「有没有人做过类似的事」，是找**它在这一层怎么写下限、上限、互斥与保证**。
   找不到就明写「无对照，纯推导」，并写清为什么推得出（边界条件的数学或反例）。
   怎么发现违反：提交信息里每条修复带一行 `依据=<URL 或「无对照」>`；写了「无对照」却没给理由，即违反。

2. **对照表四列：问题 / 大厂怎么做（原句与阈值）/ 我怎么做 / 差异与取舍。**
   第四列是重点，也最容易被省掉——省掉它就退化成「我也引了个 URL」，不是对照。
   差异要么被接受并写明理由，要么改方案。
   怎么发现违反：表里写「同大厂」却给不出对方的具体数字或原句，即违反。

3. **抄阈值必须连 `for` 一起抄，不能只抄「要报警」那一半。**
   `AlertmanagerFailedToSendAlerts` 是 `> 0.01` 且 `for: 5m`；
   `PrometheusErrorSendingAlertsToAnyAlertmanager` 是 `> 3` 且 `for: 15m`。
   少了 `for`，任何一次抖动都变成一次告警。落到本项目：30 分钟一轮，取 2 轮（60 分钟）
   对应它的 5 分钟，已比大厂宽 12 倍；**扫描频率一改，轮数必须重算**，这一行写在常量旁边。

4. **链路两端各要一条。** Prometheus 把「某台 Alertmanager 挂了」（> 1%，warning，15m）和
   「全都挂了」（> 3%，critical，15m）分成两条，因为它要区分「还有备份」与「没有备份」。
   本项目同理：「这一轮有事件没送出去」交给补推，「连续两轮都没送出去」才是要叫人的那条。

**契约有两个作者：`build()` 和手写段**（2026-12-12 实测，F-67）。`source_schema/*.json` 里
`missing_encoding`、`domains.<列>.temporal_role` 是手写的，`build()` 一个都不产；而 `export_registry.py`
原来是「重写产物 → `copy2` 盖到判据读的那份」，于是**跑一次就把手写段整段擦掉，终端只印「8 列」**。
规矩：任何「导出 / 同步 / 复制」写契约文件之前答三问——这份文件除了我还有谁在写？我覆盖的是读方那份还是产物那份？
差异能不能在写之前被看见？第三问的落地形状抄 Terraform `apply`（先 plan 再执行；拿不到人确认时 fail closed）：
脚本给 `--check`（只比不写）+ 写前打印 plan 段；**不许顺手把默认改成 dry-run**（不传参的调用方会安静地拿旧快照）。
本条的合并/键序/基准三条实现细节与失效条件：Obsidian `34_E_数据面/十六种数据形态` 第九节。

**拦不住什么**

- 找不到案例不等于不需要做。生死判断（例如「这条判据根本没有班次」）没有大厂可抄。
- 抄到阈值不等于抄到口径。它算失败率、我算轮数，换算那一步是我自己引入的假设。
- 大厂是「分钟级指标 + 持续评估」，本项目是「半小时一次批处理」。同一阈值在两种频率下敏感度完全不同，
  这一条抄不到，只能每次写明失效条件。

**判分口径的三条跨层契约（2026-12-12 补）**

> 出处：Obsidian `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how.md` 第七节
> （含 27/27 的实测拆解：15 条维度被要求且满足 / 8 条有数字 claim 但未设维度要求 / 4 条既无工具期望又无数字 claim）。
> 本节是规矩**本体**，那张卡是证据与方案。三条都属"证据链可追溯性"，查询层是这条链的入口。

1. **C-1 缺失不等于通过。** 任何"没有值"必须落进三态（不适用 / 未判 / 查不到），不许与"通过"同值。
   检索层的三态查不到已经做对，评测层的 `gb_rate is None or gb_rate >= 1.0` 是 fail-open——
   **同一个语义两个落点，一边做对一边做错，就该有静态闸。**
   怎么发现违反：某列命中率是 1.0 而分母不等于用例总数；或报告里出现"分母之外还有通过"。
2. **C-2 判产出不判路径（带前提）。** 路径可作诊断信号，不得作单一成败判据。
   原文措辞是 `it's often better` 而非绝对律，且 Writing tools 允许点名期望工具（条件是 `avoid overspecifying`）——
   两篇合起来才是完整口径，只引一句会让人把 tool grasp 这个合法指标一起删掉。
   怎么发现违反：失败原因里出现工具名，却没有对应的"缺哪类证据"说明。
3. **C-3 不同尺子不相加。** 口径不同的指标不许求和、不许算综合分、不许合并成一个通过率
   （RAG 与 Agent 混用就属这条；capability 与 regression 分开报）。
   怎么发现违反：报告里出现"综合通过率""总符合度"，或一个通过率里混着不同类型的断言。

**边界**：这三条管"分数能不能被相信"，不管"判据口径对不对"。口径错仍然只能靠评审与评测。
C-2 的失效条件是"证据无法通过字段路径回指"——此时路径信号是唯一可用的弱证据，必须标**降级证据**，不许当强判据。

**C-3 的落点已经存在，别再新造一套（2026-12-12 落地）**

> 出处：同一张卡第八节 + `docs/20261212_171_两条轴：把「过没过」和「做到几成」分开.md`。
> 实现：`eval/graders.py`（`CODE_TABLE` 全集 + `Axes`），`run_eval.judge()` 出 `regression` / `capability` 两块，
> `semantic_ok = overall(axes)` 只是"两轴都没破"，**不是一个综合分**。

1. **要报"过没过"和"做到几成"两个数**（`state_rate` / `mean_score`），不许合成一个。
   怎么发现违反：报告里出现综合分，或把 `mean_score=0.9` 写成"通过率 90%"。
2. **未判不进分母**（`judged_n` / `na_n` / `unjudged_n` 四档闭合）。"用例没提要求"与"模型没做到"必须分开。
   怎么发现违反：分母不等于已判项数；或某项明明没用例期望却被算成满分。
3. **回归轴不许标未判、不许给部分分。** 编造、答反、引的数撑不住 = 做了就是错，没有"做对一半"。
   怎么发现违反：能力轴里出现 `fabricated_id` / `cite_wrong` / `conclusion_reversed`。
4. **两轴都 100% 时不许读成"达标"**：一手原文是 `An eval at 100% tracks regressions but provides no signal for improvement.`
   本代能力轴 149/149 = 100.0% 就是这个状态——它只测回退。


**C-1 的落点：三档覆盖在报表层，适用性在判据本体（2026-12-12 落地）**

> 出处：同一张卡第七节（C-1 那段）+ `fde-diagnosis-agent/docs/20261212_170_覆盖分档：一列判据到底判了几条.md`
> 与 `docs/20261212_173_判据本体里的缺失当通过.md`。
> 实现：`eval/coverage3.py`（四档：满分 / 部分 / 全缺 / 未判）+ `eval/graders.py::Axes.add(applicable=…)`；
> `tests/test_judge_applicability.py` 用 AST 扫所有能力项登记。

1. **`None` 不许与"通过"同值**。`conclusion_ok = (kw_rate is None) or …` 这种写法就是 fail-open：
   用例没设判据，能力轴上却记成"判过且过"，与"结论被逐字验过"同形。
   怎么发现违反：某能力项 `state=="pass"` 而它的判据输入是 `None` / 空集。
2. **`applicable` 必须显式写，默认 `True` 是 fail-open**。新加一个能力项忘了传，就白送一批通过，
   而运行时断言要等踩到那天才响——那时报表已经错了一整批。所以用静态闸，让写的人当场签字；
   白名单（今天只有 `steps`）必须写理由，且理由 ≥20 字。
   怎么发现违反：`axis.add(…, _axes.CAPABILITY, …)` 没写 `applicable=` 且不在白名单。
3. **适用性看"用例设没设判据"，不看"模型做没做到"**。`_conclusion_judged(kw_rate, unk_expect)` 的第二参数
   是**期望**不是**结果**；传结果会让"设了期望但没拿到"的用例记成"没判"，从 `state_rate` 分母掉出去——
   **少一个红的，通过率反而变高**（C-1 的反向）。
   怎么发现违反：`expect_unknown` 非空、`unknown` 里没有那类事实，而 `conclusion_judged` 为 `False`。
4. **静态闸要有防空转下限**。扫到的能力项少于 9 个直接红，否则登记写法一变，闸就永远是绿的装饰。
   怎么发现违反：闸一直绿，而 `axis.add` 的调用形态已经换过。

**边界**：适用性只回答"这一条判了没"，不回答"判据本身对不对"。设了判据但判据无效
（例如关键词全是"设备"这种任何答案都会命中的词）仍记"判过"，那是评审的事，不是这道闸的事。

**C-3 的第二处：未溯源不许并进覆盖率（2026-12-12 落地，`DOC-174`）**

> 出处：同一张卡第七节 + `fde-diagnosis-agent/docs/20261212_174_结论里的数必须有出处.md`。
> 实现：`eval/graders.py::CODE_TABLE["unsourced_number"] = (…, REGRESSION)` +
> `run_eval.judge()` 里的 `unsourced_allow`（默认 0，用例写 `unsourced_max` 才折算条数）。
> 数据形态那类规矩在笔记库，这一节只留判准与做法指针。
> 可复用形态、实测分布与失效条件：笔记库 `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how.md` 第十一节。

1. **"有数没出处"没有程度**。覆盖率有程度（9/10 指到了 ≠ 10/10），未溯源没有：
   一个数要么能回指字段或算式，要么不能。把它做成比率阈值（旧口径 20%）等于允许每五个数编一个。
   怎么发现违反：某条结论里带数字的 claim `ref` 为空、也没有 `derived` 算式，而判定为过。
2. **同一件事不许在两轴各记一次**。未溯源落在回归轴；`cite_floor` 只判覆盖率。
   怎么发现违反：变更前后同一行同时出现 `cite_floor` 与 `unsourced_number` 指向同一批数字。
3. **放行必须是用例签字，不许继承全局默认值**。默认 `allow=0`；`unsourced_max` 只在用例显式写下时生效，
   按 `int(qty × rate)` 折算条数。全局默认值是没人签字的宽容。
   怎么发现违反：用例没声明 `unsourced_max`，而报告里 `unsourced_allow > 0`。
4. **参考解掉红不许整体降级判据**。只许因 `unsourced_number` 红，且红的清单必须是常量
   （`KNOWN_UNSOURCED`，今天 `{A3,H3,H5,I8}`，登记为 D-89）：多一份要人看，少一份要回来把清单改小。
   怎么发现违反：为了让参考解全绿而放宽阈值，或把清单删空了却没修真快照。

**边界**：这条只回答"这个数能不能回指"，不回答"这个数对不对"。值错了是 `cite_value`（引的数撑不住）那一项的事；
两件事都红时先看 `cite_value`——引错了比没引更该先修。

**降档只能靠登记：已认领的夹具 ≠ 脏值（2026-12-12 落地，`DOC-177`）**

> 出处：`fde-diagnosis-agent/docs/20261212_177_一条夹具不该把整张表判红.md`；
> 一手依据在笔记库 `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how.md` 第十三节
> （GX `mostly` / dbt 逐测试 `severity` / SodaCL 数据集过滤器与 dbt `where`）。
> 实现：`app/ds/value_domain.py::check_future` 读 `future_severity`；登记在 `data/mapping/source_schema/*.json`。

1. **默认必须是严的**。`sev = dom.get("future_severity") or RED`——没有声明就红；
   降档只在登记点名的那一列生效，不写全局开关，也不写在判据里当例外表。
   怎么发现违反：判据函数里出现按表名 / 客户端名分支的豁免。
2. **写错必须炸**。只认 `red` / `yellow`，其它值 `raise ValueError`。静默退回默认，
   写错名字的人会以为降档生效了——与「我没判」被染成红同族。
   怎么发现违反：`dom.get(...)` 取值后没有枚举校验，或 `except: pass`。
3. **降档必须配 note，写清哪几行、谁认领、何时失效**。机器分不出「已认领的夹具」与「脏值」，
   这一层是人守的；没有 note 的降档等于给真脏值开后门。
   怎么发现违反：登记里有 `*_severity: "yellow"` 而同一列没有 `note`，或 note 里没有失效条件。
4. **不许用「登记成另一类」来消红**。给夹具列登记 `temporal_role="event"` 会让停更判据因 `max` 在未来
   静默失效——**「某条判据一直绿」有时不是数据健康，是这条判据永远不会开口。**
   怎么发现违反：补一条登记之后某条判据从红变绿，却说不出数据哪里变了。

**边界**：这几条管「红能不能被合法降档」，不管「该不该降」。判定该不该降要看隔离区注册表
（`eval/quarantine_fixtures.json`：按行认领 + `why` + `due`）与人工复核；按行认领永远比按列降档精确，
后者是前者的降级替代。

**预期红必须写「谁接、到哪天」：没有「无主告警」这个状态（2026-12-12 落地，`DOC-178`）**

> 出处：`fde-diagnosis-agent/docs/20261212_178_无主红单列一档，参考解不再钉清单.md`；
> 一手依据在笔记库同一篇第十四节（pytest `xfail` 必须带 reason 且 `strict` 时 XPASS 要红 /
> Alertmanager 顶层 route 必须把每条告警 dispatch 到 receiver）。
> 实现：`scripts/check_gate_coverage.py::observe_verdict` 的 `_consumer_verdict`；登记在 `eval/observer_expect.json`。

1. **红了但没人接，是单独一档，不许混进「观察到了」**。`consumer` 非空才算 `observed`；
   `consumer: null` + `due` 未到期是 `orphan`；没 `due` 或已过期按 `observer-invalid` 判红。
   怎么发现违反：汇总行里只有「观察 N」，说不出其中几条没有落点。
2. **到期不是「继续无主」**。`due` 过了必须重新认领、改登记或降级成登记型——与
   `env_parity_registered.json` 的 `expires` 同一条规矩，不新造词汇。
   怎么发现违反：登记里 `due` 早已过期而汇总行照旧把它算进 `unknown`/`orphan`。
3. **同一件事写两处，必须有一条机器对照**。`consumer` 同时写在矩阵的 `observer` 块与身份登记里：
   矩阵回答「这节是不是观测员」，登记回答「这条红谁接、到哪天」——写岔了就是两把尺子。
   怎么发现违反：`tests/test_gate_coverage.py::test_matrix_consumer_matches_the_identity_registry` 红。

**边界**：这三条管「红有没有主人」，不管「红得对不对」。红的内容对不对是判据本身的事；
`orphan` 不计入退出码，所以它必须出现在汇总行与 Step Summary 里，否则等于没拆。

**「不判」必须落成登记，不许留在注释里（2026-12-12 落地，`DOC-181`）**

> 出处：`fde-diagnosis-agent/docs/20261212_181_红要么有人接要么登记成事实.md`；
> 一手依据在笔记库第十七节（pytest「You can specify the motive of an expected failure with the `reason` parameter」
> 且 `strict` 时 XPASS 要红；dbt「By default, a test with `severity: warn` will only ever return a warning,
> and not cause errors. However, you can promote warnings to errors」）。
> 实现：`scripts/check_gate_coverage.py::registered_verdict`；登记在 `eval/observer_expect.json` 的 `registered` 块。

1. **一条红只有两种下落**：有人接（`observed`），或者登记成「不是待办」（`registered`）。
   「没人接、也不知道要不要接」只能是 `orphan`，而且带到期日。注释里写「该降级成登记型」而代码里没有这条路，
   等于原则没落地——`time_alignment` 就是这么挂了八天的到期闹钟。
   怎么发现违反：`BUCKETS` 里没有 `registered`，或者某个 `consumer: null` 的条目既没有 `due` 也没有 `registered`。
2. **登记型三样必填**：`why`（为什么不判）、`owner`（谁认这条判断）、`review_by`（哪天必须重看）。
   缺一样判 `observer-invalid`；`review_by` 过期同样判红，不许续命。
   怎么发现违反：登记型能一直红而不需要任何人再看一眼。
3. **登记型不免身份比对**：编号集合仍逐条钉死，多出来一条就是新工单。它免的是「谁接」，不是「红的是哪几条」。
   怎么发现违反：`registered` 分支绕过了 `id_diff`。
4. **两份说法不许并存**：`registered` 与 `consumer` / `due` 同时出现一律判异。本批测试先逮到过一次——
   顺序写成先判 `consumer`，「有人接」就会静默盖过「已降级」，两份说法只剩一份生效。
   怎么发现违反：`_consumer_verdict` 里 `consumer` 分支排在 `is_registered` 前面。
5. **登记型变绿要开口**：记 `registered_stale`，不是 `observed_empty`——那是「登记过期」，不是「观测器瞎了」，
   两件事要做的动作不一样（撤登记 vs 查数据）。

**边界**：登记型只管「客户侧数据的事实」；判据本身读不懂、跑不了、前提不成立，仍走 `unrun` / `refused` /
`observer-invalid`，不许借登记型下台阶。它不进退出码，所以必须同时出现在 `render` 与 `render_summary` 两处。

**判分输入物一改，缓存必须重算——「测试绿」不是「被判物变了」（2026-12-12 落地，`DOC-178`）**

> 出处：同上 `DOC-178` 第 2.4 节。现场：改完 4 份参考解的文案后，`tests/test_criteria_regression.py` 仍然全绿，
> `judge()` 仍然判 `unsourced_number`——因为 `eval/run_eval.py::judge(traj, state)` 读的是
> `state["cite_stats"]` 这份**缓存**，不重扫文字。

1. **改被判物之前，先确认判定读的是哪一份**。要改参考解 / 快照里的 `final_text`、`claims`、`cite_stats`，
   先看 `judge()` 的实现读的是现场重算还是缓存字段；读缓存就**必须按同一入口重算**
   （`app.graph.claims.verify_final(final_raw, final_str, ev)`，注意它解析的是 `final_str`＝模型原始输出，
   不是 `final_text`＝渲染后文本）。
2. **重算前先做等价性自检**。拿 `git show HEAD:` 的旧快照，用同一条重算路径跑一遍，若干计数
   （`qty` / `cited_ok` / `unsourced` / `path_ok`）与存档逐项相等，才承认这条路径是忠实的；
   不相等就先查契约，不许直接写回——那会把「解析不了」写成「零个问题」。
3. **参考解不许靠钉清单活着**。一份自己过不了 grader 的参考解证明不了任何事
   （Anthropic `reference solution … proves that the task is solvable and verifies graders are correctly configured`）。
   将来再有参考解红在 `unsourced_number`，只有两个正当动作：修那份参考解的写法，或修判据本身。

**边界**：这三条管「改完的证据还算不算数」，不管「证据对不对」。值错了是 `cite_value` 那一项的事。

**故意留下的脏值按行认领：列级降档不许回头（2026-12-12 落地，`DOC-179`）**

> 出处：`fde-diagnosis-agent/docs/20261212_179_故意留的脏值按行认领.md`；判准、三堆分类与四条失效条件
> 在笔记库 `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how.md` 第十五节。
> 现场：`client_a/defect_logs` 的三处越界靠 `range_severity` / `future_severity` 整列变黄，
> 屏幕上分不出「5、6 行那对夹具」和「今天线上又来一条 150」。

1. **放宽要能点名，不能只换颜色**。允许留在样本里的脏值必须写进 `eval/value_claims.json`
   （`src_table + row_id + column + reason + why + source + due`），判据按行比：登记过的行黄并印行号，
   没登记的行红。`range_severity` / `future_severity` 已退役，写回即抛错。
   怎么发现违反：某列报黄，却说不出是哪几行；或登记册里出现 `*_severity` 键。
2. **同一列只有一把尺子**。列级档位（`severity` / 已退役的两个键）与行级认领同时出现 → 直接抛错，
   不许谁先谁赢。怎么发现违反：`check_range` / `check_future` 的「互相盖住」分支能被绕过。
3. **读不到登记就是全严**。登记表缺失 / 坏掉 → 传 `None` 给 `analyze()`，每一行都红；
   过期登记不抛错但那一行回到红，消息要写「登记已过期」，不许静默放行。
   怎么发现违反：`--source` 探头跑出的「黄」；或某行越界却没有任何 finding。
4. **认领的前提是行号稳定**。按主键 `order by` + `limit N` 抽样；数据重灌、主键复用、
   登记行落在抽样窗口外，三件事都会让登记指错行——重灌当天人工过一遍登记表。
   怎么发现违反：`tests/test_value_domain.py::test_every_claim_points_at_a_really_violating_row` 红。

**边界**：本节管「怎么放行一条已知的脏值」，不管「这条脏值该不该留」——那是喂闸的夹具设计（`eval/quarantine_fixtures.json` 与本册两份登记各管一头）。

**同一口径只留一份：一个键一种量纲（2026-12-12 落地，`DOC-180` / `D-90`）**

> 出处：`fde-diagnosis-agent/docs/20261212_180_未溯源口径只留一份.md`；两层契约、五条失效条件与两个
> 故意的不对称在笔记库 `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how.md` 第十六节。
> 现场：同一个 `unsourced_max`，评测当 0–1 比例、巡检当 0–100 百分比，谁写 `0.2` 就差 100 倍。

1. **一个阈值只许有一份算式**，且落在**被两边都 import 得动**的那一侧（本项目是 `app`；
   `app` 不 import `eval` 是纪律，反方向才是常态）。两层各自 `import` 同一个纯函数，
   不许各写一遍「数学上等价」的实现。怎么发现违反：同一个键在两个文件里各自出现乘除号。
2. **量纲错了要当场炸，不许猜**。比例字段收到 `> 1` 直接抛错（`20` 是旧口径的百分比写法，
   静默读会变成"允许 2000%"）；`True` 不是比例；按条数折算要带 `+1e-9`（`0.29*100 = 28.999…`）。
   怎么发现违反：把 `0.2` 改成 `20` 之后两边结论仍一致——说明还在静默兼容。
3. **"同一件事"必须真的同一件事**：改一处口径前先列出两层各自的**缺省值、读数、覆盖面**三栏。
   `DOC-180` 就是三栏全不同：评测缺字段=零容忍 / 巡检缺字段=拒收题面；巡检只有 bool 没有允许条数；
   评测 27 条全判 / 巡检只判 `refuse`（会出现「CI 红、现场绿」）。三栏任何一栏不同，就不叫"已经统一"。
4. **两层一致要真调一遍比，不许断言源码字符串**。`tests/test_cite_rule.py::test_grid` 在
   qty × declared × bare × unsourced 上跑 200+ 格，逐格比巡检与评测的结论；`test_allow_matches_on_the_same_grid`
   还要比允许额。怎么发现违反：把一侧的算式改错、网格仍全绿。
5. **过期注释就是缺陷**。`runner.py` 那句「`DiagOutcome` 没把 `bare_conclusion` 带过来」把 `qty=0` 的洞挡了很久，
   而它是错的（`to_outcome` 搬的是整包 `cite_stats`），还把洞钉成了一条「期望通过」的测试。
   改动判据前先读它引用的字段在不在——"注释说没有"不算证据。

**边界**：本节管「同一口径怎么只留一份」。口径该不该这么定（零容忍还是签字放行）是上一节与 `DOC-174` 的事；
数值本身对不对是 `cite_value` 那一项的事。

**C-2 的落点：判证据种类，不判工具名（2026-12-12 落地）**

> 出处：同一张卡第九节 + `fde-diagnosis-agent/docs/20261212_172_证据种类：判拿到什么，不判走了哪条路.md`。
> 实现：`eval/evidence.py`（`KINDS` 8 类 + 三档归属「拿到 / 认不出 / 报错」），`run_eval.judge()` 只 gating
> `expect_evidence`；`expect_tools` / `expect_tools_soft` **降为路径提示**，只进 `tool_rate` / `tool_soft_miss`。
> 数据形态那类规矩在笔记库（`34_E_数据面`），这一节只在仓库里留判准与做法指针。

1. **判死只认"哪类证据没拿到"**，不认"哪个工具没调"。失败原因里出现工具名却没有证据种类 = 回到旧口径。
   怎么发现违反：`failure[].basis.missing` 里出现 `工具名:方面` 这种 token。
2. **"认不出"不许记成"没拿到"**：返回体被压缩/截断/非 JSON 时记 `undecided`、剔出分母、单列
   `evidence_undecided`。记成 missing 就是给判据造一条它没看见的假红。
   怎么发现违反：`evidence_unknown > 0` 而 `evidence_missing` 也跟着涨。
3. **否定是答案**：`device_not_found` / `not_found` 算"拿到了 profile"，不算"没拿到"。
   怎么发现违反：用例 I3 这类"查无此设备"被判红。
4. **`KINDS` 的键名与工具返回体是契约**：改工具返回结构必须同步 `KINDS`，否则那条证据恒判「没拿到」（假红）。
   怎么发现违反：某类证据在所有快照里 consistently 缺，而工具确实被调过。

**边界**：拿到某类证据 ≠ 用对了它。那一层在 `conclusion_rules` 与 `req_miss` / `cite_*`，本节不管。
8 类今天各只有一个生产者，所以"解耦"目前只有结构证据；第二个取数路出现时才兑现价值。


**闸自己的判据也要被判：形状判据四条判准（2026-12-12 落地，`DOC-176` / `D-88`）**

> 出处：`fde-diagnosis-agent/docs/20261212_176_班次不是跑过一次.md`（`C-5` 同源问题，出在闸身上）。
> 形状判据、`[warn]` 档、四条阈值的依据与失效条件：笔记库
> `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how.md` 第十二节。

1. **判"有班次"问形状，不问"近期跑过"**。次数不是证据，周期与时点才是；只跑过的不判红，进 `[warn]`。
   怎么发现违反：闸拿一行手工跑就要求改登记（旧版 `time_alignment` 就是这么错的）。
2. **红只留给"归属错了"；"跑过但形状不足"是欠账**。两件事一个布尔 = 又一次 `semantic_ok` 复发。
   怎么发现违反：`[warn]` 那一档被并进红，或反之被静默吞掉。
3. **`[warn]` 必须自带读数**（最近一次 `status` + 红黄数），否则"闸绿"会被读成"它没事"。
   怎么发现违反：warn 只说"跑过 N 次"，不说那次是红的。
4. **每条阈值至少一条"只有它能拒"的用例**，且判据类改动必须有一步"拿真数据跑"。
   单测只证明代码按写的规则执行，不证明规则对——第一版改法单测全绿、真库一跑就假认班次。
   怎么发现违反：改阈值后所有变异仍绿（如 `GAP_TOLERANCE 2.0→3.0` 第一次变异就是绿的）。

**边界**：本节只管"闸判形状时的形态"；判据该判什么内容是评审的事，不在本节。
`[warn]` 今天不影响退出码（exit 0），这是取舍而非遗漏——改成"红着就必须红闸"要先解决被 warn 那条的真实含义。


## 十六、能跑不等于判过：每条判据要报它看不见什么

> 2026-12-12。S5 补了三条判据，1834 条全绿、六个闸全 `exit=0`——看上去交付完了。
> 被问「是不是只管能不能跑」，回头实测五条边界全是绿的：带秒 / 带时区 / 带微秒的时间戳过
> `check_format`、200 行只比 1 行也过 `check_derived`、除零全跳过不报、两年前的数据过
> `check_future`、`false` 从 0 行变 1 行就转绿。
> 最要命的是第一条：`_text()` 按 format 渲染，`check_format()` 再按同一 format 解析——
> **判据在验证自己的渲染结果**，任何 format 覆盖不到的精度永远通过。
> 根因不是没想到未来，是判据全是**绝对判据**：参照系只有常量和「现在」，
> 只能抓「离谱」，抓不住「变了」——「变」需要一个过去的自己，而管线从不留它。
>
> **落地状态（2026-12-12，五条边界都有判据了）**：
> ① 分母与除零 → `Findings(list)` 带 `checked` / `skipped`，全跳过报 `yellow`，`analyze` 输出
> `coverage` 段（`a9ab84e`，`docs/20261212_155_判据要报分母：Findings 与空转.md`）；
> ② 判原值 → `check_format` / `check_future` 改吃未渲染的原值（`8912f9a`，
> `docs/20261212_156_判据要判原值：format 不再验证自己的渲染.md`）；
> ③④ 停更与「0 行变 1 行」→ `app/ds/profile.py` + `gov_column_profile` 画像，`check_stale`
> 与 `check_drift`（`docs/20261212_157_基线：给判据一个过去的自己.md`）。
> **但「有判据」不等于「在任意表上都生效」**：停更只判登记了 `temporal_role="event"` 的列
> （目前只有 `client_mes.biz_defect_record.captured_at`），漂移要等第二份画像。
> 前提不满足时报告里留 `note`；不留 note 就是默认绿——所以下面第 4 个问题必须问「前提在吗」。

**动手前先回答三个问题，答不出就不算写完：**

1. **判了多少 / 总共多少 / 跳过多少？**
   判据的返回里必须出现这三个数。不许有静默的 `continue`：每跳过一个值都要计数并写原因
   （缺值、除零、类型不符）。`compared == 0` 要报出来——那是判据空转，不是「没问题」。
   怎么发现违反：找一个 `continue`，看它有没有对应计数器；或看 message 里有没有分母。
   反例：「200 行只比了 1 行」和「200 行全比过」在输出里长得一模一样。

2. **判的是原值，还是我自己渲染 / 归一之后的产物？**
   有损转换（按 format 渲染、丢时区、截断精度、归一化）不许发生在判据上游。
   一旦发生，下游的格式 / 范围判据就只是在验证自己，永远绿。
   怎么发现违反：判据的入参如果来自 `_text()` 这类渲染函数，就要问「这个 format 覆盖了原值的全部精度吗」。
   反例：`_text()` 按 format 渲染 + `check_format()` 按同一 format 解析 = 自证。

3. **它拿来比的那个「自己」存在吗？前提声明了吗？**
   比常量的判据不需要历史；比「变化」的判据**必须有 baseline**，而「该不该比」往往得由登记说话
   （哪些列是事件流、哪些是静态属性）。没有基线 / 没声明时，报 `skipped` 并写清原因，
   不许当成 pass；整表层面只报**一条**，不逐列重复。
   怎么发现违反：问这个判据有没有 `prev` 入参；有的话，看 `prev is None` 那个分支是 `skipped` 还是 `[]`。
   反例：`md_device.install_dt` 是安装日期（静态属性），对所有时间列判停更 → 每天一次假红；
   假红会教人忽略这条判据，**比没有更糟**。

4. **它什么时候会绿着放行错误？写下来。**
   第六节要求常量写三句依据；这一条要求**判据**也写一句「失效条件」。
   写不出来 = 它只是形状检查，标 `TODO` 进清单，不许当护栏用。
   怎么发现违反：每个 `check_*` 的 docstring 里有没有「失效条件 / 什么时候会瞎」那一段。
   反例：`check_coverage` 只问「出现过没有」，于是 `false` 从 0 行变 1 行就转绿——
   而「从 0 到 1」本身才是信号。

**第四件事：新判据配一个「渐变」变异体。**

现有的反证（第三节、第十四节第 4 条）测的是**牙**：把被测对象改坏，看判据会不会红。
还要测**眼**：把**数据**从合法慢慢滑到边界外，看判据会不会红。

两者区别很具体：`check_format` 有牙（喂一串乱码必红），但没眼（喂 `08:00:30` 它绿）。
拿「改坏代码」去测，永远测不出「它看错了对象」。

怎么发现违反：`scripts/prove_gates.py` 里，每条判据至少有一个改**数据**的变异体，
且这个变异体是「合法 → 边界外」，不是「合法 → 乱码」。

**第五件事：同一份契约有两份副本时，必须有一条机器对照。**

枚举、`CHECK`、`NOT NULL`、唯一索引、默认值——这些东西在一处写着代码、另一处写着数据库。
两份副本各改一半，**谁都不会红**：代码说得出口，库不认账，症状只是「那一行没写进去」，
看起来像没跑。2026-12-12 实测过：`runlog.STATUSES` 有第五态 `skipped`，
`gov_check_run` 的 `CHECK` 只有四值，探针 `insert ... 'skipped'` 直接 `CheckViolation`；
而这张表的 `CREATE TABLE` 从来没入仓，所以「约束允许哪几个值」在仓库里查不到。

怎么发现违反：建表语句入仓（`data/schema_gov_check_run.sql`），并让测试逐值比对——
`tests/test_runlog_statuses.py::DdlMatchesCode` 三条：状态 `CHECK` == `STATUSES`、
`record()` 的 `INSERT` 列 ⊆ DDL 列、需要分列的两个计数都在。

**第六件事：夹具跑过的地方要脱账；一个名字只许挂一份数据。**

`--no-record` 不是可选项。验证夹具（`scripts/verify_*.py`）跑的是真判据，
一旦留痕，台账里就多出一行「客户现场」——而读侧只按 `check_id` 取最近一行，
探针跑在巡检之后就会顶替真实结论。2026-12-12 实测：`source_schema` 里躺着
一份 `client_probe`（`verify_switch.py` 用 `--client=client_probe` 跑、没带 `--no-record`）。

身份是**两列**：`check_id`（判什么）+ `dataset`（判的是哪份语料）。
依据是 OpenLineage：Job `identified by a unique name within a namespace`、
Dataset `unique name within the datasource namespace`——名字只在 namespace 内唯一。
把两份语料塞进同一个名字，等于把两个对象合成一个身份。

怎么发现违反：`scripts/check_ids_contract.py::corpus_conflicts()`（同 id 第二个
`dataset`：24h 窗口内红、只在历史黄）；夹具侧由
`tests/test_ids_contract.py::VerifyHarnessDoesNotRecordTest` 静态钉住（找 argv 列表，
**不要按 `run([` 找调用**——`CASES` 里先登记后执行的探针会漏掉，变异反证时全绿）。

**第七件事：写侧加的字段，读侧必须有一个消费点，否则算「没加完」。**

判据台账连着加了四列——`skipped`（K-14）、`red_count`/`yellow_count`（K-16）、
`details.reason`（K-18）、`dataset`（K-13）——每列都有单测、CLI 都打印，
而中控台对 `gov_check_run` **零命中**。于是「没跑」「没判」「静默」三种状态，
在屏幕上和「全绿」长得一模一样；`time_alignment` 静默 181 小时、`alert_sweep`
`ok` 却带了两个数，谁都不知道。这句话本来写在自己的注释里：
`runlog.STATUSES` 说「下游一处都不显示 skipped，它就是只进不出的死状态，
判据：grep 的消费点 ≥ 2」。

规矩是**同一个提交里交两样东西**：数据（字段/接口）与屏幕（谁把它显示出来）。
依据：Prometheus `absent()` 把「没有 series」与「值为 0」分成两条路；
DataHub `AssertionResultType` 单列 `INIT` / `INSUFFICIENT_DATA`；
dbt `run_results.json` 把 `status` 与 `failures` 放在两列。三家都在防同一件事：
把一个「不知道」显示成「零」。

怎么发现违反：`grep` 新字段名在 `app/web/`（或任一展示层）出现几次；
再用 `tests/test_board.py::PageWiringTest` 那种静态断言钉住——路由在不在、
`fetch` 在不在、渲染函数有没有被**调用**、几个维度词在不在、有没有把不同单位的数加起来。
测「数算得对不对」的用例挡不住这一条：它们全绿，而屏幕是空的。

顺带一条口径：**不同单位的数不许相加**。`alert_sweep.red_count` 是推送条数、
`data_contract` 是违约项、`time_alignment` 是错位行，第一版页面加起来显示
「442 个问题」——加法的前提是同单位，跨判据求和出来的数什么都不是。

**第八件事：计数是「有多少」，身份是「是哪几项」——两件事，缺后者等于没差集。**

`defect_fields` 上周红 5 行、这周也红 5 行，`red_state` 只能给 `persisting`：
「没人动」「清了 3 行又来 3 行」「5 行全换了」在屏幕上是同一行字——做事的人和没做事的人
长得一样。反过来更坏：把「这一轮没列出来的项」当成「已清掉」，页面会宣布一批不存在的修复。

规矩三条：① 每一行红的 `details` 都要带**逐项身份**（键），键取主键或带判据名的组合键，
不用整行、不用计数；② 列不出来就写 `red_items_omitted="not_enumerable"`，
**不许塞哨兵字符串、不许折成空集**（空集是「一项都没有」，不知道是「不知道」）；
③ 截断与键重复都要显式（`red_items_truncated` / `red_items_dup`），**任一侧截断或键重复，
差集一律不下结论**——被截断的全量算出来的 `cleared` 是假的。

依据：GX `result_format` 的 `unexpected_index_column_names` 要「primary key (PK) column(s)
or other columns with unique identifiers」；`include_unexpected_rows` 返回 EVERY row、
「unmanageable amount of data」——所以台账只放键、不放行；`partial_unexpected_count`
把「这是部分」做成显式参数，且 `partial_unexpected_index_list` 与 `unexpected_index_list`
字段分开；dbt snapshots 的 `unique_key` 要求「really unique」——键不唯一，差集就是噪声。

怎么发现违反：`grep red_items gov_check_run` 的条数应当跟着班次涨；
页面「逐项」列出现 `未写 / 列不出 / 超上限` 时，那一格**表示这一维没有结论**，读的人要先看见它。
静态闸 `tests/test_red_items.py::RecordSitesTest` 扫 6 个文件 12 个写点，全部要有交代
（注释与 docstring 里的说明文字先排除，否则闸变噪声——它只看「这段代码附近有没有提」，
看不出「提到了但传给了别的 dict」）。

失效条件：某道判据的红项数常态化破 `red_items.CAP`（现 500）→ 该补分组键，不是调大上限；
调大必须同时重算台账单行体积上限。`norm()` 只做 ISO/布尔/去空白，`1` 与 `1.0` 仍是两个键，
列类型混写时差集会误报。

**第四点（2026-12-12 补，K-21）：「用不了」有四种，别用一个词盖住；计数是真值、列表是样本。**
`unwritten`（写侧没交）/ `prev_omitted`（上次没写，等下一轮）/ `cur_omitted`（这轮列不出来）/
`dup_keys`（键重复）要动的人和时间完全不同，合成一句「列不出 13」只够报警，不够分工——
真库拆开后 8 道是「等一班就能差」，却旧文案说成「做不了」。所以 `totals.items_by_state`
按状态全量建桶（新增状态自动进桶），页面一词一人。
同时两条口径：**截断只截列表，不截计数**（GX：`unexpected_count` 是真值、
`partial_unexpected_list` 是 up to 20 的样本），页面必须同时说「共 N 项」和「仅列前 K 条」；
**`total` 缺失不许 `|| 0`**，说「项数未记」。
怎么发现违反：`grep "|| 0" app/web/static/index.html` 看有没有落在计数上；
`items_by_state` 的键集合必须等于 `ITEM_STATES`（`test_by_state_covers_every_state`），
页面词表必须等于同一集合（`test_page_status_words_cover_code_states`）——两处各守一半，
只改一处另一处会红。

**第五点（2026-12-12 补，K-22）：状态词必须带「原因码」，码与话分两列；字段名对不上内容的，一律先改名再说显示。**
「没判 3」这三个字底下藏着六种病：`empty_run`（判据空转）/ `no_baseline`（没有过去）/ 
`baseline_broken`（历史断代）/ `temporal_unregistered`（没登记事件列）/ `column_nullable`（列可空，该认下来）/
`tz_unstated`（时区没登记）。前四种该动代码或登记册，后两种该认下来不动——合成一个数，读者唯一能做的动作是「去查」。
所以：① `reason=not_judged` 必须带 `why`，且码必须在 `WHY_CODES` 里，漏码在 `_finding` 直接抛；
② `reason=violation` 不许带码——码只属于「没判」，不许兼职标注违约类型（那是另一维）；
③ 码是**类别**不是句子：人话留在 `notes` / `message`，页面把码翻成中文词再配「谁该动 / 等几轮」。

依据：k8s API conventions（Condition）——“Use of the `Reason` field is required.”、“This field may not be empty.”；
`Reason` 是 “the category of cause”，且 “intended to be used … **in summarizing occurrences of causes**”——
正因为要按类别汇总计数，才必须能分桶；`Message` 才是人可读的句子，两者不许互相兼职；
“the absence of a condition `status` should be interpreted the same as `Unknown`”——缺码只能记「原因未记」，不许默认成没事。

怎么发现违反：`grep "len(set(notes))" scripts/collect_issues.py` 是否还命中（那行把留痕算进了没判）；
`select jsonb_typeof(details->'not_judged') from gov_check_run` 必须是 `number`；
页面显示的没判数必须等于 `details.not_judged`；`not_judged_by_why` 各桶之和必须等于 `not_judged`。
闸：`test_value_domain.py::TestWhyInvariants`（4 条）+ 出口码 1 条、`test_collect_issues.py` 3 条、
`test_board.py::NotJudgedByWhyTest` 7 条 + 页面码表键集合 1 条。

失效条件：① 绕过 `_finding` 直接拼 dict 的地方能漏过不变量，只有按出口枚举的那条用例兜着；
② 新增码不改前端 `NW`，页面会把原始码原样吐出来（闸会红）；
③ 码若改成按「人该做的动作」合并（`no_baseline` + `baseline_broken` → 「等基线」），计数口径与 `unrecorded` 语义要一起改。
**类型契约也是这一条的一部分**：`board._count` 曾只认 `list`，而写侧写的是 int，真库 3 在页面显示 0——
「两份副本各自自洽、合起来错」是最难发现的一种，凡跨层传计数，读侧必须显式声明认哪几种形状。

**一句话版本：不看分母的绿，不算绿；没有过去的自己，「变了」也不算判过。**

**数据面改动前的必读**（笔记库 `90_生产骨架/34_E_数据面/`）：

> 笔记库是本地 Obsidian，仓库内点不开。本节是规矩本体，索引只指向更全的证据与方案——
> 具体案例、大厂原句、接口改造代码都放在笔记里，这里不重复。

| 笔记 | 什么时候读 |
|---|---|
| 不看分母的绿不算绿：判据的观测能力 | 本节全文：五条实测、根因分析、大厂对照（Google MLSys / ISO 25012 / Deequ / GX）、`Findings` 接口方案、渐变变异体设计 |
| 十六种数据形态：普查、业界对照、缺口 | 加新判据、判断某类形态有没有覆盖 |
| 缺失的写法：NaN 不是 NULL，所以没人认领它 | 碰 `missing_encoding`、非有限数、空值档位 |
| 三条判据的底气：中位数、不反推、未登记拒跑 | 改 `value_domain.py` 任一判据前 |
| 三种静默失效：删多了、没听见、记不到 | 判据要依赖「变化」而不是「当前值」时 |
| `35_F_判定与护栏/失败模式表（FMEA）：先列会怎么坏，再配判据`（F-49～F-51） | 加字段/加逐项身份/做差集前：先看这条在表里有没有编号，没有就先登记 |

依据=笔记《不看分母的绿不算绿》第六节：Google《Data Validation for ML》(MLSys 2019) 的
distribution skew（服务分布 vs 训练分布，无 baseline 算不出来）、ISO/IEC 25012 的 completeness
（问覆盖不问单点合法性）。「GX 的 `mostly=` 显式声明容忍比例」为口头，未核原文，本条不拿它当依据。

**拦不住什么**

- 这条规矩管「判据看得见多少」，不管「判据口径对不对」。口径错仍然只能靠评审与评测。
- 第 3 条靠人写，写成「暂无」也是合法填写——它能防遗忘，防不了敷衍。
- baseline 那一层（与上一次的画像比）还没做，所以「变了」目前只能靠人眼看两个时间点的报告。
  profile 快照落地后再补进本节；落地前，「源端停更」「分布渐变」这两类没有闸。

## 十七、审查分八个方向：漏掉哪一轴，那一轴的错就会留到下一轮

> 2026-12-12。起因是被问「审查应该分几个方向」。回头数 K-22 那次自审（DOC-168），
> 实际只走了四轴（功能边界 / 单位口径 / 测试会红吗 / 契约兼容），漏了设计归属、复杂度、
> 留档、安全出口。不是没看见，是**没有清单就走成习惯的那几条**。
> 一手依据：Google eng-practices《What to look for in a code review》把审查拆成十一项
> （Design / Functionality / Complexity / Tests / Naming / Comments / Style / Consistency /
> Documentation / Every Line / Context）；《The Standard of Code Review》给的判准是
> “reviewers should favor approving a CL once it is in a state where it definitely improves
> the overall code health of the system being worked on, even if the CL isn’t perfect.”
> ——审查是找「会让系统变坏」的，不是找「还能更好」的。

**必读索引**（笔记库 `90_生产骨架/35_F_判定与护栏/`）：

> 笔记库是本地 Obsidian，仓库内点不开。本节是规矩**本体**——判准、顺序、八句问、怎么发现缺轴；
> 索引只指向本体放不下的东西：十一项怎么合成八轴的逐条交代、四批审查的复盘、失效条件。
> 加一条轴、改一次顺序，先改本节；补案例，只改笔记。

| 笔记 | 什么时候读 |
|---|---|
| `审查八轴：顺序、每轴一句问、缺轴怎么发现` | 开审之前读一遍。四批复盘（K-22 只走四轴 → A 批八轴首跑 → B 批再审 → C 批凭据线）说清每轴抓到过什么；另有一条硬判据：**没有证据的「走了」等于没走**（②要有三处回读、④要有一次变异记录） |
| `失败模式表（FMEA）：先列会怎么坏，再配判据` | 审查抓到真缺陷时：先查表 A 有没有编号，没有就先登记。审查与 FMEA 是一条流水线的两端——F-62～F-64 就是 C 批按八轴逼出来的三条 |

一手材料四份（eng-practices《What to look for》/《The Standard of Code Review》、SWE Book 第 9 章、
k8s api-conventions）的原文位置与「十一项 → 八轴」的逐条取舍在 `DOC-169`；本节只抄每次要用到的那几句。

**顺序固定，因为轴之间有依赖**：

```
① 设计归属 → ⑥ 契约兼容 → ② 功能边界 → ③ 单位口径 → ④ 测试会红 → ⑤ 复杂度 → ⑦ 留档 → ⑧ 安全出口
```

设计错则后面全白改；形状不先定，②③ 没有东西可对；实测在前、问单位在后；
先确认护栏会响，再谈能不能简化；删之前要知道哪块真在用。

**每轴只问一句，答不出就写「本次不适用 + 为什么」：**

| # | 问句 | 答不出会怎样（本仓实例） |
|---|---|---|
| ① 设计归属 | 这块该不该存在、该并进已有 check 吗、现在做对吗 | 为一个还不存在的形状加整套码表；半年后没人敢删 |
| ⑥ 契约兼容 | 写侧形状变了，读侧知道吗？老行缺字段怎么读 | K-22 的 A-2/A-3：老行有数无桶显示裸数字、非 dict 形状让整页 500 |
| ② 功能边界 | 它真做了它说的事吗？在我不知道的形状下呢 | 只跑单测不看页面，页面上两个单位的数并列也发现不了 |
| ③ 单位口径 | 这个数是什么单位、分母是谁、给谁看 | A-1：`skipped`（条数）与 `not_judged`（格数）贴同一标签，页面成「没判 0（…2/…1）」 |
| ④ 测试会红吗 | 把代码改坏，这条断言会红吗 | 页面测试只断码表键集合，贴错单位永远绿 |
| ⑤ 复杂度 | 它比需要的更复杂吗？在解决还不存在的问题吗 | 六种「没判」码里有两个（可空列、没登记时区）其实该「认下来」而不是加码 |
| ⑦ 留档 | 三个月后还找得到「为什么」吗 | 审查结论只写在回复里 = 没交付 |
| ⑧ 安全出口 | 谁能读到 / 写到不该碰的东西（只读 DSN、出口白名单、`--no-record`） | 夹具跑真判据落了痕，读侧把探针当客户结论 |

依据原文（抄在这里，免得再去翻）：
- ③：k8s API conventions §Units——“Units must either be explicit in the field name
  (e.g., `timeoutSeconds`), or must be specified as part of the value.”
- ⑥：同文 Condition 段——“the absence of a condition `status` should be interpreted
  the same as `Unknown`.”
- ④：“Will the tests actually fail when the code is broken?” + “Tests do not test
  themselves, and we rarely write tests for our tests—a human must ensure that tests are valid.”
- ⑤：“Encourage developers to solve the problem they know needs to be solved *now*, not
  the problem that the developer speculates *might* need to be solved in the future.”
- ⑦：SWE Book ch09——“The description is the historical record for this change.”
- Every Line 的例外段：审不了全部就点名「我审了哪几块」，尤其 privacy / security / concurrency。

**怎么发现违反**：审查结论落 DOC 时，八轴各占一行，写「走了 / 不适用（理由）」；
`grep` 上一份审查文档里出现过几个轴号——少于 8 就要解释。没有这条，缺轴永远看不出来。

失效条件：①⑧ 与第十一节（prompt）不是同一件事，走过 ⑧ 不等于审过 prompt；
八轴是检查表不是评分表，走完不等于通过，判准仍是 Google 那句「improves code health」。

## 十八、口令与配置：一个入口、一条闸、一个次序

> 2026-12-12（`b49920b` 及前后两批）：`ro_reader` 口令进了公开仓；超管默认值散在 66 处 / 48 文件里；
> 轮换超管口令时脚本崩在「改完库、还没落盘」，把自己锁在门外一次。
> 三件事的根都是同一个：**把「这台机器上能连」当成了判据**。

1. **配置不进代码，口令尤其。** 判据不是「配了 env」，是 12-factor III 那句 litmus test：
   这份代码能不能随时开源。本仓（`2471494105/fde-portfolio`）**就是**开源的，所以这条从第一天起就红。
2. **超级用户连接串只许走 `pgdsn.admin(db=...)`；业务角色只许走 `mock-mes/dsn.py`。**
   不许在脚本里写完整 DSN，也不许转发一个裸字符串——`db` 必填，故意不给默认库名。
3. **闸是 `tests/test_no_plaintext_dsn.py`（8 条）。** 白名单只允许三类**非口令形状**：
   尖括号占位、`%s`/`{}` 格式槽、成对哑值（`u:p`）。`postgres:postgres` 永远不进白名单——
   **闸不该为夹具让路；让一次，它就不再是闸**（要放过的夹具，改夹具）。
4. **轮换次序：先生成并落盘，再改库，再四向验收。** 值丢了不可恢复；「文件比库新」只是连不上，
   重跑一次 `ALTER` 就回来了（幂等）。破坏性脚本每一步都要 `flush` 打印关键值。
5. **库侧两条硬限制**（踩过，别猜）：改 superuser 的口令必须 superuser 身份（丢了就只能用
   `pg_hba` 的 trust 窗口恢复）；`ALTER ROLE` 是工具语句、**不吃绑定参数**；`pg_hba.conf`
   改完要 `pg_ctl reload` 才生效（本机服务以 `NetworkService` 跑，普通用户发不了信号，得提权）。

**具体方案、一手原文与那次事故的时序**：Obsidian
`90_生产骨架/35_F_判定与护栏/凭据卫生：一手依据、本仓三条落地、一次自锁事故`。
本节只指路与立规矩；执行细节改笔记，不改本节。

**怎么发现违反**：`python -m unittest tests.test_no_plaintext_dsn -q`（整仓扫描，含 `*.sql` / `*.ps1`、
`mock-mes`、`fde-rag-demo`；扫到 < 150 文件直接失败，防空转）。
失效条件：闸只管「代码里没有」，不管「env 配对了没有」，也不管「历史里的旧口令还能不能用」——
后者只能靠库侧轮换，且轮换后要分开说「历史里有」与「还能用」。

## 十九、权限：只能读，不能声明；读不到就是 Unknown

> 2026-12-12：被问「你现在的权限模式是什么」，我照着上一轮的政策文字答了「按需确认」，
> 而同一轮的状态里写着 `full_access`；那一轮我删过备份、覆盖过 `pg_hba.conf`，一次确认都没弹。
> 根不是记错一个词，是**把 PDP（谁允许）搬进了自己嘴里**。

1. **权限是外部授予的约束，不是自我描述。** 任何关于「我能做什么」的陈述，必须指到一个外部读数
   （宿主给的 mode / 策略文件 / 库侧 GRANT），并带 `source` 与 `observed_at`。指不到 ⇒ 说「我判不了」
   并走最保守动作（问人 / 拒）；**不许用上一轮的话补位**。
   （依据：MCP 规范写明协议层 "cannot enforce these security principles at the protocol level"，
   授权责任在宿主实现；「状态缺失读作 Unknown」是 §十七 已在用的同一条。）
2. **default deny，且 deny 优先。** 没有明示允许就是不许；同一动作同时命中 allow 与 deny 时按 deny 走。
   「没人说过不行」不是允许。（依据：AWS 评估逻辑——决策从 default deny 开始、"An explicit deny
   overrides any allows"；Claude Code——"Deny rules take precedence over allow and ask rules"。）
3. **我只当 PEP，不当 PDP。** 破坏性动作（删除 / 覆盖 / 提权 / 发布）执行前必须有一次**外部**判定；
   判定的输入只能来自策略文件或人，不能来自我的记忆，也不能来自调用方自带的参数。
4. **权限沿调用链只降不升。** 子代理 / 子流程不许自设更宽的模式；父会话的收窄必须继续生效。
   （依据：Claude Code 子代理在 `plan` 下即便自设 `acceptEdits` 仍跑 plan，且 `bypassPermissions` 不继承。）
5. **拒绝也要留痕，且能回指策略版本。** 「谁、何时、依据哪一版策略、做了什么 / 被拒了什么」四件齐；
   只有允许的记录，等于没法证明拒绝发生过。
6. **要判一个动作就跑那一条；要动手就走那一个入口——都不许用记忆判**。
   判定：`python -X utf8 scripts/check_permissions.py --action fs.delete`
   （`0` 允许 / `2` 需人确认 / `1` 拒绝 / `3` 判不了；**`3` 与 `1` 同样处置**——判不了就当拒绝）。
   动手：`python -X utf8 scripts/act.py --action fs.delete --target out/x.json [--apply]`，
   它是破坏性动作的唯一入口——先问读数、再动手、每笔都写审计行。退出码
   `0` 做了 / `1` 拒 / `2` 待人确认（令牌只从 `env FDE_CONFIRM` 来，不从参数、不从策略文件）/
   `3` 判不了 / `4` 判定通过但本入口**未接入**该动作的代跑（只判不跑，别读成做完了）。
   读数在 `ops/permissions.json`，`source` 只收 `human` / `host`。

**具体方案、五条一手依据与三步慢改（S1→S3）**：Obsidian
`90_生产骨架/33_D_控制与编排/授权体系：没有 PDP 的 agent 只有自我约束`。
本节只立规矩；缺口与实施序在笔记里定，不回写本节。

**现状（不许说满）**：库侧已有最小权限与拒绝留痕（A4b/A4c/A4d），代码侧有明文口令闸八条。
**S2 已落地（2026-12-12）**：`ops/permissions.json` 是读数，`scripts/check_permissions.py` 是判定
（四态 `deny → ask → allow → 按 mode 默认`，`unknown` 与 `deny` 同处置），`tests/test_permissions_gate.py`
21 条守着它，`prove_gates.py` 三条变异证明它会红，CI 的 gates job 每轮跑一次。
**S3 已落地（2026-12-12，限定范围）**：`scripts/act.py` 是破坏性动作的唯一入口，先问读数再动手，
每笔（含被拒的）写一行审计到 `data/audit/act_log.jsonl`（本机 append，不入库）；
`tests/test_act_gate.py` 16 条守着它，`prove_gates.py` 的 `act_judge_bypassed` 证明它会红，
CI 的 gates job 每轮跑一次 `--selftest`。**它只接了一类真动作（`fs.delete`）**；
`git.push` / `perm.escalate` / `db.write` / `db.ddl` 判完退 `4`，不假装能代跑。
台账 §三十八 / §三十九 记着两批的四件事、两个真踩到的 bug（正则抓不住最朴素的 `MODE = …` 写法；
变异体先改中说明文字、代码原样），以及 `MAX_AGE_DAYS = 30` 这个**没有一手依据**、已标 TODO 的阈值。

**怎么发现违反**：① 问「这条结论来自哪一次读数」，答不出具体来源即为违反；
② `grep -rn "full_access\|bypass" --include=*.py` 出现写死的权限常量即为违反（S2 后由 CI 兜住）；
③ 破坏性动作没走 `scripts/act.py`，或审计文件里查不到那一笔，即为违反（S3 后由 entrypoint 兜住）；
   ④ 入口被告知了「这次用哪档」——比如有人给它加个 `--mode`——即为违反，那是把 PDP 交回被约束者。
失效条件：第 1 条管的是「我怎么说」，管不到「模型是否倾向于守规矩」；
S3 的门只管「走这个入口的动作」——直接在 shell 里 `Remove-Item` 仍在门外，那要宿主层 PDP，
本仓没有；审计是 append 的文本，能证明发生过、不能证明没被删过；prompt 注入那一层靠出口
字段白名单，不靠本节；CI 侧没有 `permissions.json`，走 runner env，不在本节范围内。

## 二十、写进去没人读，等于没写

> 2026-12-12（`D-93`）：`cite_note` 从 `D-90` 起就在台账里写，全仓**零个读点**——值班的人
> 在 CLI 上只看到「1 条未达预期」，而台账里那句「18 个数里 3 个没出处」没人打开；
> `unsourced_bare` 在报告里是一个键、汇总却回头读 `cite_stats.bare_conclusion`——
> 同一件事两个取法。两处都不报错：一处没人看，一处看得见的是 0。

1. **新字段必须同时给出读点，且读点只能有一个。** 加一个字段前三问：谁读它、在哪一行读、
   读到空值时红不红。答不出就不加。（依据：eng-practices《What to look for》「A particular type of
   complexity is **over-engineering** … or added functionality that isn't presently needed by the
   system.」，及同页「solve the problem they know needs to be solved *now*」。）
2. **同一事实只许一处取数。** 报告里同一个数出现两个键时，必须写明哪个是派生、读点落在哪一个；
   两边都读就是两把尺子（同 §十四）。
3. **`dict.get()` 不许当「没有就是 0」。** 读不到键要能区分「缺」与「0」——把缺读成 0 的那一行，
   平时和正确的一模一样，出事那天也不报错。（依据：Prometheus `absent()`：
   “returns an empty vector if the vector passed to it has any elements … and a 1-element vector
   with the value 1 if the vector passed to it has no elements.”）
4. **判过时不留噪音。** 人话只在红时出现（判过返回空串）；否则每轮十几条正常条目各带一句解释，
   读的人第三次之后就开始跳过整列。
5. **等价关系要写进代码注释，并且要有测试替它报错。** 「`cite_note` 非空 ⇔ 这一条红」这种话，
   等价断掉的那天必须由测试而不是由读者发现。

**具体方案（两处上屏、单一取数、三条变异体、六条反证、失效条件五条）**：Obsidian
`90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how` 第十八节；
仓内 `fde-diagnosis-agent/docs/20261212_182_写进去没人读等于没写.md`。本节只立规矩。

**怎么发现违反**：
① `grep` 新字段名只命中一处、且那一处是赋值左值——写了没人读；
② 同一个数在报告与汇总里各读一个键（`grep '<原始键>'` 命中两处、其中一处在汇总）——两把取数；
③ 汇总行写成 `sum(... if (r.get("…") or {}).get("…"))` 这种「缺就是 0」的形状——「没有」被读成 0。

失效条件：① 上面三条只能抓粗形状，文档里的自然语言引用不进 `grep`；
② 中控台至今没有巡逻页，本节只能保证「在 CLI 上看得见」，保证不了「每天有人看」；
③ 变异体只覆盖 `cite_rule` 的三处判定点，「写了没人读」本身仍没有自动闸；
④ 巡检若改由调度器跑（无人看 stdout），`cite_note` 与 `cite_fail` 仍在台账里，但没人被它挡住——
那时该补的是界面，不是再写一条注释。

## 二十一、同一格两个值：先对齐起点，再谈判分

> 2026-12-12（`D-78` + `D-79`）：`devices`（档案面）与 `facts.device_fact`（事实面）是同一批
> 设备属性的两个出口。种子只重放 `devices`、一个字不写 `facts`，于是每复一次位两层必然分叉
> 32 处；`inspect_device` 的同一次返回里两套值并排给出，模型照工具回答，判据只认事实面——
> 27 条里 15 条被判「设备事实无法回指」，一条都不是模型写错。同一件事 12-04 已经撞过一次
> （40.7%），当时用库外脚本绕过，没落进复位。

1. **起点要可复现，而且每一层都要回到同一个起点。** 「复位 = 清表 + 重放种子」只对种子写过
   的那些表成立。任何一层的数据来自另一条链（SCD、物化、外部同步），复位后必须**现推一次**
   再断言，不许假设它跟着种子一起回去了。（依据：Anthropic《Demystifying evals for AI agents》
   Step 4「**Unnecessary shared state between runs … can cause correlated failures** due to
   infrastructure flakiness rather than agent performance」，及「these trials are not independent
   … the eval results become unreliable for measuring agent performance」。）
2. **同一个值只许一处写点。** 一处写、另一处派生（视图/生成列/同步链）；两处都写，就一定会有
   两个值，而第二个值得等到判据红的那天才被发现。（依据：PostgreSQL《Generated Columns》
   “A generated column cannot be written to directly.”「updated whenever the row changes and
   **cannot be overridden**」。）
3. **复位之后断言的是「同源」，不是「行数对」。** 行数相等只说明表回来了，不说明值回来了；
   逐键比对要指名设备号、键名与两侧的值——只说「不一致」的告警等于没写。
4. **判据按 ref 的语义分层，不按「哪个值能对上」。** 后者等于让模型选尺子：引用写错时，判据会
   在两层里挑一个对得上的，把写错判成写对。（依据：同上 Step 5「it's often better to
   **grade what the agent produced, not the path it took**」；CORE-Bench 的「rigid grading that
   penalized “96.12”」就是同一类 grading bug。）
5. **跨层容忍必须可见。** 两层确实分叉、模型点了另一层时可判过，但必须计数上报告、口径进指标
   辞典，并写明「这个数非零时该轮不能当基线」。静默放行等于把分叉藏起来。
6. **降级要连判据一起降级。** 缺一层证据（旧轨迹没有新字段）时，退回旧口径要**整套**退：结构
   检查、值比对一起回到旧样子。只退一半，就会出现「旧轨迹反而少判两条」的假绿。
7. **放宽任何一条结构检查，必须同时给出替代保护。** 例：档案面那条不再查「行是否关闭」（它没有
   历史），替代保护是「值必须逐字相等」，写进文档而不是只在代码里。

**具体方案（复位链三步 + 两道闸、分层判据、`profile_vals` 采集、`LEGACY_OPTIONAL`、七条反证、
失效条件五条）**：Obsidian `90_生产骨架/00_地图与原则/官方文档对照：诊断Agent模式的一手依据与
自研Know-how` 第十九节；仓内 `fde-diagnosis-agent/docs/20261212_183_两层分叉起点错不是模型错.md`。
本节只立规矩。

**怎么发现违反**：
① 复位函数里只有「重放种子」而没有对其他层的补偿动作——`grep -n "reset" eval/trials.py` 之后
   看后面有没有第二步；
② 同一个字段在两张表里都出现、且两张表各有写入方（`grep` 列名，看 `UPDATE`/`INSERT` 目标）；
③ 判据里出现 `if field in A or field in B` 这种「哪边有值比哪边」的形状——那就是让模型选尺子；
④ 报告里有容忍计数、汇总里没有——容忍变成了隐形。

失效条件：① `devices` 若改成 `stg.devices` 的派生面，第 2 条的「一处写点」才算真正做到，本节
在那之前只能保证「复位后同源」；② 分叉检测只覆盖 `eval/layers.FIELDS` 里 7 个键，新增字段忘了
登记就漏检（漏检方向，不是误报方向）；③ 跨层容忍的判定粒度是「claim 的值或正文命中任一层」，
不是「两套口径都被点出」——后者需要句子级引文，本代没有；④ 旧快照（41 份）走降级分支，等于用
旧口径被验证，新口径只在新录的轨迹上成立。

## 二十二、红的归属：五态、两本账、一条闸（2026-12-13，DOC-184）

规矩：

1. **一条红只允许五种下落**：`permanent`（样本设计如此，判据需要靶子）/ `fixable`（人工可修，带
   `due`）/ `external`（外部事实，本仓库修不了，带 `owner` + `review_by`）/ `overdue`（说好要修却
   没修）/ `unregistered`（没登记）。前三种不阻断，后两种阻断。
2. **`due` 只属于 `fixable`。** 任何别的态挂 `due`，到期就会按日历变红——2026-12-13 那次整轮阻断
   就是这么来的（`ref_integrity` 是靶子，却登成可修并挂 `due 2026-12-10`）。
3. **`external` 不是放行。** 它必须能回答「在等谁」（`owner`）与「什么时候复查」（`review_by`）；
   有出口的节，红会转成客户问题单。`review_by` 过期只打印提醒、不阻断，因为到期日证明的是时间
   过去了，不是事实变坏了（依据：AWS Well-Architected `OPS06-BP01`「Every alert maps to a
   documented and ideally automated response, with a clear owner and escalation path.」）。
4. **豁免必须显式写出来。** 缺 `why` 按未登记处理，不静默放行（依据：dbt《freshness》「To
   exclude a source from freshness calculations, explicitly set `freshness: null`.」）。
5. **两本登记账必须说同一件事。** 红账 `data/mapping/gate_states.json`（`check_schema` 读）与
   覆盖账 `eval/observer_expect.json`（`check_gate_coverage` 读）的节集合、日期、定性由
   `scripts/check_registry_consistency.py` 对着判；新增只在一本里的节，要么补另一本，要么写进
   `ALLOW_OBSERVER_ONLY` 并给理由。
6. **同一个结论只许一个人读。** 判「这条红该不该阻断」的那处代码必须同时看到归属与到期日；
   两处各判一半，就会一边阻断、一边以为明年才到期。

**具体方案（五态字段、三条自检、五规则、白名单、取舍与失效条件）**：Obsidian `90_生产骨架/
00_地图与原则/官方文档对照：诊断Agent模式的一手依据与自研Know-how` 第二十节；仓内
`fde-diagnosis-agent/docs/20261213_184_到期日不是判据.md`。本节只立规矩。

**怎么发现违反**：
① `grep -n '"due"' data/mapping/gate_states.json` 之后看那一条的 `state` 是不是 `fixable`；
② 同一节名在两个登记文件里各出现一次、日期不同——直接跑 `scripts/check_registry_consistency.py`；
③ 某条阻断在说明里答不出「谁在等 / 做什么」——那就是 `unregistered`，不该有豁免；
④ 有人把 `review_by` 往后改而不是重新判一遍——这是把登记型用成永久豁免。

失效条件：① 白名单是唯一绕过规则 5 的口子，理由写不清就不许加；② 本闸只比两份 JSON 的结构，
不比「红现在是否还在」——那要分别跑 `check_schema` 与 `check_gate_coverage`；③ `check_schema`
聚合仍会因 `device_station` 拒跑返回 3，「无结论」不等于「通过」。

## 二十三、库里的表必须有人认领（2026-12-13，DOC-185）

规矩：

1. **契约是双向的。** 「登记 → 真库」查的是登记的列还在不在；「真库 → 登记」查的是库里有
   没有没人认领的表。只做前一半，等于默认「写了就是有」——2026-12-13 实测 `fde_client`
   16 张表登记 7 张，未登记的 9 张里 6 张正被判据代码读。
2. **未登记的表不是「没判据」，是「没有契约」。** 没有列级 `domains`（`range`/`enum`/
   `temporal_role`），量纲与停更判据在它身上**永远绿**；那个绿的意思不是「检查过没问题」。
3. **豁免必须写 why / owner / review_by。** 缺一个按未登记处理（依据：dbt《freshness》
   「To exclude a source from freshness calculations, explicitly set `freshness: null`.」）；
   `review_by` 过期只提醒、不阻断（同 §二十二：到期日证明的是时间过去了）。
4. **声明只有被验证时才是契约。** 依据：dbt《contract》「When the `contract` configuration
   is enforced, dbt will ensure that your model's returned dataset exactly matches the
   attributes you have defined in YAML」。登记文件躺在 `data/mapping/` 不算数，要被闸读。
5. **拿不到库就退 2，不许绿。** 「没观测到」和「观测了没问题」必须是两个退出码；
   把连接失败当绿，等于让这道闸在它最该开口的时候闭嘴。
6. **治理表与客户表分开处置。** 我方 `gov_*` 的权威结构在 `data/schema.sql`，登进客户源端
   契约会把两个写方混进一份文件；客户面（`md_*` / `biz_*`）必须登记。

**具体方案（五条判据、四份新登记、五条豁免理由、两个踩坑、失效条件）**：Obsidian
`90_生产骨架/34_E_数据面/库里有、没人认领的表`；仓内
`fde-diagnosis-agent/docs/20261213_185_库里有没人认领的表.md`。本节只立规矩。

**怎么发现违反**：
① `python -X utf8 scripts/check_client_registry.py` —— 红就是有人没认领；
② `ls data/mapping/source_schema/*.json | wc -l` 与 `information_schema` 的表数对不上；
③ 某条豁免的 `why` 只有「暂不登记」四个字——那是没有理由；
④ 判据在读某列，而那列不在任何登记文件里（grep 列名 + grep 登记）。

失效条件：① 豁免白名单人手维护，没人看提醒就等于永久豁免；② 只看 `public` 的
`BASE TABLE`；③ 本闸不判契约写得对不对（`domains` 留空依然合规，那条列就是不会被值域判据碰）。

## 二十四、结论要写「它什么时候不再成立」（2026-12-13，DOC-186）

`§二十三` 的闸回答「现在有没有人认领」。它成立依赖四条**当时为真**的假设；本节的规矩是
把假设写成会被机器读的提醒，不改判据、不改代码结构。

规矩：

1. **每条判据都要能说出它依赖哪几条「今天为真」。** 最少四类：只有一个真客户、豁免有人
   复核、CI 的库能代表真库、契约有列就算数。说不出来的，等于没想过它怎么坏。
2. **「旧假设已经失效」判红，「该有人签字了」判黄。** 前者不需要人判断就能说「说的和实际
   不符」（例如出现第二个走真库的客户：代码只查一个前缀，另一家永远不会被任何闸看见）；
   后者是到期、CI 未覆盖、空值域——**到期不阻断**（同 `§二十二`/`§二十三`：到期日证明的是
   时间过去了，不证明事实变坏了；12-10 那次连红三天没人看）。
3. **豁免的 `review_by` 是签字请求，不是自动延期。** 到期只有两个动作：重新签（写新日期与
   理由）或转真信号（让它红）。两个都不做，就是把显式豁免退化成永久豁免。
4. **CI 的绿要把分母说全。** 「观测 N / 登记 M / 未观测 K」三个数一起报；只说「每张表都有
   人认领」而实际只建了 4 张表，是把小样本结论说成大样本结论。
5. **新增 CI 步骤后必须用严格 YAML 解析复验。** 重复键不报错、取后一个：2026-12-13 就发生
   过「认领步骤的 `run` 被上一个步骤的 `run` 顶掉」，闸一次没跑，CI 全绿。判据是「解析后
   打印每一步的 name 与 run」，不是「文件看着对」。
6. **只认真客户。** `observed_via=csv_header` 的 `client_a` 是夹具，不算第二家客户；这条
   过滤写在闸里，写错就是每天误红。

**具体方案（四条判据 F1–F4、颜色理由、阈值依据、17 条单测、反证）**：Obsidian
`90_生产骨架/34_E_数据面/库里有、没人认领的表`（第九节）；仓内
`fde-diagnosis-agent/docs/20261213_186_未来会烂在哪：四条假设的提醒.md`。本节只立规矩。

**怎么发现违反**：
① `python -X utf8 scripts/run_gates.py`（提交前那一条）—— 里面有它；单跑 `scripts/check_future_breaks.py` 看细节：红只有 F1，黄是签字/记账；
② `--today <未来日期>` 跑一遍，看 F2 是否如期说话；
③ 严格 YAML 解析 `ci.yml`（重复键抛错），并打印每步 `name::run`；
④ 某条豁免的 `review_by` 挂了但没人记得为什么是那天——那日期是猜的，不是复核节奏。

失效条件：① 闸只能保证「不沉默」，不能保证「有人回应」；② F1 只认走真库的客户，CSV/API
接入的第二家不会红；③ F3 用正则数 `CREATE TABLE`，视图/`SELECT INTO` 数不到。

## 二十五、闸要自己说「我在哪一环」（2026-12-13，DOC-187）

`§七` 的 `run_gates.py` 原来把闸写死在 `GATES` 里。它挡得住「表里的脚本不存在」，挡不住
「新加的闸没进表」——那一道永远不跑，汇总照样显示全过。`§二十四` 修的是「结论什么时候失效」，
本节修的是「闸自己有没有家」。

规矩：

现状（2026-12-13 P5 起库第一段）：**51 道闸 = 30 道薄壳（转发）+ 4 道聚合闸（`check_schema` 15 节 / `check_eval` 11 节 / `check_sync` 4 节 / `check_docs` 3 节）+ 17 道单闸**；受判对象 50 个；未分类 0；**19 道会拦人的闸（含 R2/R3）全部带 `prove`，且证的方法体里必须真有一句断言**；薄壳背后 33 节的补证顺序由**覆盖普查**定（不是「节名被提及几次」，量具是 `scripts/section_coverage_census.py`，它没有 `GATE`、不是闸），**七节已有自己的反例（`docs_index` 9 / `device_station` 7 / `freshness` 6 / `ref_integrity` 3 / `defect_fields` 3 / `alarm_ack` 3 / `data_contract` 3 = 34 条，另有夹具自检 5 条）**；要库的证走 `tests/pgfix.py` 的临时 schema（库名只认 `fde_test*`），CI 的 `postgres` job 建空库 `fde_test`。

1. **每道闸在文件末尾写 `GATE`（八字段）**：`label / judges / ring / deps / severity / owner / promotion / budget_s`。
   `judges` 是受判对象（`实体:维度`，如 `client_table:claimed`），同一个键只许一道闸声明。
   它不是注释，是 `scripts/gate_manifest.py` 用 AST 读的唯一入口；**新闸不写门籍，测试直接红**。
2. **环按资格分，不按主题分**：R0 提交前（≤60 s，不连库）→ R1 合并门（≤300 s）→
   R2 真库契约（≤900 s）→ R3 周期/发布（≤3600 s）。预算档照抄 Bazel 的 `size→timeout`，
   整批上限照抄 AWS `OPS05-BP02` 的十分钟。**`deps=db` 的闸不许进 R0/R1**（TAP 只收 hermetic 的）。
3. **`warn` 不拦人，但必须被报出来**：`severity="warn"` 的闸红了只算黄，且不许同时标 `blocking`
   （dbt：warning 不是 error）。
4. **`owner` 必须是真实存在的路径**：失败要指到「该动的东西」，否则报出来也只是机器式响应
   （SRE「Every page should be actionable」）。
5. **超预算记黄、不判红，但要在输出里露头**；整批超十分钟时，动作是把慢闸往 R1/R2 挪，
   不是把上限调大。
6. **未分类的闸记在 `data/mapping/gate_unclassified.json`，只许减**：分类一批删一行；
   已分类还留在基线上，测试会红——基线不许退化成第二张手写清单。
7. **加闸的人自己归类，不许丢进基线。** **2026-12-13 P3 收口后基线是空的（`count: 0`）**，
   新闸没有 `GATE` 一律红，已经没有「先记进基线」这条路；`LEGACY_36` 只用于证明
   「基线从没涨过」。
8. **退出码 3 = 拒跑，进「未观测」桶**：`0 全过 / 1 红 / 2 没测成 / 3 有节拒跑` 是仓库既有四码
   （见 `check_schema.py` 头部）。runner 把 3 与 2 同桶：不算绿，也不冒充红。
9. **跑闸留账：`--ledger` 往 `gov_check_run` 写一行**（`check_id=gate_<脚本名>`，环与预算进 `details`）。
   不新开表、不加列——这张台账已有 18 个脚本在写，再开一张就是两本账。写不进去只报黄、不改退出码，但必须露头。
10. **CI 不再逐个点名闸。** `.github/workflows/ci.yml` 的 `gate-r0` job 跑
    `python -X utf8 scripts/run_gates.py --ring 0`；新闸写进门籍就自动进 CI。R0 里有 5 道在
    `docs` / `gates` / `numbers` 三个 job 里仍逐个跑（多 17 秒换更好的归因），等 `gate-r0` 连绿若干轮再删重复步骤。
11. **`judges` 撞车查得出，就报出来。** `scripts/check_gate_claims.py`（R0）同一个键被两道闸声明就退 1。
    它只能查「声明相同」，判不出语义重判——所以分类时人要读一遍。
    同一对象确实要两道闸（写侧/读侧），把键拆成 `x:write` / `x:read`，**不给同一键放行**（放行就是把重复合法化）。
12. **判十几件事的聚合闸写列表，薄壳写 `delegate:`。** `judges` 可以是 `list[str]`：每个元素对应它的一节，
    且**元素维度必须等于节名**；`check_schema` 15 条、`check_eval` 11 条、`check_sync` 4 条、`check_docs` 3 条。
    薄壳（判据已搬进聚合闸某一节、文件只为旧路径留着）写 `delegate:<聚合闸>#<节名>`。
    这两条让 `check_gate_claims.py` 能查第二、第三件事：**壳指的节必须真被声明**、**门籍的节清单必须与代码对得上**
    （读模块级 `SECTIONS` 或 docstring 的 `1. xxx` 编号清单；**读不出只打提示，不假装核对过**）。
13. **会改源码的闸标 `mutates: true`，结构上进不了 R0/R1。** 变异探针是「改源码 → 跑测试 → 还原」，
    不是 hermetic（SWE ch.14 的 TAP 资格）。这是可选字段，但写错方向（该标没标）会被下面第 14 条兜住。
14. **跑完核对工作区：残留不是「红了」，是「这道闸改坏了仓库」。** `run_gates.py` 在整批首尾各取一次
    源码快照（`app/`、`eval/` 下 `.py` 的 `(mtime_ns, size)`），并对 `mutates` 的闸前后各取一次；
    跑完签名变了就判红并点名文件（压过它自己的退出码）。已经脏的文件不算本闸的账；快照拿不到就打一行
    `[黄] 这次没核对工作区`，**不许装作核对过**。用快照不用 `git status`：0.15 s 对 0.4–0.5 s，
    整批跑只多 0.3 s。**判红只是让人看见，清干净还得 `git checkout --`**——还原走 `try/finally`/atexit 仍是欠账。
15. **会拦人的闸必须带 `prove`：一条能把它顶红的用例。** 可选字段，形如
    `tests.<模块>.<类>.<方法>`；`gate_manifest.problems()` 核四段格式并用 AST 找到那个类与方法，
    **指不到就是白条，判红**（白条比没写更坏——它看起来已经证过了）。
    谁必须有：`severity=block` + 不是薄壳。**环不参与门槛**——证是 `tests/` 里的 hermetic 单测，
    闸自己要不要库/mock/模型，跟「证跑不跑得起来」是两件事；第一版只写 R0/R1，漏掉的正是数据侧那 6 道。
    三查在 `scripts/check_gate_prove.py`（R0 / `warn` / `informing`）：缺证只 `[warn]`（机制先跑通）、白条判红、
    **一证多用判红**（一条证只证一道闸，共用等于两条都只证了一半）。
    **硬拦在单测**：`tests/test_gate_prove.py` 的 `test_real_repo_block_gates_all_have_proof`——
    新加闸忘写证，`unittest` 当场红，不用等这道闸升 `block`（门槛已含 R2/R3）。
    方法体里还必须真有一句断言（`assert` / `self.assertXxx` / `self.fail` / `assertRaises`）——
    **`def test_x(self): pass` 也是白条**：它每次都会跑、永远绿、什么都不判。
    它**不证**什么，写在脚本头里：证「存在、有断言、会被跑」，不证「那句断言断的正是这道闸该红的事」
    （`assertEqual(1, 1)` 照样过关，已知假绿入口，不假装解决）；只认一种形状；一证多用只查字面相等。

16. **要库的证不连「这台机器恰好有的库」，走 `tests/pgfix.py` 的临时 schema。**
    每条用例自己建表、自己删；判据用 `--dsn=` 指过去（`options=-csearch_path=t_…`）。
    两条硬边界：库名必须 `fde_test*`（指错即 `RuntimeError`，**不跳过**——跳过会让人以为这台机器没库），
    没库才 `SkipTest`（CI 的 `postgres` job 建它，并对 `skipped=` 判红）。
    为什么不是建库：`fde_rag` 是参考线、`fde_client` 是客户模型（在 mock-mes），第三个库只装测试自己的表，
    空库一条数据都不要——否则又回到「两份要同步的真相」。
    **例外只有一种**：判据写的是全限定名（`facts.device_fact`）或故意跨两个库时，schema 夹具改不动它，
    改用 `make_database()` 整库夹具（`CREATE DATABASE fde_test_*` / 退出 `DROP … WITH (FORCE)`，
    实测 0.43 s/个，比 schema 贵两个数量级，所以只给那一节用；样板见 `tests/test_facts_section.py`）。
    **进门前先问一句「它会清库吗」**：`ds_delete` / `ds_incremental` 一进门就 TRUNCATE
    主表、水位、隔离区、状态表——过去它们只连着本机 `fde_sandbox`，于是「这一节会不会红」
    只有人肉看屏幕一条路。这种节**必须**认 `--dsn=`，夹具才敢跑。
    **夹具自己不许留在事务里**：`data/schema.sql` 带 `BEGIN; … COMMIT;`，`apply_sql()` 会把这两句
    跳掉并在跑完核 `transaction_status`——留着打开的事务，症状不是报错，是被测那一节**挂死**
    在锁上（2026-12-13 卡了两分钟才看出来）。同理，判「表里有哪些列」的查询不许写死
    `table_schema='public'`，用 `current_schema()`：写死之后夹具里查不到列，判据会变成
    「业务列 0 个、未纳入 0 个」这种**什么都没比的绿**。

17. **一节的取数只认一个来源：`--dsn` / `--table` 传到哪，那一节就只能读到哪。**
    出现「A 子判据按参数、B 子判据按默认值」就是接线错（`status_policy` 2026-12-13 就是这个样子：
    `--dsn` 进了 `check_db_states`，取工单行那条 `load_wo_rows()` 还连着客户库——已修，见 DOC-187 五.26）。
    这种错不会让闸变红，只会让「他换了库以为验过了」——所以要在改那一节时一起修，
    不许等夹具指不进去才发现。
    **默认值不同不算错，参数来了不跟着走才是错**：B（词表，本家库 `work_orders`）与 H（工单行，客户库
    `public.biz_work_order`）本来问两个问题；错的是调用方点了库，而其中一处还站在原地。
    证法两种，都要有：`load_wo_rows` 认参数（真库读出一行）+ **把 `load_wo_rows` 换成假函数截住调用**
    （锁「传没传」，比锁行为更靠前）——见 `tests/test_status_policy_scope.py`。
    两个变异体各只顶红一条：把 `load_wo_rows(wo_dsn, wo_table)` 改回 `load_wo_rows()` 红在截调用那条，
    把 `check_db_states(policy, dsn, table)` 改成 `check_db_states(policy)` 红在端到端那条。
