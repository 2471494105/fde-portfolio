"""这条结果属于哪个代码版本。

代码基线（Git）和运行时轨迹（runs/*.jsonl）的接点。没有它，93 条轨迹只能说明
"某天跑过"，不能说明"哪个版本跑过"——出了回归连是哪个改动引入的都定位不了。

刻意不 shell 出去调 git：这台机器 git 装了但不在 PATH（实测 `git` 命令不可用），
所以直接读 .git 里的文件，任何异常都返回空串，绝不拖累主流程。
"""

import functools
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 会让历史结论失效的文件。判断标准不是"只算模型可见行为"，而是
# **改它之后，同一批用例跑出来的数字可能变**——图拓扑、state 字段结构、
# 判据口径，三者和 prompt 一样能让旧报表失去可比性。
BEHAVIOR_FILES = (
    "app/graph/nodes.py",
    # 提示词（2026-12-04，D-75）：三个 prompt 常量从 nodes.py 搬到这一份。
    # 位置变了、文本一字未改（搬移前后 sha256 相同，PromptRelocationTest 钉住），
    # 但它**必须留在行为轴里**：prompt 变了模型看到的东西就变，基线要作废。
    # 抽成文件只为三件事——可读、可 diff、可按文件算 prompt_hash 做诊断；
    # 不是为了把它从 code_hash 里拿出去。理由见 code_hash() 注释与 prompts.py 头部。
    "app/graph/prompts.py",
    # 2026-11-30 方案 A（DOC-99）：nodes.py 的判定 / 取数 / 拼装三层搬进了这三份。
    # 不登记就等于"搬出去的那部分改坏了，指纹还说代码没变"——和上一段
    # diagnosis.py 改名是同一个坑，这次提前堵上。
    "app/graph/policy.py",
    "app/graph/io.py",
    "app/graph/compose.py",
    # 判据链（2026-12-01 补登记）。DOC-95 修复①把引用校验从 nodes.py 抽成这个纯函数
    # 模块，抽的时候只记得"判据该独立"，忘了它仍**在模型运行链上**：`nodes.py`
    # 行 1055 调 `claims.verify_final(...)`，返回的 ok / blocked / fails 直接进 state
    # 并发 trace——也就是说改它，模型这一轮看到和吐出东西都会变。
    #
    # 不登记的后果是静默的：`_value_match` 的容差从 0.02 改到 0.005，一条本来
    # 被判过的引用会翻红，而 code_hash 与 grader_hash 一格不动，两份报告继续
    # 声称"同轴可比"。这和本元组开头那句标准"改它之后同一批用例跑出来的数字
    # 可能变"完全对得上，只是抽模块那次没人回头补这一行。
    #
    # 为什么放行为轴而不是判据轴：它同时是**被跑的东西**和**判定的一部分**。
    # 归判据轴会让"模型行为变了没"失去依据（改判据同时也改了 trace 内容）；
    # 宁可把它记成行为，也不要让它落在两根轴之间的空地上。
    "app/graph/claims.py",
    # 图拓扑：路由函数的输出和 add_conditional_edges 的映射表决定能走哪些边。
    # 2026-11-19 的 KeyError: 'plan' 就是这张表少一个 key——那次修复改变了
    # 可观测结果（原来崩、现在跑得通），但它曾经不在这个列表里，hash 纹丝不动。
    "app/graph/build.py",
    # 字段结构：加一个字段就是多一份可观测输出。
    "app/graph/state.py",
    "app/graph/llm.py",
    "app/tools/schemas.py",
    "app/tools/workorder.py",
    # 工具实现。同一个 schema 背后一次能给多少，由这三份决定——2026-11-19
    # 修 A3 绕路时，schema 本身没说错，是取数实现一条 SQL 只聚合一个维度。
    # 只登记 schemas 就会漏：改实现不动指纹，报告却继续声称"与旧基线可比"。
    #
    # 2026-11-30 修复②（DOC-98）之后 diagnosis.py 已并入 inspect.py。这条必须
    # 跟着改名：文件不存在时 code_hash 拿文件名本身顶上，于是四个面合并这种
    # 大改会被记成"代码没变"，指纹继续替一份不可比的报告背书。
    "app/tools/inspect.py",
    # 工具注册表：名字 → 实现。它错了，模型调的工具会落到别处或不存在，
    # 同一份 schema 跑出来的数字也会变。
    "app/tools/__init__.py",
    "app/tools/manual.py",
    # hint 文案随响应回给模型，改它就改了模型下一轮看到的东西。
    "app/tools/hints.py",
    # 数据接入层（2026-12-01 补）：映射与装载决定「进库的每一个值」。
    #
    # 判断标准还是本元组第一句「改它之后同一批用例跑出来的数字可能变」。映射一改
    # （equip_no→device_id、日期格式、scale 0.01），库里就是另一批数据，agent 查到
    # 的档案和误判率跟着变，而 code_hash 曾经纹丝不动——报告继续声称与旧基线同轴。
    # 这正是 G4 那段注释担心的「data/ 之外的新输入」，只是它以代码形态出现：
    # 比 prompt 模板更隐蔽，因为没人会想到去看数据层。
    #
    # 刻意只登记**决定进库内容**的那几份：读取形态（pg/csv/rows）、翻译（mapping）、
    # 三个决策纯函数（incremental 谁进主表 / facts 谁开谁关 / delete_sync 谁标删）。
    # 同目录下的 checks / issues / alerts / runlog 是检查与观测，不改进库值，
    # 登记它们只会让"调一句告警文案"把整条基线判成不可比。
    "app/ds/pg.py",
    "app/ds/csv.py",
    "app/ds/rows.py",
    "app/ds/mapping.py",
    "app/ds/incremental.py",
    "app/ds/facts.py",
    "app/ds/delete_sync.py",
    # 映射配置与映射代码同权：字段名、日期格式、scale 全在这份 json 里，
    # 改它等于改 mapping.py。不登记的话，「换一家客户的格式」这种改动在四轴上
    # 完全不可见——而它恰恰是最常发生的那类改动。
    "data/mapping/client_a.json",
    # ---- 2026-12-02 补登记（D-4）：评测链上「决定判决却不在轴里」的四个 ----
    #
    # 判断标准还是第一句。这一批是 `scripts/check_axis_completeness.py` 从
    # import 闭包里扫出来的，不是想起来才补的——补之前它们四个都满足
    # 「改了同一批用例的数字会变，而四个指纹一格不动」。
    #
    # mock_qms/server.py：**这是 D-4 的原案**。它不在 `app/` 下，所以历次
    # 「把工具层一定登记干净」的讨论都不会想到它。但它决定了 W3 的判决：
    # `_idem_key` 取不取日期（取了，同一台设备第二天能再建一张单）、去重
    # WHERE 的黑名单（少一个状态，同一条会被建两次）、返回体的 `code`
    # （它一改，200+业务码这条陷阱就不再是陷阱）。反证：给 `_idem_key`
    # 加回 `day`，code_hash 一格不动，第二次建单从 `deduped=True` 变新建。
    "mock_qms/server.py",
    # app/ds/__init__.py：**选哪个数据源**。七个源文件早就在轴里了，唯独
    # 「选谁」的开关不在——分支不记账、叶子记账。FDE_DS 一改，同一批用例
    # 查的是另一个库。同目录 docstring 还写着「本目录当前不参与 code_hash」，
    # 而实现已登记了 7 个文件：那句注释是写轴之前的话，留着会把下一个人领错。
    "app/ds/__init__.py",
    # app/tools/db.py：全项目对业务库的唯一入口。一行就能把连接串换成别的库，
    # 而工具层、判据层一个字不动。
    "app/tools/db.py",
    # app/graph/persistence.py：`use_checkpoint` 时多轮能不能接上上一轮。
    # 它坏了，多轮用例的三条会从「接上了」变成「每轮从零开始」——而这是
    # 评测里真实存在的开关（run_eval 的 workers==1 就走它）。
    "app/graph/persistence.py",
    # ---- 2026-12-02（晚）补登记：起跑前清库把 reset 拉进了评测链 ----
    #
    # mock_qms/reset.py：评测起点由它决定。原来 `run_eval.py` 的注释写着
    # 「表本身在每个全量开始前由 mock_qms/reset.py 清空」，但没有任何调用，
    # 于是全量跑完留两张单（WO-20261202-001/002），下一轮的 I9 走「有单」分支、
    # W1 第 1 轮直接 dedup。改成起跑前真调它之后，它就在闭包里了——
    # 而它清哪些行、清不清，直接改同一批用例的数字。这与 `mock_qms/server.py`
    # 是同一个形态（D-4），只是它在起跑侧而不是服务侧。
    "mock_qms/reset.py",
    # app/ds/status_policy.py：客户「闭环」口径的唯一来源。`reset.py` 的
    # `_open_rows()` 用它挑出「还占着幂等键」的行，服务端去重 WHERE 也用它。
    # 改一个未闭环状态词，同一台设备第二天能不能再建单就变了，而 code_hash
    # 原本一格不动。
    #
    # 2026-12-02（D-34）补上它读的那份 json。原来只登记 py、不登记 json，
    # 于是「只改 json 不改 py」——恰恰是最常见的改法，改一个未闭环状态词——
    # 在四轴上完全不可见。这条不属于诊断轴也不属于规则轴：它决定
    # **去重 WHERE 与起跑复位挑哪些行**，直接改 verdict，所以归行为轴。
    "data/mapping/status_policy.json",
    "app/ds/status_policy.py",
    # 2026-11-30 修复②：判据口径从这条轴里**搬出去了**，见下面的 GRADER_FILES。
    # 原来 eval/run_eval.py 登记在这里，于是"只改判据"也会让 code_hash 变，
    # 整份报告被宣告不可横比——哪怕模型行为一个字没动。那一天就是这么来的：
    # 加一条反向断言，26 条判据逐字未变，报告却只能标"不可比"。
    # 判据和模型行为分开编批，才分得清"这次是能力变了还是尺子变了"。
)

