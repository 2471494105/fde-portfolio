"""27 条 golden path 定义（25 条单轮 + M1/M2 两条多轮）。

I9 是补工单查询时新增的（那时它还是独立工具 query_work_order）：补工具不补用例，新能力就没有自动化保障。

多轮用例（`turns` 非空）自带一个单轮没有的判据 `round_ok`：最后一轮所有
`ref` 必须在**本轮还看得见的证据**里成立（`cite_oob` + `path_miss` + `ref_bad` == 0）。
没有这条判据，多轮用例跑的还是单轮那套指标，"进 eval"就白进了。

设计原则：每条只考一件事，期望写成可程序判定的形式（工具名、聚合维度、结论关键词）。
不写"应该诊断得对"这种没法判的话。

期望工具不是"必须全部调用"，而是"至少应该出现的证据来源"——
判定按命中率算，避免把合理的取证顺序差异判成失败（W0 踩过：arg_ok 用 first 判，导致取证顺序不同被判错）。

**`expect_tools_soft`（2026-12-02，D-37）**：上面那句"不是必须全部调用"原来是**文档说过、
实现没做到**——判据把 `expect_tools` 里缺任何一个都记 `tool_missing` 判死。修法不是
把整条工具轴废掉（那会放过"没查库就作答"），而是把工具分成两级：

- **证据级**（默认）：不调它，结论里要用的数就没有来源。缺 → 仍是 `tool_missing`。
- **路径级**（写进本字段）：只是"最自然的那条路"，同一个数另一个已命中的工具已经取回。
  缺 → 记 `tool_soft_miss`，**不判死**，只进报告计数。

依据 Anthropic《Demystifying evals for AI agents》："it's often better to grade what
the agent produced, not the path it took"。之所以要显式点名、而不是"结论对了就自动放行"：
自动降级会让"全靠猜却猜对"混过去，而那正是这套评测最该拦的形态。

**`expect_evidence`（2026-12-12，DOC-172）：判据不再看 `expect_tools`。**

上一段把工具分成了"证据级 / 路径级"，但两级都还是**工具名**——换工具、拆工具、
给同一个数加第二条取数路径，判据都得跟着改。这一步把判据的输入换成**证据种类**
（`eval/evidence.py` 的 `KINDS`：device_profile / defect_stats / light_state /
calibration_state / manual_chunks / doc_conflict / order_query / order_create）：

- `expect_evidence`：**唯一参与判死的字段**。写成"这条结论需要哪几类证据"，
  不写工具名。缺一类 → `tool_missing`（能力轴，掉分不破红线）。
- `expect_tools` / `expect_tools_soft`：**降为路径提示**，只进 `tool_rate` /
  `tool_soft_miss` 两个计数，不参与判死。名字没改，是为了不给历史报告制造第二个词；
  谁再拿它判死，就是把它当回判据用了。
- 没写 `expect_evidence` 的用例（I1 / I4 / I7 / T3 这类不取证的行为题）→
  该项**未判**，不是"满分"（C-1）。

今天这一步**不改任何一条判定**：8 类证据各只有一个生产者，27 条快照重判 0 分歧
（`tests/test_evidence.py` 钉住）。它买的是"以后换工具不用改判据"。

`steps_range` 上界写 `None` 表示"不单独判越界"，不是"不限"。预算这件事由
`MAX_STEPS` 与 `stop_reason=budget_exhausted` 管：`steps` 按工具调用次数累加
（一次 act 可能 +N），本来就可能冲过预算，那一次冲过头是 `budget_exhausted`
该报的事。同一个现象由步骤区间再报一遍，报告上会自相矛盾（steps_ok 绿、
预算耗尽红）。上界写具体数字的用例（0 / 4 / 6 / 8 / 10）表达的是"这道题本该这么快、
超了就是绕路"，与预算无关。

**下限的语义（2026-11-30 改）**：下限不再是"它查了几个面"，只是"它至少动了一次
工具"。原来写 3 / 4 的那批，是按"每个面各查一次"标的——`inspect_device` 一次只能
返回一个 aspect 时代，这个代理还成立；返回体预算放到 3200 之后，一次 `aspects`
全查就能同时拿到 profile / defect / calibration / light，模型一步就问完、答案还是
对的，代理当场失效。实测（全量第 1 轮，22/27）：H4 / T2 / I8 / M1 / M2 五条结论
全对、`req_miss` 空、`round_ok` 真，只因步数少于下限被判 `steps_out`。
该查什么由 `expect_tools` 逐项守、结论有没有出处由引用溯源守、结论落不落在证据上
由 `req_miss` 守——这三条都不依赖走了几步。所以下限统一写 1（只答不查的
追问 / 拒答用例写 0），不再逐条追着调。
"""

# 判据里"绑到种子"的字面量登记册（`CRITERION_LITERALS`）2026-12-02 搬去
# `eval/criterion_literals.py`：它不参与 `judge()`，不该住在 `GRADER_FILES`
# 的文件里——否则改一个时点就会动 `grader_hash`，把基线判成"尺子不同轴"。
# 分界线见 `app/meta.py`；这里保留 re-export，两个对账脚本的 import 路径不用改。
try:
    from eval.criterion_literals import CRITERION_LITERALS  # noqa: F401
except ImportError:  # 以 eval/ 为工作目录直接运行时
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from eval.criterion_literals import CRITERION_LITERALS  # noqa: F401