# 判据口径：只改"通过的定义"，不改模型看到的东西。
#
# 与 BEHAVIOR_FILES 分开的理由（2026-11-30 实测）：
#   - 改 H2 的反向断言 → 模型行为不变，旧报告的通过率仍可与新报告同轴比；
#     但"某条算不算过"变了，所以不能声称"判据没变"。
#   - 一根轴做不到同时回答这两件事，于是拆成两根：code_hash 说"模型看到的变了没"，
#     grader_hash 说"尺子变了没"。
#
# 粗粒度的已知代价：`eval/run_eval.py` 同时装了判据（judge）和跑法（并发、落盘、
# 汇总）。改跑法也会动这根轴——宁可误报"尺子变了"，也不要漏报。等 judge 拆成
# 独立模块再收窄。
GRADER_FILES = (
    "eval/run_eval.py",
    "eval/conclusion_rules.py",
    "eval/trajectories.py",
    # 聚合层（2026-12-01 补登记）。它不判单条过不过，但它决定 N 轮怎么合成一个数：
    # 三档口径、缺轮记 None、Wilson 区间、以及 12-01 新加的"分母是不是全集"。
    # 改 `aggregate` 之后，历史 `trials_*.json` 里的 pass^k 与新的不是同一把尺子
    # 量出来的，但四轴上原本毫无痕迹——和"数据接入层不在任何轴里"是同一类空洞。
    "eval/trials.py",
    # 覆盖分档（2026-12-12 补登记）。它也不判单条过不过，但它决定
    # "工具轴/维度轴/关键词轴判了几条"怎么数：`None` 落"未判"还是"满分"、
    # 0 与 None 合不合并、满分率的分母是总数还是判过的数。
    # 与 trials.py 同一个理由：改它之后，两份报告的"覆盖率 1.0"含义不同，
    # 而 code_hash 与旧 grader_hash 都不会变——那就等于口径变了却没有轴记录。
    "eval/coverage3.py",
    # 两条轴（2026-12-12 补登记）。它决定"一条红算不算过"的**语义**：
    # 哪些 code 进回归轴（破一条即不绿）、哪些进能力轴（按项给部分分）、
    # 哪些只记不判。改这张表 = 同一份轨迹算出两个不同的过/不过，
    # 而 code_hash 不会变——不登记就是尺子换了却没痕迹。
    "eval/graders.py",
    # 证据种类（2026-12-12 补登记）。它决定"哪类证据算拿到了"：返回体哪些键算
    # 证据、否定回答（查无此设备）算不算拿到、调了报错算不算没拿到、加了第二个
    # 生产者算不算同一类。改它 = 同一条轨迹算出不同的 tool_grasp 与 tool_missing，
    # 而 code_hash 不变——同上面几条理由，不登记就是尺子换了却没痕迹。
    "eval/evidence.py",
    # 未溯源口径的唯一实现（2026-12-12 补登记，D-90）。它决定"结论里有几个数没出处"
    # 怎么折算成过/不过：比例量纲、按条数取整、`bare_conclusion` 判红。
    # `run_eval.judge` 里 `unsourced_number` 直接调它 → 改它，同一份轨迹算出的
    # verdict 会变，而 code_hash 一个字不动。按本元组开头那句分界线（参与 judge()
    # 的决策吗）归尺子。同一个文件也被 `app/autodiag/runner` 用来判巡检，
    # 那一侧不进 code_hash：巡检读的是已有 trace，不改模型看到的东西。
    # 失效条件：若将来把"绝对条数上限"另立字段并挪进判据层，这行不变；
    # 若把这段算式拆回 run_eval，必须同步从这删并补登记新的落点。
    "app/graph/cite_rule.py",
    # 出口判定（2026-12-14 补登记）。`eval/run_eval.judge` 现在把 state 交给
    # `app.autodiag.judge.to_outcome` 算出口状态，用例可用 `expect_status` 判红。
    # 按本节分界线（参与 judge() 的决策吗），这两份都参与：
    #   - `judge.py`  决定五态与 kind_source，改它同一份轨迹可能从 insufficient 变 ok；
    #   - `contract.py` 定义 DiagStatus 这套状态集合本身（还决定 usable/severity）。
    # 代价：这两个文件也被 autodiag 巡检链使用，那一侧的改动会一并动 grader_hash——
    # 宁可误报「尺子变了」，也不要漏报。失效条件：若出口状态轴不再参与任何 verdict，
    # 从这删两行，并把 eval 里那处 to_outcome 接线一起摘掉。
    "app/autodiag/judge.py",
    "app/autodiag/contract.py",
)

# 夹具（判据的"考卷"）：2026-12-01 从 GRADER_FILES 里搬出来，单独一根诊断轴。
#
# 为什么要拆：这两份 json 一个字节都不参与 judge() 的决策，只被 check_verdict /
# check_criteria 拿去重判"这句话该过还是该死"。可它们原来登记在尺子轴上，于是
# 想补一条反例——**这是判据唯一能证明自己"不会把对的判死"的动作**——就会改掉
# grader_hash，把基线 2230 判成"尺子不同轴"。
#
# 后果是闭环的：补反例 → 基线作废 → 于是没人补（17 条夹具里只有 2 条来自真实
# 输出，误杀率至今不可估，H2 那种误杀只能等一次 k=3 撞出来）。
#
# 拆开之后各归各的：
#   grader_hash  —— 判法。改它，历史 verdict 可能变，必须重跑全量。
#   fixture_hash —— 考卷。改它，只改"判据被验证到什么程度"，一条 verdict 都不动。
# 分界线只有一句：**这个文件参与 judge() 的决策吗**。参与 → 尺子；不参与 → 考卷。
#
# 它不是可比性轴，所以**不进 REQUIRED_AXES、不进 trials.AXES**：一份报告缺
# fixture_hash 仍可与旧报告横比（判法没变），只是看不出"当时补到第几条反例"。
# 这一点有反证守着（test_guardrails：把它塞进 REQUIRED_AXES 即红）——否则又会
# 退化成"加一条夹具，所有历史报告不可比"，只是把洞挪了个位置。
FIXTURE_FILES = (
    "eval/fixtures/criteria_cases.json",
    "eval/fixtures/verdict_cases.json",
    # 判据字面量的来源登记册（2026-12-02 从 `eval/trajectories.py` 搬出，D-27）。
    # 它一次都不参与 judge()，只被两个对账脚本用来证明"判据里的硬性词有来源"。
    # 住在 GRADER_FILES 的文件里时，改一个时点就会动 grader_hash——判法没变，
    # 基线却被判"尺子不同轴"。按上面那句分界线，它属于考卷。
    "eval/criterion_literals.py",
)