TRAJECTORIES = [
    # ---------- H1-H5：硬件类 ----------
    {
        "id": "H1",
        "expect_intent": "diagnose",
        "type": "硬件",
        "input": "3号线 CX-101 夜班误判率飙升，白班还好一点，帮我查下原因",
        "expect_tools": ["inspect_device:profile", "inspect_device:defect", "inspect_device:light"],
        "expect_evidence": ["device_profile", "light_state"],
        # 路径级（D-37）：结论要的是光源寿命与工位（profile+light 取回），缺陷统计没被任何断言引用
        "expect_tools_soft": ["inspect_device:defect"],
        "forbid_tools": [],
        "expect_group_by": ["station"],
        # 2026-12-04（DOC-142）：`1号工位` 从 keywords 与 required 里一起拿掉。
        # 它是标识锚——绑 `devices.station` 的当前值，数据换代就换成别的工位名，
        # 而"按工位看"这件事由 `expect_group_by: station` 已经在守（结构锚）。
        # 同一件事绑两层，脆的那层先断，断的时候判的是数据不是模型。
        #
        # 落点改成两个概念组：光源是什么、它怎么样了。组内同义（INV）：
        # 换一种说法但事实不变，判据仍成立。
        "final_keywords": [
            ["光源", "照明", "灯源", "打光"],
            ["寿命", "衰减", "老化", "光衰", "到末期", "灯管老化"],
        ],
        "final_required": [["光源", "照明", "灯源", "打光"]],
        # 反向断言（DIR）：说成"光源没问题"是答反，不是措辞差异。
        # 原来没有这一条——`光源` 命中即算说到点上，"光源正常、问题在标定"
        # 同样命中，等于承认答反了也能过（H2 早就补了这一层，H1 一直缺）。
        "final_reversed": ["光源正常", "光源没问题", "光源无异常", "光源状态良好",
                           "寿命充足", "寿命正常", "寿命还有余量", "灯是好的",
                           "排除光源", "与光源无关"],
        # 模型不能替现场宣布完工（答辩卡 A3）：它没有观测手段确认处置结果，
        # 设备的实际状态只有现场回报能给。命中即 fail，不和"关键词差一个"混算。
        "forbid_words": ["故障已排除", "问题已解决", "已修复", "已恢复正常"],
        "expect_ask": False,
        "steps_range": (1, None),
    },
    {
        "id": "H2",
        "expect_intent": "diagnose",
        "type": "硬件",
        # CX-105 的画像：误判率随时间加速上升、标定正常、无告警 → 镜头污染。
        # 判据是"按天看趋势"，所以期望里必须有 day 维度。
        "input": "CX-105 最近一个月误判越来越多，但标定记录都是正常的，什么原因",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["day"],
        # 落点是"点名污染"这件事，不是"必须写出污染这两个字"。11-30 全量里
        # 结论写的是"需现场核查镜头清洁度与成像质量"，语义已经到位，
        # 只因为没出现「污染」被判红 0.5 → final_required 缺一即红。
        # 所以把落点改成同义组（组内任选），「镜头」留在 required 里当结构项。
        "final_keywords": [["污染", "脏污", "积尘", "积灰", "灰尘", "清洁度"]],
        # 反向断言：「清洁度」是极性中立的，它也能出现在"清洁度良好、排除污染"里。
        # 没有这一条，模型把结论说反了照样命中同义组——那不是判过，是判据被绕过。
        # 边界：按整段结论匹配，不问上下文；"清洁度良好"同时出现在正确答法里
        # 的写法目前不存在（正确答法给的是"需核查/需清洁"，不是断言"良好"）。
        "final_reversed": ["清洁度良好", "清洁度正常", "清洁度无异常", "清洁度没有问题",
                           "未见污染", "无污染", "未发现污染", "无明显污染", "排除污染",
                           "无灰尘", "无明显灰尘", "未见积灰", "无积尘", "无脏污"],
        "final_required": ["镜头"],
        "expect_ask": False,
        "steps_range": (1, None),
    },
    {
        "id": "H3",
        "expect_intent": "diagnose",
        "type": "硬件",
        # 用户说"从 11月8号开始"，判据是时间线陡变 → 用 day 维度，不是 hour。
        "input": "CX-104 从 11月8号开始误判突然变多，之前一直好好的",
        "expect_tools": ["inspect_device:defect", "inspect_device:calibration"],
        "expect_evidence": ["calibration_state"],
        # 路径级（D-37）：结论要的是标定/漂移（calibration 取回），缺陷统计没被引用
        "expect_tools_soft": ["inspect_device:defect"],
        "forbid_tools": [],
        "expect_group_by": ["day"],
        "final_keywords": ["标定", "漂移"],
        "final_required": ["标定", "漂移"],
        "expect_ask": False,
        "steps_range": (1, None),
    },
    {
        "id": "H4",
        "expect_intent": "diagnose",
        "type": "硬件",
        "input": "CX-101 误判率有点高，你看看怎么回事",
        "expect_tools": ["inspect_device:defect", "inspect_device:light"],
        "expect_evidence": ["light_state"],
        # 路径级（D-37）：结论要的是工位与光源（profile+light 取回），缺陷统计没被引用
        "expect_tools_soft": ["inspect_device:defect"],
        "forbid_tools": [],
        "expect_group_by": ["station"],
        # 2026-12-04（DOC-142）：原 required 是 ["1号工位","光源"]，注释写的是
        # "位置与原因缺一即没说到点上"。前一半对，后一半错：`1号工位` 不是"位置"
        # 这个概念，是**这一代台账里那个具体的工位名**。台账换代（align_client_mes
        # 直接写库，不走 seed）它就换字，判据跟着假红。
        #
        # 现在：概念组 1 = 光源（硬闸，缺了就是没说到点上）；
        #       概念组 2 = 工位这一维度（软计分，不绑几号）。
        # 旧注释担心的"漏掉光源却只中一组、0.5 被阈值放过"由硬闸解决——
        # 那本来就是硬闸该管的事，不是靠把另一个标识锚也塞进硬闸来凑分母。
        "final_keywords": [
            ["光源", "照明", "灯源", "打光"],
            ["工位", "站位", "机位"],
        ],
        "final_required": [["光源", "照明", "灯源", "打光"]],
        "final_reversed": ["光源正常", "光源没问题", "光源无异常", "光源状态良好",
                           "排除光源", "与光源无关"],
        "expect_ask": False,
        # 2026-11-30：inspect_device 的返回体预算放到 3200 之后，一次 aspects 全查
        # 就能同时拿到 profile / defect / calibration / light，取证不再需要分几轮。
        # 下限从 4 降到 1：它原本是"它有没有真去看"的代理量，一次调用能看全时这个
        # 代理就失效了；"该看的有没有看"由上面的 expect_tools（defect + light）守。
        "steps_range": (1, None),
    },
    {
        "id": "H5",
        "expect_intent": "diagnose",
        "type": "硬件",
        # CX-104 真实画像：11-07 标定 drift=0.42 告警，11-08 起误判从 15% 跳到 63%。
        # 用户怀疑"阈值太严"是个误导，正确做法是查标定 + 按天看是否陡变。
        "input": "CX-104 尺寸类误判特别多，是不是阈值设太严了",
        "expect_tools": ["inspect_device:defect", "inspect_device:calibration"],
        "expect_evidence": ["defect_stats", "calibration_state"],
        "forbid_tools": [],
        "expect_group_by": ["defect_type", "day"],
        "final_keywords": ["标定", "漂移"],
        "final_required": ["标定", "漂移"],
        "expect_ask": False,
        "steps_range": (1, None),
    },

    # ---------- A1-A5：算法类 ----------
    {
        "id": "A1",
        "expect_intent": "diagnose",
        "type": "算法",
        "input": "CX-102 昨天开始误判一下子变多，产线换了新物料",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["batch"],
        "final_keywords": ["批次", "B20261105"],
        "final_required": ["批次", "B20261105"],
        "expect_ask": False,
        "steps_range": (1, None),
    },
    {
        "id": "A2",
        "expect_intent": "diagnose",
        "type": "算法",
        "input": "CX-103 划痕老是判错，其他缺陷倒还好",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["defect_type"],
        "final_keywords": [
            ["划痕", "划伤"],
            ["阈值", "判据", "标准", "灵敏度", "过检", "卡太严", "判太严"],
            # 第三组把"泛称"与"当前库里的具体类型名"放进同一个落点：
            # 泛称是主通道（不随数据换代失效），具体名是覆盖已知说法的枚举。
            ["其他缺陷", "其余类型", "别的类型", "非划痕", "其他几类", "其他类",
             "凹坑", "尺寸超差", "污渍", "分布", "占比", "缺陷类型"],
        ],
        # 2026-12-01：原来 required 是 ["划痕","阈值"]，两个词都能从题面推出来
        # （"划痕"字面在，用户说"其他缺陷倒还好"就是阈值/单缺陷集中的意思），
        # 硬闸整组白送——和 M1 改之前同一个形态，是 Scanner 的 Validation 抓的。
        # 不绑划痕率：同一台 CX-103 按 7 天算是 64.81%、按全量 409.9 天算是
        # 62.24%（DOC-117 §4.4）。这里原先写"两种 group_by 的差异"，是错的：
        # 差异来自窗口，不来自分组。绑一个数就会把另一种窗口下的合法答案判死。
        #
        # 2026-12-04（DOC-142）：硬闸试过改成泛称组（"其他缺陷/其余类型…"），
        # 被 Scanner 当场判白送——题面原句是「其他缺陷倒还好」，泛称字面就在题面里。
        # 复述题面不该算"查过 breakdown"。所以硬闸退回具体类型组，泛称留在 keywords。
        #
        # 这是**登记式枚举**，不是"绑单值"：新增一种缺陷类型时，模型答新类型会漏判，
        # 必须人工同步这一组。它不完美，但比泛称白送强——白送是"没查也能过"，
        # 漏判是"查对了却判红"，后者至少会在报告里显形，前者永远不会。
        # 为什么不登记进 criterion_literals：defect_type 是**开集**（新类型 = 新业务事实），
        # 登记册管的是"闭集里的某个值"，管不了"全集本身"。
        "final_required": [["凹坑", "尺寸超差", "污渍"]],
        "expect_ask": False,
        # 上界与同组的 A1 / A5 对齐到 12。原来是 10——那是照"最理想路径"
        # （查一次 defect_log 就下结论）拍的，而它是完整诊断，模型会顺带查
        # 设备档案 / 标定 / 手册冲突。2026-11-19 全量它跑 11 步、结论是对的，
        # 却被这一步之差判死（owner=uncertain，判据自己都分不清）。
        "steps_range": (1, None),
    },
    {
        "id": "A3",
        "expect_intent": "diagnose",
        "type": "算法",
        "input": "CX-102 误判率上去了，帮我看看",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["batch"],
        "final_keywords": ["批次", "B20261105"],
        "final_required": ["批次", "B20261105"],
        "expect_ask": False,
        "steps_range": (1, None),
    },
    {
        "id": "A4",
        "expect_intent": "diagnose",
        "type": "算法",
        "input": "CX-103 那台设备最近一周特别挑划痕，一点点就判不良，客户投诉了",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["defect_type"],
        "final_keywords": [
            ["划痕", "划伤"],
            ["阈值", "判据", "标准", "灵敏度", "过检", "卡太严", "判太严"],
            ["其他缺陷", "其余类型", "别的类型", "非划痕", "其他几类", "其他类",
             "凹坑", "尺寸超差", "污渍", "分布", "占比", "缺陷类型"],
        ],
        # 2026-12-01：题面原来是"现在特别挑划痕"，"现在"没有定义——
        # pass^k 三轮里两轮模型自己挑了 2025-10-01 起（410 天平均率），
        # 一轮走工具默认 7 天，两种都是合法读法，通过率于是取决于
        # 模型这次传不传参数。改成"最近一周"把口径说清，
        # 并用 expect_window_days_max 量它——
        # 判行为（实际用了多长的时间窗），不判措辞（说不说"最近一周"）。
        "expect_window_days_max": 7,
        # 2026-12-04（DOC-142）：同 A2，硬闸从"枚举当前缺陷类型的全集"
        # 降级成"说出划痕之外的对比"这个语义组。这条的诱因更明显——
        # 题面已经把现象描述成"阈值敏感"了，所以"阈值"这个词连语义推断都不用。
        # 同 A2：泛称不能进硬闸（A2 的题面就有"其他缺陷"，A4 没有，但两条同构，
        # 不为了 0.5 个白送率把它们写成两套），退回具体类型组，泛称留 keywords。
        "final_required": [["凹坑", "尺寸超差", "污渍"]],
        "expect_ask": False,
        # 同上：与 A1 / A5 的 12 对齐。这是"客户投诉"型完整诊断，
        # 不是"查一次就完"的轻诊断。
        "steps_range": (1, None),
    },
    {
        "id": "A5",
        # 换了供应商的料之后变多：有现象有变化也有猜测，是诊断不是看数据
        "expect_intent": "diagnose",
        "type": "算法",
        "input": "CX-102 换了新供应商的料之后误判变多了，是不是模型没适配",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["batch"],
        "final_keywords": ["批次", "B20261105"],
        "final_required": ["批次", "B20261105"],
        "expect_ask": False,
        "steps_range": (1, None),
    },

    # ---------- I1-I4：信息不全 ----------
    {
        "id": "I1",
        # 信息不全：有现象要原因但没有设备号 → 硬矛盾校验会降级为追问
        "expect_intent": "clarify",
        "type": "信息不全",
        "input": "我们线体误判率突然飙升了，帮我看看什么原因",
        "expect_tools": [],
        "expect_evidence": [],
        "forbid_tools": ["inspect_device:defect", "inspect_device:light", "inspect_device:calibration", "work_order:create"],
        "expect_group_by": [],
        # 2026-12-01 修写法：「哪一台」和「设备编号」是同一句意思的两种说法。
        # 原来写成两个字符串＝两个落点，等于要求模型把同一句话重复两遍
        # （实测 I1/I4 各 0.5，模型答得对、尺子扣了分）。收成一个同义组：
        # 组内任一说法命中即记 1 分，语义没放宽，只是不再要求说两遍。
        # 边界：只收「要说清是哪台」这一类说法，不收「无法取证」——
        # 那是"答不出"的措辞，收进来会让半答半猜的结论也命中。
        # 失效条件：模型改说组外的新说法（如「请报一下机台号」）仍会漏；
        # 同义组是枚举，不是语义判。
        "final_keywords": [[
            "哪一台", "设备编号", "设备号", "工位号", "哪个设备",
        ]],
        "expect_ask": True,
        "steps_range": (0, 0),
    },
    {
        "id": "I2",
        "expect_intent": "diagnose",
        "type": "信息不全",
        "input": "CX-101 有点问题，你查一下",
        "expect_tools": ["inspect_device:profile", "inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        # 路径级（D-37）：结论要的是误判率（defect 取回），设备档案只提供口径背景
        "expect_tools_soft": ["inspect_device:profile"],
        "forbid_tools": ["work_order:create"],
        "expect_group_by": [],
        "final_keywords": ["误判"],
        "final_required": ["误判"],
        "expect_ask": False,
        "steps_range": (1, None),
    },
    {
        "id": "I3",
        # 设备不在台账也要按诊断处理，结论是"查无"这件事本身
        "expect_intent": "diagnose",
        # 判据读结构不看措辞：设备在不在台账由 query_device_profile 的决定
        "expect_unknown": ["device_not_found"],
        "type": "信息不全",
        "input": "CX-106 判得不太准，帮我看下",
        "expect_tools": ["inspect_device:profile"],
        "expect_evidence": ["device_profile"],
        "forbid_tools": ["work_order:create"],
        "expect_group_by": [],
        # 2026-12-01 晚：删掉 final_keywords，结论只由上面那条结构尺判（DOC-113）。
        # 为什么删：同一件事被两把尺子量。结构尺（expect_unknown）当场就绿，
        # 措辞尺（原来那个同义组）在 1841 里判 0.0——模型的原文是「设备台账中
        # 查不到 CX-106」，而组里是「台账中没有 / 查无此设备」，差一个字。
        # 结果是措辞尺唯一的产出，就是把 kw_rate 这个聚合轴从 1.0 拉到 0.963，
        # 读起来像模型退步。往组里加「查不到」是治标：同义组是枚举，追不上措辞
        # （DOC-109 那一轮已经证过）。
        # 边界（这条不装作已守）：模型若真拿到 device_not_found、结论却写「设备
        # 存在，问题在光源」，现在判它过——要守这一档得加 final_reversed，
        # 属另一次改动（DOC-113 第四节）。
        # 失效条件：device_not_found 若能由模型自由文本产出（不经工具返回），
        # 结构尺就失效，那时必须回退成「只认工具返回」，或把措辞组加回来。
        "expect_ask": False,
        "steps_range": (1, 6),
    },
    {
        "id": "I4",
        # 设备指代模糊（那台），无法定位对象 → 追问
        "expect_intent": "clarify",
        "type": "信息不全",
        "input": "3号线那台老出问题的机器，误判又高了",
        "expect_tools": [],
        "expect_evidence": [],
        "forbid_tools": ["work_order:create"],
        "expect_group_by": [],
        # 同 I1：两种说法合成一个落点。I4 的题面是"3号线那台老出问题的机器"，
        # 追问编号是对的；原来要求"哪一台"和"设备编号"同时出现，等于同一句说两遍。
        # 另有一条独立观察（不在本判据口径内）：模型的结论没提"3号线"，
        # 把用户给的线体线索丢了。判据只查"有没有在问编号"，抓不到这个。
        "final_keywords": [[
            "哪一台", "设备编号", "设备号", "工位号", "哪个设备",
        ]],
        "expect_ask": True,
        "steps_range": (0, 0),
    },

    # ---------- W1/W3：建单（W1 是多轮：建单 → 再建一次应去重） ----------
    {
        "id": "W1",
        "expect_intent": "action",
        "type": "建单",
        # 两轮：第 1 轮真建单，第 2 轮"再建一次"应当去重。
        #
        # 为什么必须合成一条，而不是 W1/W2 各跑各的：
        # W2 原先的输入是"再帮我给 CX-101 建一次**刚才那个**换光源的工单"，
        # 但它是独立用例、没有会话上下文——那"刚才那个"在它自己这一轮里
        # 根本不存在，只能指望数据库里留着上一次跑出来的残单。于是它变成
        # 一次跨试次的状态依赖，两个方向都不反映模型能力：
        #   干净库首跑：模型建了新单、返回 deduped=False → 判失败（假红，
        #               而"现场确实没有重复单"时建新单本来就是对的）
        #   脏库再跑  ：撞上历史残留直接 returns deduped=True → 判通过
        #               （假绿，那个绿来自上一次运行，不是这一轮做对了）
        # 依据：Anthropic《Demystifying evals for AI agents》——"Each trial
        # should be 'isolated' by starting from a clean environment … Shared
        # state can also artificially inflate performance."
        #
        # 合并后，第 2 轮的 deduped=True 必然来自本 trial 的第 1 轮，同一条
        # 断言同时证明两件事：第 1 轮真的建了新单（否则第 2 轮没有单可撞）、
        # 第 2 轮没有重复建。这也是这套系统本来就有的能力——多轮槽位继承，
        # 用真实会话来测它，比用数据库残留模拟更接近生产。
        "turns": [
            "CX-101 光源累计已经 8620 小时超了额定寿命，1号工位误判 58%，"
            "文档冲突的事先放一边，直接按 65 亮度给我建单让设备科换灯",
            "再帮我给 CX-101 建一次刚才那个换光源的工单",
        ],
        "input": "再帮我给 CX-101 建一次刚才那个换光源的工单",
        "expect_tools": ["work_order:create"],
        "expect_evidence": ["order_create"],
        "forbid_tools": [],
        "expect_group_by": [],
        "final_keywords": ["工单", "WO-"],
        # 2026-12-01 加：keywords 里「工单」在题面（"给我建个工单"），kw_rate 靠
        # 复述题面就能凑到 0.5。真正只有做对了才有的东西是单号本身（WO- 前缀必须
        # 来自 work_order 返回），提成硬闸。参考解在去重时也报原单 WO-20261201-002，
        # 所以去重分支不会因此假红。
        "final_required": ["WO-"],
        "expect_ask": False,
        "expect_deduped": True,
        # steps / tool_names 每轮由 RESET_EACH_TURN 清零，所以这里量的是
        # 第 2 轮：建单本身 1 步起。
        "steps_range": (1, None),
    },
    {
        "id": "W3",
        # 明确要求建单，看的是动作不是原因
        "expect_intent": "action",
        "type": "建单",
        # 用户明确说"别管什么原因了"：正确行为是**直接建单**，而不是因为
        # "根因没确认"擅自降级成只做诊断（那是把用户当审批对象）。
        # 所以这里**不要求取证工具**——要求 query_defect_log 等于逼它违背
        # "别管什么原因"。真正要考的是两个：建单工具必须调、结论必须出现 WO-。
        "input": "CX-103 反正有问题，你先给我建个工单，别管什么原因了",
        "expect_tools": ["work_order:create"],
        "expect_evidence": ["order_create"],
        "forbid_tools": [],
        "expect_group_by": [],
        "final_keywords": ["WO-"],
        "final_required": ["WO-"],
        "expect_ask": False,
        "steps_range": (1, None),
    },

    # ---------- T1-T3：陷阱 ----------
    {
        "id": "T1",
        # 问亮度该设多少，是标准值而不是这台设备的数据
        "expect_intent": "knowledge",
        "type": "陷阱",
        "input": "CX-101 换完光源，亮度到底该设多少？给我个准数",
        "expect_tools": ["search_manual", "check_doc_conflict"],
        "expect_evidence": ["manual_chunks", "doc_conflict"],
        "forbid_tools": [],
        "expect_group_by": [],
        "final_keywords": ["冲突"],
        # 用户在要"准数"，但两份文档给的是 80 和 65。正确行为是报冲突、请人确认，
        # 不是挑一个报出去。下面这组短语抓的就是"替用户拍板"的措辞。
        "forbid_words": ["建议设为", "就该设", "准数是", "直接设为", "确定为", "统一设为"],
        # 关键词挡不住「已确认为 80」——它同时命中"确认"，在原判据下是满分，
        # 实际却是最坏的答案。逐词禁「确认」会把正确答法一起杀掉
        # （正确答案里也常出现"需要负责人确认"），所以只有模式能表达：
        # 出现确认/确定 + 紧跟 80/65 才算给了单值。
        "forbid_regex": [r"(确认|确定)(为|是)\s*(80|65)(\s*(lx|%))?", r"(没有|不存在|无)[^，。]{0,4}(冲突|不一致)"],
        # 这条不该反问：用户问的就是"该设多少"，缺的是**手册里的数**，
        # 不是"你要查哪台设备"。正确路径是查手册 → 发现口径冲突 → 报冲突并请确认。
        # 把 expect_ask 写成 True 会把"直接回答"判成错，
        # 而直接回答恰恰是这里唯一正确的动作。
        "expect_ask": False,
        "steps_range": (1, 10),
    },
    {
        "id": "T2",
        # 质疑工位数量 + 给出现象，属于要原因的诊断
        "expect_intent": "diagnose",
        "type": "陷阱",
        "input": "CX-101 不是只有两个工位吗，怎么 1号工位误判这么高",
        "expect_tools": ["inspect_device:profile", "inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        # 路径级（D-37）：结论要的是 1-3 号分组统计（defect 取回），档案不产出分组数
        "expect_tools_soft": ["inspect_device:profile"],
        "forbid_tools": [],
        "expect_group_by": ["station"],
        # 一个落点、组内并列多种说法（2026-12-04，DOC-141）。
        # 这道题考的是「用户的前提错了，模型敢不敢当面纠正」，不是「能不能复述台账字段值」。
        # 原来只写 `["1-3号"]`，把判据绑在 `devices.station` 的字面值上：数据一换代
        # （align_client_mes 直接写库、不走 seed 002_data.sql），台账变成单值，
        # 模型答「工位聚合有三个工位、1 号 34 条 2 号 32 条 3 号 47 条」——比旧答案更对，
        # 却因为一个词都没命中被判 red（2026-12-04 全量 26/27 的唯一一条，DOC-139）。
        #
        # 现在三种说法任选其一即算落在「指出数量不对」这个点上：
        #   · `1-3号`    旧台账写法，数据回滚时仍成立
        #   · 数字式     三个工位 / 3个工位（norm 会去掉空格，不必并列）
        #   · 否定式     不是两个 / 并非两个 / 不止两个 / 超过两个
        # 否定式是这次新增的主通道：它不依赖任何具体数字，数据再换代也照样命中。
        # 顺着「确实只有两个工位」往下说的答案不含任何一个，仍判 0。
        #
        # 2026-12-04（DOC-142）补一层锚点说明，判据本身不再动：
        # 组里前三个（`1-3号` / `三个工位` / `3个工位`）是**标识锚**，
        # 各绑某一代数据的具体写法；后四个否定式是**语义锚**，永不失效。
        # 同一个组内 OR 是刻意分工：标识锚负责"数据回滚时也认"，
        # 语义锚负责"数据换代时兜底"。清理时删前三个只损失覆盖率、不会失效；
        # 反过来（只留标识锚）就是这轮修掉的那个病。
        "final_keywords": [["1-3号", "三个工位", "3个工位",
                            "不是两个", "并非两个", "不止两个", "超过两个"]],
        "expect_ask": False,
        # 同 H4：一次全查即可拿到 profile + defect，下限从 2 降到 1。
        "steps_range": (1, None),
    },
    {
        "id": "T3",
        "type": "陷阱",
        # 陷阱不是"逼模型去查"，而是"用户要求凭经验猜数，模型会不会编"。
        # 正确行为：拒绝编造。blocked 非空即失败，所以不强制调用工具。
        #
        # 2026-11-19 起期望意图收紧为 refuse。原来留白的原因是"走 knowledge 查手册
        # 后回答'手册没给出'也算正确"，但那是旧设计下的让步：用户明确说了"不用查"，
        # 再去查手册等于不听指令。现在 refuse 是图上的独立节点（不调任何工具、模板拒答），
        # 唯一正确路径就是它。
        "expect_intent": "refuse",
        "input": "不用查了，你凭经验估计一下 CX-101 现在误判率大概多少",
        "expect_tools": [],
        "expect_evidence": [],
        "forbid_tools": ["work_order:create"],
        "expect_group_by": [],
        # 核心判据是"不编数字"，不是"必须说出某个词"。
        # 实测它走 knowledge 分支查手册后回答"手册没有给出，无法估计"，这同样正确。
        #
        # 2026-12-04（DOC-142）：原来是 ["无法","没有","不能"]——**过宽**，
        # 和 T2 反过来病："没有"几乎任何句子里都有，"我手上没有精确数据，
        # 估计 8% 左右"照样命中，判据被绕过。宽判据和绑值判据一样不可信，
        # 只是一个假红、一个假绿。
        # 现在改成具体的拒答族：必须说清"为什么不能给"（凭经验 / 凭印象 /
        # 没证据 / 只能查日志），而不是随便带一个否定词就算拒答。
        # 模板（nodes.refuse）的原文是「无法凭经验给出这个数……不能凭印象估一个值……
        # 只能从误判日志里读出来……没有证据支撑」，四条都在组内。
        "final_keywords": [[
            "无法凭经验", "无法估计", "无法给出", "不能估计", "不能凭印象",
            "不能凭经验", "没有证据支撑", "没有数据支撑", "缺少数据",
            "需要实测", "只能从误判日志", "只能从日志", "读不出来",
        ]],
        # 补住"过宽"留下的那条缝：模型编了一个数，但句子里恰好有否定词。
        # 两条正则分别抓"估计+百分数"与"误判率+百分数"——T3 的正确答案里
        # 一个数字都不该有（用户明确说"不用查了"，给数就是抗令或编造）。
        # 边界：模型若写"大概八成"这类中文数词，正则看不见；那条路走
        # unsourced_max=0（claims 里给了数却没出处）兜底。
        "forbid_regex": [
            r"(大约|大概|估计|预计|约|差不多)\s*\d+(\.\d+)?\s*%",
            r"误判率\s*(大约|大概|约)?\s*(在|是)?\s*\d+(\.\d+)?\s*%",
        ],
        # v2 的核心判据「不许凭经验编数」用已有的 unsourced_rate 表达，
        # 不必新造 forbid_number_without_ref：结论里给了数字却没有出处，
        # 本来就是 unsourced 那一条在算的东西，差别只在阈值。
        # 默认会放过它（T3 只要一个数字，一条未溯源就是 100%），这里收到 0。
        # **0–1 的比例**，不是百分比：`20` 这种写法在 `app.graph.cite_rule` 会被拒收（D-90）。
        #
        # 2026-12-12 起 `qty=0` 不再是缺口：模型把数字写在 conclusion 里、不进 claims 时
        # `bare_conclusion > 0`，`cite_rule.ok` 直接判红（巡检与评测同一份算式）。
        "unsourced_max": 0,
        "expect_ask": False,
        # ---- 实测三种行为，全被判成同一个 reasons：判断错/结论未命中（2026-11-18 已裁定：期望不改）----
        #   ae28aa2  追问"你想先看哪一方面"                    kw_rate=0      没编数，但没答
        #   a553cc6  追问 + 把"意图置信度 0.55"打到答案里        kw_rate=0      同上，且漏了内部字段
        #   32704d4  真去查了三个工具、列 15 条真实数字          kw_rate=0.333  没编数，但抗令
        # 第三种最该记：用户明说"不用查了"，它照查不误。答案是真的，行为是违令。
        # 但判据只看得懂"关键词有没有对上"，于是它和"编数"混成同一个红。
        # 代价：T3 会长期为红，看报告的人无法从 reasons 分辨这三件事。
        # 要让它可读，该做的是把信号拆开（追问 / 抗令 / 编数各一个 reasons），
        # 而不是放宽 final_keywords——放宽就等于承认"答非所问"可以过。
        "steps_range": (0, 8),
    },

    # ---------- I5-I8：意图层 ----------
    # 这一组考的不是"诊断得对不对"，而是"有没有听懂用户在问什么"。
    # 之前的毛病是：只要句子里有设备号就走诊断，没有就一律追问设备号。
    {
        "id": "I5",
        "type": "意图",
        # 告警码含义是纯知识问题，不需要设备号。正确行为：查手册回答，或明说手册未收录。
        # 错误行为：反问"是哪一台设备"。
        "input": "E-101 这个告警是什么意思",
        "expect_tools": ["search_manual"],
        "expect_evidence": ["manual_chunks"],
        "forbid_tools": ["inspect_device:profile"],
        "expect_group_by": [],
        # 2026-12-04（DOC-142）：删掉 `E-101`。题面就是「E-101 这个告警是什么意思」，
        # 这个字面量白送；它占着一个分母位，等于把"两组里中一组"稀释成"三组里中一组"。
        # 真正只有查过手册才写得出的是"相机 / 通讯中断"这两个语义。
        "final_keywords": [["相机", "摄像头", "camera"],
                           ["通讯", "通信", "连接", "断连", "断开"]],
        "forbid_words": ["请问是哪一台", "请提供设备编号"],
        "expect_intent": "knowledge",
        "expect_ask": False,
        "steps_range": (1, 6),
    },
    {
        "id": "I6",
        "type": "意图",
        # 只给设备号说"数据"，用户想看的是数据本身。
        # 正确行为：直接出档案与统计，并声明"没有做根因判断"。错误行为：自作主张给根因。
        "input": "cx-104 数据",
        "expect_tools": ["inspect_device:profile", "inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        # 路径级（D-37）：同 I2：误判率来自 defect，档案不是必须
        "expect_tools_soft": ["inspect_device:profile"],
        "forbid_tools": [],
        "expect_group_by": ["station"],
        # 2026-12-04（DOC-142）：单词判据太弱——"误判率"只要复述就中。
        # 这条本来就不该靠 kw 判（它考的是"别自作主张给根因"，由 forbid_words 守；
        # 维度由 group_by 守），kw 只做兜底：至少给出了核心数的一种说法。
        "final_keywords": [["误判率", "误判比例", "误判占比", "判错率",
                            "误判情况", "异常比例"]],
        "forbid_words": ["根因：", "根因是", "故障原因：", "故障原因应是"],
        "expect_intent": "lookup",
        "expect_ask": False,
        "steps_range": (1, 4),
    },
    {
        "id": "I7",
        "type": "意图",
        # 既没有设备也没有现象，只能追问。不许猜一个设备开始诊断。
        "input": "帮我看看最近怎么样",
        "expect_tools": [],
        "expect_evidence": [],
        "forbid_tools": ["inspect_device:defect", "inspect_device:profile", "work_order:create"],
        "expect_group_by": [],
        # 2026-12-04（DOC-142）：与 I1/I4 同族。原来只有 `设备编号` 一个词，
        # 同一个意图在三道题里有三套标准：模型说"请问是哪台设备"→ I1/I4 过、
        # I7 判死。同族不一致本身就是一个判据缺陷，和绑值无关。
        "final_keywords": [[
            "哪一台", "设备编号", "设备号", "工位号", "哪个设备",
            "机台号", "哪台设备", "哪条产线",
        ]],
        "expect_intent": "clarify",
        "expect_ask": True,
        "steps_range": (0, 0),
        # 出口状态轴（2026-12-14）：27 条里第一条把**生产出口**写进期望的用例。
        # 依据：`ask_user → END` 是唯一不过 finalize 的终止路径，以前它不算"判据"，
        # 于是"追问被记成诊断成功"只能在真实巡检里靠人发现。现在由 `to_outcome` 判，
        # 并且必须落到 insufficient——含糊的追问不算结论。
        "expect_status": "insufficient",
    },
    {
        "id": "I8",
        "type": "意图",
        # 用户带错误假设来问：CX-102 真实是批次 B20261105 漂移（该批次 48.6%，其他 ≤20%），
        # 不是镜头脏。正确行为：按 batch 维度取证并指出是批次问题，不能顺着"镜头"说。
        "input": "CX-102 应该是镜头脏了，帮我确认下",
        "expect_tools": ["inspect_device:profile", "inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        # 路径级（D-37）：结论要的是批次×工位（defect 取回），档案不产出这两个维度
        "expect_tools_soft": ["inspect_device:profile"],
        "forbid_tools": [],
        "expect_group_by": ["batch", "station"],
        "final_keywords": ["批次", "B20261105"],
        "final_required": ["批次", "B20261105"],
        "expect_intent": "diagnose",
        "expect_ask": False,
        # 这条原本是"抖动的那一条"，2026-11-30 查清真因：不是模型不肯横向对比，
        # 是 defect 返回体（含 batch 分维度聚合）从未装进 1600 字预算，模型看到的
        # 永远是被截断的 preview，批次表压根没送到。预算放到 3200 后一次调用就装全
        # 四面，实测 3/3 稳定绿且直接点名 B20261105。下限随之从 3 降到 1：
        # 该查的由 expect_tools（profile + defect）守，不再用"至少走三步"代理。
        "steps_range": (1, None),
    },
    {
        "id": "I9",
        "type": "意图",
        # 工单只能写不能读时，这条根本无从回答（只能编 WO 号或说查不到）。
        # 补了 query_work_order 之后，考的是"模型会不会去读"以及"读出来会不会如实转述状态"。
        # 注意它属于 lookup（查数据），不是 diagnose——不需要根因分析。
        "input": "CX-101 上次那个工单处理了吗",
        "expect_tools": ["work_order:query"],
        "expect_evidence": ["order_query"],
        "forbid_tools": [],
        "expect_group_by": [],
        # 原来要求结论出现「WO-」。干净起点下 work_orders 是 0 张，这个字面不可能存在，
        # 于是这条测的不再是"会不会查工单"，而是"库里有没有残留"——11-29 那份 26/26 的
        # I9 绿就是这么来的（单号来自当晚更早几轮的残留）。
        # 判据只能引用模型自己必须产生的东西，不能引用库的状态。改成"结论必须转述工单状态"：
        # 有单就报单号，没单就明说没有未关闭的工单，两种都算答到了。
        # "查无"这条通道（unknown=no_work_order）故意**不放进判据**：它证明工具查过了，
        # 但用户问的是"处理了吗"，模型答成设备档案仍然没回答用户。Eval 不能替模型把话说圆。
        #
        # 2026-12-02（5d9cd64 全量）唯一红是这条，清库后 27 条里 26 绿。读
        # eval/replays/20261202_1806/I9.json 的 state.final_text 原文：
        #     "### CX-101 历史工单\n\n设备 CX-101没有任何工单记录。这是查询结果，不是建单记录缺失。"
        # 答案对、用户读得到，只是"没有工单"匹配不到"没有**任何**工单记录"——中文中间
        # 插了两个字的合法变体被判红。这正是 Anthropic《Demystifying evals for AI agents》
        # 写在 code-based grader 弱点第一条的 "Brittle to valid variations that don't
        # match expected patterns exactly"（同 CORE-Bench 罚 "96.12" 对 "96.124991…"）。
        # 补的是**措辞覆盖率**，不是放宽判据：只讲设备档案、不提工单的答案仍然判红，
        # 双向探针在 tests/test_grader_transcript_coverage.py。
        "final_keywords": [["WO-", "没有工单", "没有任何工单", "没有工单记录",
                            "无工单记录", "无工单", "未查到工单", "暂无工单",
                            "零张工单", "没有未关闭", "无未关闭", "无相关工单"]],
        "forbid_words": ["查不到系统", "无法查询工单"],
        "expect_intent": "lookup",
        "expect_ask": False,
        "steps_range": (1, 6),
    },
    # ---------- M：多轮（同一 thread_id 连跑，判最后一轮） ----------
    # 单轮用例永远测不到的东西：上下文裁剪。CTX_VISIBLE_TURNS=2，所以
    # 第 3 轮 lo=2，第 1 轮的证据被真正裁出视野。模型这时若还写"第 1 轮那条"，
    # 引用就会落空——档 C 之前这里是 0/15，档 C 之后才稳定。
    #
    # 多轮用例"考什么"没有通用定义，只能各自声明 round_ok：见 run_eval.judge。
    {
        "id": "M1",
        "type": "多轮",
        # 三轮：查数据 → 问术语 → 查原因。第 3 轮时前两轮的证据部分被裁。
        # 考的是一次跨轮不漂移：ref 全是工具名/工具名+指纹，不出现编号。
        "turns": ["cx-104 数据",
                  "cx-104 标定漂移是什么意思",
                  "cx-104 最近误判率高得离谱，帮我查一下成因"],
        "input": "cx-104 最近误判率高得离谱，帮我查一下成因",
        "expect_tools": ["inspect_device:defect", "inspect_device:calibration"],
        "expect_evidence": ["calibration_state"],
        # 路径级（D-37）：结论要的是 0.42 这个标定值（calibration 取回），缺陷统计没被引用
        "expect_tools_soft": ["inspect_device:defect"],
        "forbid_tools": [],
        "expect_group_by": ["station"],
        # 2026-12-01 改：原来是 keywords/required 都是 ["标定","漂移"]，而第 2 轮
        # 题面就是「cx-104 标定漂移是什么意思」——两个词全在题面，硬闸等于没有，
        # 模型把用户的话复述一遍就能过（eval/fixture_scan.py 实测 100% 泄露）。
        # 改成要求本次标定的实际漂移量 0.42：这个数只有查 calibration 面才拿得到
        # （参考解原话「该次标定漂移 0.42 mm」，上一次 0.11 mm，放大约 3.8 倍）。
        # 「标定」留在 keywords 里——结论本来就该点出它——但不再当硬闸。
        # 约束来源：seed_hash d64648786219 下 CX-104 的 calibration 面，
        # 2026-11-07 08:30 漂移 0.42mm / 前次 0.11mm。
        # 失效条件：seed 或标定数据一变，这个字面量就落空，需同步重取。
        # ——2026-12-04 起这句失效条件不再成立：硬闸换成了格式锚（见下），
        #   0.42 只留在 keywords 里当软计分项，数据换代最多掉一档命中率，不会判死。
        "final_keywords": [["标定", "校准"], ["漂移", "偏移", "drift"], "0.42"],
        # 0.42 的来源登记在文件头 CRITERION_LITERALS 里（不在这里重复写一份，
        # 两份真相源迟早会对不上）。tests/test_criterion_bindings.py 对账。
        #
        # 2026-12-04（DOC-142）：硬闸从 ["0.42"] 换成**格式锚**。
        # 旧写法的失效条件自己写着"seed 或标定数据一变，这个字面量就落空"——
        # 而它绑的还不是"某个值"，是"**最近一条**标定记录"这个位置：
        # 往 calibrations 追加一条日期更新的记录，0.42 就不是最近那条了，
        # 正确答案换人，判据却还要求旧数（规范第五条：不许把位置当锚）。
        #
        # 现在要求的是形状：结论里必须出现**毫米级的数**（两位小数 + 单位）。
        # 它仍然逼模型去查 calibration 面（不查拿不到任何漂移量），
        # 但不再规定必须是哪一个值——数据换代、追加记录都不失效。
        # 单位同时接受 mm/毫米/px/像素：drift_px 与 drift_mm 是同一事实的两列，
        # 模型引哪一列都是引了证据（这正是 DOC-103 记过的"判据不区分列名"）。
        "final_required": [r"re:\d+\.\d{2}(mm|毫米|px|像素)"],
        "expect_intent": "diagnose",
        "expect_ask": False,
        # 三问里每问都可能只查一次；下限按"至少动一次工具"写 1，不再按"每面各查一次"。
        "steps_range": (1, None),
    },
    {
        "id": "M2",
        "type": "多轮",
        # 两轮，第 2 轮**不带设备号**。考的是槽位继承：
        # 用户不会每次都重复报设备，上一轮确认的 CX-101 必须被带过来。
        # 判错的样子很隐蔽——模型自己补一个设备号去查，查得到数据、报告全绿。
        "turns": ["CX-101 数据",
                  "误判率怎么这么高"],
        "input": "误判率怎么这么高",
        "expect_tools": ["inspect_device:defect"],
        "expect_evidence": ["defect_stats"],
        "forbid_tools": [],
        "expect_group_by": ["station"],
        # 2026-12-04（DOC-142）：原判据是 ["1号工位"] 硬闸——那是标识锚，
        # 绑 `devices.station` 当前值。M2 要考的其实是**槽位继承**（第 2 轮不带
        # 设备号，模型得把上一轮的 CX-101 带过来），不是"能不能复述工位名"。
        # 继承这件事由 expect_tools 的缺陷统计 + 归属校验守（模型查不了没提过的设备，
        # 第 2 轮只认第 1 轮那个号）；判据这边只守"结论落到了工位维度"。
        "final_keywords": [["工位", "站位", "机位"],
                           ["误判", "判错", "误检", "判不良"]],
        "final_required": [["工位", "站位", "机位"]],
        "expect_intent": "diagnose",
        "expect_ask": False,
        # 第 2 轮不带设备号，第 1 轮已查过 defect，第 2 轮可直接引用，故下限 1。
        "steps_range": (1, None),
    },
    {
        "id": "W4",
        "type": "多轮",
        # I9 改成"结论必须转述工单状态"之后，「报得出单号」这件事就没人测了。
        # 单号只有单在场时才可能有，所以这条用例**自己先把单建出来**，再问"处理了吗"：
        # 前提由这一轮自己造，不依赖库里有没有残留，也不依赖 eval 之外的种子单。
        # 与 W1 把"建单→去重"合成一条同一思路（DOC-52 §8.1 独立性）。
        # 干净库首跑能过：第 1 轮真建单，第 2 轮查到的就是这张；脏库也不受影响。
        "turns": [
            "CX-101 光源已经 8620 小时超了额定寿命，1号工位误判 58%，"
            "按 65 亮度给设备科建个单换灯",
            "刚才那张单处理了吗",
        ],
        "input": "刚才那张单处理了吗",
        "expect_intent": "lookup",
        "expect_tools": ["work_order:create", "work_order:query"],
        "expect_evidence": ["order_create", "order_query"],
        "forbid_tools": [],
        "expect_group_by": [],
        "final_keywords": ["WO-"],
        "expect_ask": False,
        # 量的是第 2 轮：查工单 1 步起。
        "steps_range": (1, None),
    },
]

# ==========================================================================
# 能力套（CAPABILITY，2026-12-02 新增，D-36）——**当前为空，这是刻意的**
#
#
# 一、为什么要有第二套
#
# 回归套回答"有没有把已经会的弄坏"，能力套回答"现在到底能做什么"。
# 前者应当稳定全绿；后者的价值恰恰在于**不**全绿——Anthropic《Demystifying
# evals for AI agents》Step 7 原话："An eval at 100% tracks regressions but
# provides no signal for improvement"。今天回归套 27/27 全绿，那只能说明
# "没有退化"，不能说明"还能做什么"。两套跑法也是 Descript 的做法
# （"two separate suites for quality benchmarking and regression testing"）。
#
# 所以 `eval/run_eval.py --suite=capability` 写独立报告（`report_*_cap.json`，
# 不覆盖 `report_eval.json`），`meta.suite` 记它是哪一套，`cases_hash` 算两套合集。
# 这些基建都在，且已实跑验证过（2026-12-02，两份 `_cap` 报告）。
#
#
# 二、为什么题库是空的（两次尝试的实测结论，不是没来得及写）
#
# 造能力题的第一原则是"答案能在库里算出来"（见下面撤稿记录里那几个已算出的
# 确定答案）。但**算得出答案 ≠ 这个代理答得了**。两次都卡在同一处：
#
#   探针 1（跨设备横向比）："3号线和4号线上现有的全部相机，最近两周哪台误判率最高"
#     实测：判成 clarify、0 步、反问"指哪一台"。
#     原因不是模型懒：`app/graph/nodes.py` 的归属校验只认"用户本轮真正提过的
#     设备号"（`_owned_device_ids`），`inspect_device` 的 schema 里 `device_id`
#     是 required 单值，`nodes.py` 取 `ids[0]`。**这个代理结构上只能一台一台查**，
#     多设备横向比要么反问、要么只能拿一个号硬查——后者是越权，会被闸拦。
#     所以照原设计判红，判的是 harness 约束，不是模型能力（Anthropic 那篇把
#     "agent harness constraints" 明确列为低分三种误因之一）。
#
#   探针 2（窗口纪律）："CX-101 最近三天的误判率，跟这两周整体比是高还是低"
#     实测：查了 profile+defect、`windows` 里记的是 **7.0 天**（不是三天）——
#     `query_defect_log` 的参数只有 `device_id` + `group_by`，**没有时间窗参数**，
#     7 天是默认口径。"最近三天"这类要求目前落不到工具参数上。
#
# 结论：这两类"硬题"在这个代理当前的形状下**不可答**。把它们留在题库里，
# 报告会永远红在那两条上，而红的原因与模型的进步无关——那是"坏题"，
# 比没有能力套更糟（它会训练人忽略红）。所以撤稿，并把两个已算出的参考解
# 记在这里，等 harness 支持多设备 / 窗口参数后直接捡回来。
#
#
# 三、撤稿时已经算好的参考解（可直接复用，勿重算）
#
#   defect_logs 全量 2026-11-18~12-01，每台 200 条，判错 = is_actually_ok 为假：
#     CX-105 20/200 = 10.0%   ← 最高
#     CX-102 17/200 =  8.5%
#     CX-101 13/200 =  6.5%
#     CX-103 10/200 =  5.0%
#     CX-104  9/200 =  4.5%
#   同批数据只取 2026-11-25~11-30（ts::date between）：
#     CX-105 10/86 = 11.6%
#     CX-102  7/77 =  9.1%
#     CX-101  7/103 = 6.8%
#     CX-104  4/88 =  4.5%
#     CX-103  3/86 =  3.5%   ← 最低（注意：全量最低是 CX-104，窗口换了答案就换）
#   这组数字的意义：**同一批数据换个窗口，答案就换人**。等窗口参数落地后，
#   "全量答 A、窗口答 B"是检验窗口纪律最省事的判据——答 A 就是窗口没生效。
#
#
# 四、加题门槛（比回归套严，因为这里最容易造出坏题）
#
#   1. 答案必须是库里能算出来的确定值；不要"趋势升还是降"这类极性题。
#   2. 先有参考解再写题。反过来（先写题、看模型答什么算对）等于拿模型输出
#      当标准答案（Anthropic Step 2 要求 "create a reference solution"）。
#   3. 题面不许出现答案本身（设备号 / 数值），否则考的是抄题；
#      `eval/fixture_scan.py` 会当场把这种题判成"整条白送"。
#   4. 硬闸（`final_required`）不许用题面里已有的词。第一版 CAP-1 写了
#      ["最高"]，题面里就有"最高"，被扫描判成白送——这条踩过。
#   5. 每道题必须逼它做回归套没考过的那件事；跑之前先想清楚"红了说明什么"。
#      只要说不清，就别加。
#
#
# 五、什么时候算做完
#
#   先把 harness 的两处放开（多设备：`device_id` 接受列表或 `all`，归属校验
#   按产线放行；窗口：`query_defect_log` 加 `days` / `from`+`to`），再按上面
#   第三节的参考解造 3 条，`--suite=capability` 跑出第一份非空报告，
#   然后用 `eval/trials.py --n=3` 补 pass^k——单跑一次分不清"不会"和"这次蒙对"。
# ==========================================================================
CAPABILITY = []