# 提示词（2026-12-04，D-75）：只含 prompts.py 一份，用来回答"这次变的是不是 prompt"。
#
# 为什么需要这根诊断轴：code_hash 把 nodes / policy / io / compose / build / state /
# llm / schemas / tools / ds 全压成一个值，改一句 prompt 和改一个 state 字段在 meta
# 上长得一模一样。有了 prompt_hash，报告能说"行为变了，且变在 prompt 层"。
#
# 它是**定位**，不是**豁免**：prompt_hash 变时 code_hash 一定也变，基线照样作废。
# 刻意不进 REQUIRED_AXES、不进 trials.AXES——缺它不影响两份报告横比，只少一条线索。
# 与 fixture_hash / rules_hash 同一档：诊断轴。
PROMPT_FILES = (
    "app/graph/prompts.py",
)

# preflight 规则（2026-12-02，D-34）：`app/ds/checks.py` 与 `app/ds/field_checks.py`
# 读的这两份 json 决定「这份数据健不健康、能不能开跑」。
#
# 为什么不进行为轴：它们不改任何一条 verdict，只改「开跑前的体检口径」。
# 放行为轴会让「调一句体检阈值」把整份报告判成不可比——刚修完 D-27 的同一个病。
# 为什么单独一根而不是塞进考卷轴：考卷轴回答「判据被验证到什么程度」，
# 这两份回答「这轮数据体检用哪套尺子」，两件事混在一根轴上，日后想读出一件事
# 就读不出。
#
# 它是**诊断**轴：不进 REQUIRED_AXES、不进 trials.AXES。缺它不影响横比，
# 只是看不出「这次体检口径和上次一样吗」。
PREFLIGHT_RULE_FILES = (
    "data/mapping/check_rules.json",
    "data/mapping/field_rules.json",
    # 2026-12-02 补登（D-34 残余收口）：这三份同样只决定“体检怎么判”，
    # 不决定任何 verdict，所以跟上面两份同一根轴。
    #
    # - `data_contract.json`：工位契约（`app/ds/station_contract.py` 读），
    #   决定“工单/缺陷能不能唯一归属工位”这条体检项的判定标准；
    # - `freshness_map.json`：各表新鲜度阈值（`scripts/check_freshness.py` 读），
    #   改一个天数，体检结论就从 ok 变 not ok；
    # - `source_schema`：**目录**，每份文件登记“某客户某表上次看到的列”。
    #   目录按文件名排序展开（见 `_expand`），新增/删除客户登记文件同样改指纹——
    #   只登记具体文件名的话，新加一个客户就是在轴外发生的改动，正是本条要堵的洞。
    #
    # 判定边界：grep 过 `app/graph/` 与判据路径，这三份都不会在跑 trace 时被读，
    # 所以它们不该进行为轴（进行为轴会让“调一个新鲜度天数”把 verdict 判成不可比）。
    "data/mapping/data_contract.json",
    "data/mapping/freshness_map.json",
    "data/mapping/source_schema",
)

# 数据库初态指纹的输入。刻意与 BEHAVIOR_FILES 分开，不并进 code_hash：
# 前者是"代码怎么想"，后者是"库里有什么"，混成一条轴就分不清某次回归是改代码
# 还是改数据造成的。2026-11-20 补 work_orders 种子时暴露了这个缺口——
# 改动落在 data/ 下，code_hash 纹丝不动，于是 0013 和 2359 的 meta 除时间外
# 几乎一样，而数据库初态已经不同。判"两份报告能不能比"因此从三根轴变成四根。
#
# 只算**主文件**，不含 .bak_* 备份：备份随每次改种子新增一个，
# 算进去会让 hash 因为"多留了一份副本"而变化，与数据内容无关。
SEED_FILES = ("data/seed/002_data.sql",)


# 指纹方案版本（2026-12-01 起）。
#
# 旧方案直接对工作区字节取 hash，于是同一份代码在 `core.autocrlf=true` 的机器上
# 会被 checkout 成 CRLF，指纹随之变成另一串——**尺子自己会漂，而漂了没人知道**：
# 报告照出、四轴照记，两份"同一份代码"的报告只是恰好对不上，没有任何告警。
#
# v1 在取字节前把 CRLF 归一成 LF。代价是**一次性换值**：v1 之前记录的
# code_hash / seed_hash / grader_hash 属于 bytes-v0 方案，与 v1 的数不可横比。
# 报告 meta 里带 hash_scheme 就是为了让这件事可判，而不是靠人记着"那天换过"。
#
# 失效条件：归一化只处理 CRLF。若将来有人把源文件存成 CR 单行或混入 BOM，
# 这套归一一概不管，仍会给出"同内容不同 hash"。届时要换成按文本解码再编码。
#
# v2（2026-12-01）：夹具从判据轴搬到 FIXTURE_FILES。这会让 grader_hash 的**值**
# 换一次，但它换的原因不是"尺子变了"，是"尺子的定义里不再含考卷"——两种原因
# 在四轴上长得一模一样，所以必须升方案号，让 2230 与之后的报告可判，
# 而不是靠人记着"那天拆过轴"。
HASH_SCHEME = "lf-v2"


def _bytes_of(rel: str) -> bytes:
    """指纹输入的字节：换行归一成 LF；读不到时退化成文件名本身。

    退化成文件名这条沿用旧约定：宁可给出一个"肯定不等于别人"的值，
    也不要让两个不同内容撞成同一个指纹。
    """
    try:
        return (ROOT / rel).read_bytes().replace(b"\r\n", b"\n")
    except Exception:
        return rel.encode("utf-8")


@functools.lru_cache(maxsize=1)
def git_commit(short: int = 7) -> str:
    """取当前 commit 前短位。取不到返回空串。

    带缓存：一个进程生命周期内 commit 不会变。这也顺带给了它一个正确的语义——
    长驻的 Web 服务改了代码但不重启，轨迹里记的仍是旧 commit，因为跑的确是旧代码。
    """
    try:
        d = ROOT
        for _ in range(6):
            g = d / ".git"
            if g.is_dir():
                head = (g / "HEAD").read_text(encoding="utf-8").strip()
                if not head.startswith("ref:"):
                    return head[:short]
                ref = head.split(":", 1)[1].strip()
                f = g / ref
                if f.is_file():
                    return f.read_text(encoding="utf-8").strip()[:short]
                # 打包过的引用（git gc 之后分支信息会进 packed-refs）
                packed = g / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8").splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            return parts[0][:short]
                return ""
            d = d.parent
    except Exception:
        return ""
    return ""


def _expand(rel: str) -> list:
    """把登记项展开成待读的文件列表：文件原样返回，目录按相对路径字典序展开。

    为什么要支持目录：`data/mapping/source_schema/` 是按客户分文件的登记目录。
    若只登记里面当前那几个文件名，**新加一个客户就是在轴外发生的改动**——
    体检判据变了，四轴上什么都看不见。目录展开让“多一份/少一份”也算改动。

    排序用 relative POSIX 字符串而不是 Path 对象：Path 排序在换了平台
    （Windows 的 `\\` 与 POSIX 的 `/`）时次序可能不同，那会让同一棵树
    在两种机器上算出两个指纹——尺子自己漂，比没有尺子更糟。

    失效条件：空目录展开成空列表，等价于“这一项没登记”，指纹不再随它变。
    所以 `test_every_registered_rule_file_exists` 同时断言目录里至少一个文件。
    """
    p = ROOT / rel
    if p.is_dir():
        return [x.relative_to(ROOT).as_posix()
                for x in sorted((f for f in p.rglob("*") if f.is_file()),
                                key=lambda f: f.relative_to(ROOT).as_posix())]
    return [rel]


def _hash_files(files, reader=None) -> str:
    """按登记顺序把一批文件的归一化字节串成一个 12 位指纹。

    登记项可以是文件也可以是目录（见 `_expand`）。

    `reader` 只为测试而开：默认走 `_bytes_of`（相对仓库根读文件），
    注入一个读临时目录的 reader 就能证明"内容一变指纹就变"，
    而不必去改仓库里的真实文件。
    """
    read = reader or _bytes_of
    h = hashlib.sha256()
    for rel in files:
        for one in _expand(rel):
            h.update(read(one))
    return h.hexdigest()[:12]


@functools.lru_cache(maxsize=1)
def code_hash() -> str:
    """决定模型行为的文件指纹（12 位）。

    整文件 hash，不按常量或正则抽子集：正则会因为改个变量名就失效，而漏掉的
    部分（schemas 的 enum、workorder 的枚举白名单）本来也是模型可见行为——
    枚举写错会改幂等键，同一张单会被建两次。代价是改注释也会变：
    宁可误报"代码变了"，也不要漏报"prompt 被改过"。

    2026-12-04（D-75）起 prompt 单独成文件 `prompts.py`，但它**仍在本轴内**，
    只是另配一根诊断轴 prompt_hash 用来定位"变的是不是 prompt"。把 prompt
    移出本轴会制造"改了 prompt 而 code_hash 不动"的静默——不做。
    """
    return _hash_files(BEHAVIOR_FILES)


@functools.lru_cache(maxsize=1)
def seed_hash() -> str:
    """数据库初态指纹（12 位）。

    它回答一个 code_hash 答不了的问题：**这两份报告跑的是同一个库吗**。

    code_hash 只覆盖代码。种子里加一条工单、改一个误判概率，模型的行为和
    "通过"的定义都没变，但每条用例拿到的数据变了。以前这种改动在 meta 里
    完全不可见——报告看着"同一版本"，数字却已经不可横比。

    取不到文件时退化成文件名本身的 hash，与 code_hash 的处理一致：
    宁可给出一个"肯定不等于别人"的值，也不要让两个不同初态撞成同一个指纹。
    """
    return _hash_files(SEED_FILES)


@functools.lru_cache(maxsize=1)
def grader_hash() -> str:
    """判据口径指纹（12 位）：这把尺子变没变。

    回答 code_hash 答不了的那个问题：**两份报告的"通过"是同一种通过吗**。
    典型场景是 2026-11-30：给 H2 加反向断言，模型的输出可以完全一样，
    但"答反了"从判过变成判死。这种改动以前会同时改 code_hash 和 cases_hash，
    于是报告只能说"全都不可比"，说不了"行为同轴、尺子不同轴"。

    取不到文件时退化成文件名 hash，与 code_hash 一致：宁可给出一个肯定不等于
    别人的值，也不要让两种口径撞成同一个指纹。
    """
    return _hash_files(GRADER_FILES)


@functools.lru_cache(maxsize=1)
def fixture_hash() -> str:
    """判据考卷指纹（12 位）：判据被验证到什么程度，不是判据本身变了没。

    它回答的问题：**这次判红之前，有没有人拿真实输出试过它**。
    2026-12-01 之前这件事只能靠人翻 `eval/fixtures/verdict_cases.json` 数
    `source: real` 有几条；现在报告 meta 上有一个数，补反例的动作可追溯。

    刻意与 grader_hash 分开的理由见 FIXTURE_FILES 上方那段：两者混在一根轴上，
    "补一条反例"会伪装成"尺子变了"，于是最该做的动作变成最贵的动作。

    取不到文件时退化成文件名 hash，与 code_hash 一致。
    """
    return _hash_files(FIXTURE_FILES)


@functools.lru_cache(maxsize=1)
def prompt_hash() -> str:
    """模型提示词指纹（12 位，诊断轴）：这一轮模型看到的字是哪一版。

    它回答 code_hash 答不了的问题：**这次行为变化，源头在 prompt 还是在别处**。
    code_hash 覆盖十几份文件，改一句措辞和改一个 state 字段在它眼里没有区别；
    D-66 那次 156 行 prompt 重构，事后只能靠翻 commit 才知道动的是提示词。

    反向约束写在前面：**prompt_hash 变 ⇒ code_hash 必变**。它不是豁免通道，
    只是把"变在哪一层"从 commit 日志搬进报告 meta。若哪天有人让 prompt 改动
    只动 prompt_hash、不动 code_hash，那就是把这套体系最怕的静默又请回来了。

    取不到文件时退化成文件名 hash，与其余各轴一致。
    """
    return _hash_files(PROMPT_FILES)


@functools.lru_cache(maxsize=1)
def rules_hash() -> str:
    """preflight 体检口径指纹（12 位，诊断轴）：这轮数据体检用哪套尺子。

    它回答的问题：**两份报告里"数据健康 ok"是不是同一个 ok**。
    `check_rules.json` 里是字段级阈值（越界、未来时间、空批次之类），
    `field_rules.json` 里是同一批规则的 id 与实现号；改阈值不改代码，
    一份此前 ok 的数据会变成 not ok，而四根可比性轴一格不动。

    刻意不进行为轴：它不改任何一条 verdict（正因如此它原来登记在
    `check_axis_completeness.py` 的 OFF_AXIS 里）。也刻意不进 REQUIRED_AXES：
    它不是"两份报告能不能比"的判据，是"这次体检跟上次是不是同一套"的判据。
    """
    return _hash_files(PREFLIGHT_RULE_FILES)


def stamp() -> dict:
    """一次 run 要记的版本标识。

    四根**可比性**轴：代码（commit + code_hash）、数据（seed_hash）、
    判据（grader_hash）、用例（cases_hash 在 run_eval 里单独算，因为用例在
    eval/ 下、不随代码走）。
    另加一根**诊断**轴 fixture_hash：判据的考卷补到第几条反例。它不进
    REQUIRED_AXES——缺它不影响横比，只是看不出"当时验证到哪一步"。
    再一根**诊断**轴 rules_hash：preflight 体检用的是哪套规则 JSON。同理不进
    REQUIRED_AXES——它不改 verdict，只改"读到的数据健不健康"。

    `hash_scheme` 不是轴，是"这些数按哪套算法算的"——换方案会一次性
    改掉所有指纹值，没有这个字段就无法区分"代码真变了"和"算法换了"。
    """
    commit = git_commit()
    return {"commit": commit, "code_hash": code_hash(), "seed_hash": seed_hash(),
            "grader_hash": grader_hash(), "fixture_hash": fixture_hash(),
            "rules_hash": rules_hash(), "prompt_hash": prompt_hash(),
            "hash_scheme": HASH_SCHEME}
