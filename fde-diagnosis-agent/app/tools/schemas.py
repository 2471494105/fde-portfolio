"""4 个工具的 function-calling schema（OpenAI / Ollama 通用格式）。

按意图分组，不按端点分组（Anthropic《Writing effective tools for agents》，2025-09-11）：
原来的 8 个是"一张表一个工具"的端点镜像，模型问一句要连调三条、再自己 join；
现在是"看设备 / 查手册 / 比冲突 / 办工单"四个意图，一次调用拿回同一意图下的全部原料。

描述里写死取证要求，而不是靠提示词约束——W0 实测证明：提示词加硬约束会让
语义正确率从 40% 掉到 20%（指令过载）。把要求放进工具描述，模型选工具时就看到。
"""

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "inspect_device",
            "description": (
                "看**一台设备**的当前状态。用 aspects 说明要看哪几面，一次调用把这些面全部返回："
                "profile 档案（产线/工位/相机·镜头·光源型号/安装日期/保养周期/误判条数）、"
                "defect 误判日志（按 group_by 聚合的误判率与样本）、"
                "calibration 标定记录（最近几次的时间·漂移量·结果·操作人）、"
                "light 光源（累计点亮时长/额定寿命/亮度历史）。"
                "aspects 用英文逗号连接，例如 `profile,defect`；不传等于四面全查。"
                "凡是问『我这台』的当前配置、实际取值、最近记录，都只能用它——"
                "手册里只有通用规程，没有某台设备实际怎么配、配了多少。"
                "在任何涉及具体设备的诊断开始时先选 profile 确认设备存在；"
                "如果设备编号查不到，不要假设它存在，直接说明未查到并列出可用设备。"
                # ── 取证要求：判断方向靠分布，不靠单条指标 ──────────────────
                "判断是硬件还是算法问题，看误判是否集中："
                "集中在某个工位(station)说明该工位的镜头/光源/标定有问题，偏硬件；"
                "集中在某个物料批次(batch)或某个缺陷类型(defect_type)说明模型与参数是各工位共用的，偏算法；"
                "按小时(hour)聚合看单日内的时段规律。"
                "只查一个维度就下结论属于取证不足，硬件类排查至少再带上工位分布"
                "（group_by 一次可传多个维度，用英文逗号连接，例如 station,batch）。"
                # ── 时间线：必查维度，不是可选维度 ───────────────────────────
                "**时间线是必查维度，别当可选项。**只要用户的话里出现"
                "『最近变多了』『从上周开始』『某天之后就明显不对』这类"
                "**从某个时点起发生变化**的描述，就先按 day 看按天趋势，再谈原因。"
                "缓慢漂移和阶跃突变在总量上看不出来，在 day 维度上一眼就是拐点；"
                "而默认 7 天窗口可能把拐点截在窗外，所以这种情况要同时把 time_from 往前推。"
                "（CX-104 实测：按总量看是『四类缺陷都高、两工位都高』，"
                "按 day 看才发现 11-07 是 15.4%、11-08 起跳到 63.2%。）"
                # ── 用户的前提不是证据 ──────────────────────────────────────
                "**用户带来的猜测不构成证据。**『是不是阈值设太严』『是不是镜头脏了』"
                "只说明他在怀疑什么，不说明数据支持什么。整体误判偏高而原因不明时，"
                "先 day 看时间线 + calibration 看标定漂移，再看算法侧参数；"
                "不要因为用户的猜测落在算法侧，就把时间维度和标定记录跳过——"
                "那正是被他的前提框住、停止取证的过程。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "设备编号，例如 CX-101"},
                    "aspects": {
                        "type": "string",
                        "description": (
                            "要看哪几面，英文逗号连接，可选 profile / defect / calibration / light。"
                            "例：`profile,defect` 只看档案与误判；不传等于四面全查。"
                            "看到 `unavailable` 里列出的面，说明那一面有查询但没有数据，"
                            "是事实而不是服务故障。"
                        ),
                    },
                    "time_from": {
                        "type": "string",
                        "description": (
                            "defect / calibration 的时间下界，YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS。"
                            "留空只取最近 7 天——如果用户说的是一周以上（最近一个月、"
                            "这两个月、从某月某日起），必须把该起点写进 time_from，"
                            "否则趋势会被 7 天窗口截断，看到的只是平台期。"
                            "返回里的 time_from / time_to / window_days 是**实际生效**的窗口"
                            "（不是你传的那两个参数，留空时是工具按数据最新时间往前推的）；"
                            "另有一个 window_declare，是可以**直接照抄**的一句"
                            "（例如「2025-10-01 至 2026-11-14，共 409.7 天」）；"
                            "结论里请原样引用它，不要自己换算，也别只写「最近」而不给起止——"
                            "读者没法判断你算的是他说的那一段。"
                            "反过来的方向同样成立：用户说了更短的范围（最近一周、近三天）时，"
                            "不要自行放宽——按该范围设 time_from；范围内样本太少，"
                            "就在结论里写明「样本不足」和实际条数，不要用更长的窗口代替用户问的那一段。"
                        ),
                    },
                    "time_to": {
                        "type": "string",
                        "description": "时间上界，留空则取数据最新时间（不是 now()）",
                    },
                    "group_by": {
                        "type": "string",
                        "description": (
                            "defect 的聚合维度：hour 小时 / day 按天（判断缓慢漂移类故障必须用这个维度）"
                            " / station 工位 / defect_type 缺陷类型 / batch 物料批次。"
                            "**可以一次传多个维度，用英文逗号连接，例如 station,batch**——"
                            "一次调用会把每个维度分别聚合、分别返回，不要为了看几个维度分几次调用。"
                            "不知道选哪个时先查 station——误判最常见的形态是集中在单个工位。"
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "calibration 返回最近几条，默认 5，上限 20",
                    },
                },
                "required": ["device_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_manual",
            "description": (
                "在设备手册/作业指导书中做语义检索，返回最相关片段及出处。"
                "只返回**通用规程与标准条文**，不含任何具体设备的实际记录、历史日期或当前取值："
                "查『CX-104 上次什么时候标定的』应该用 inspect_device(aspects=calibration)，"
                "本工具只会返回『规程要求每 90 天标定一次』这种通用条款。"
                "适合查通用设定值、判定阈值、处置步骤、条款含义。"
                "引用手册内容时必须注明来源文档与章节。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索问题，例如 光源亮度设定标准值"},
                    "top_k": {"type": "integer", "description": "返回条数，默认 3，最多 8"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_doc_conflict",
            # D-65（#66 归因）：11 条形状不符里 8 条是冲突配对被写成单值指整个
            # conflicts 数组，H1 首稿还把 {param_name=} 选择器用在键控 dict 上判硬错。
            # 模型会写 items（13 条调本工具的用例 8 条零形状问题），只是不稳定——
            # 所以这里把结构与写法从"可选"变"明示"。依据与失效条件见 eval/报告状态.md。
            "description": (
                "检测同一个参数在厂商手册、厂内SOP、保养计划、质量目标之间是否存在取值冲突。"
                "规则：只要发现不同文档对同一参数给出不同数值，就说明存在冲突，"
                "此时不要自行挑选一个值继续推理，必须把冲突上报给用户并请其确认口径。"
                "一次可查多个参数（param_name 用英文逗号连接），结果按参数放在 by_param 里；"
                "不要为每个参数单独调用一次，那会把同一个判断拆成多次噪声。"
                "返回结构：单参数时 conflicts 数组在顶层；多参数时 by_param 是按参数名键控的"
                "字典，引用路径用点连接，如 check_doc_conflict#by_param.标定周期(天).conflicts，"
                "不要对 by_param 用 {param_name=} 选择器——那是数组记录语法，字典上取不到。"
                "结论里引用冲突取值必须用 items 配对（key 写来源文档名、field 写 value），"
                "不要写成一条 value 指整个 conflicts 数组——那样核对不了哪个值属于哪份文档。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "param_name": {
                        "type": "string",
                        "description": (
                            "参数名，例如 光源亮度设定、标定周期(天)、判定置信度阈值。"
                            "多个参数用英文逗号连接一次查完（如「光源亮度设定,标定周期(天)」）。"
                        ),
                    },
                },
                "required": ["param_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "work_order",
            "description": (
                "工单这一个意图：action=query 查历史工单（只读），action=create 建维修工单并分派。"
                "①用户问『上次那个工单处理了吗』『这台设备建过单吗』『现在有哪些待处理的』→ action=query；"
                "不要凭印象回答，更不要编造工单号。"
                "②根因已确认、要给出处置动作，或用户明确要求建单（例如『先给我建个工单，别管什么原因』）"
                "→ action=create，不要自行降级成只做诊断。根因没确认时，root_cause 如实写"
                "『用户要求派工，根因待查』，用户是派工人，不是审批对象。"
                "建单前要先完成取证，不能凭猜测编根因；同一设备同一故障分类若已有未关闭的工单，"
                "会返回那张已有单（deduped=true），不会重复建单。"
                "成功后返回的 order_id 必须原样出现在最终结论里（conclusion 或 advice），"
                "只说『已建单』而不写单号，用户就查不到这张单，等于没办成。"
                "query 的 state 区分三种情况：device_not_found（设备不在台账）、"
                "no_order（设备存在但没有任何工单）、found（查到工单）；"
                "查到 0 条时如实说『没有工单记录』，不要说成『系统查不到』。"
                "query 返回里恒带 scope（device:CX-101 或 全厂(status=待处理)），引用时必须说明范围，"
                "不要把全厂结果当成某台设备的。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["query", "create"],
                        "description": "query 只读查历史；create 建单（下列建单字段必填）",
                    },
                    "device_id": {
                        "type": "string",
                        "description": (
                            "设备编号，例如 CX-101。create 时必填；"
                            "query 时与 status 至少给一个，两个都不给会被拒绝（bad_args）——"
                            "那等于拖全厂整张工单表。"
                        ),
                    },
                    "status": {
                        "type": "string",
                        "description": "query 时的工单状态精确匹配，例如 待处理；不传则不限状态",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "query 时最多返回条数，默认 10，单台上限 50、全厂 20",
                    },
                    "root_cause": {"type": "string", "description": "create：根因，一句话，例如 光源超额定寿命导致亮度衰减"},
                    "root_cause_code": {
                        "type": "string",
                        "enum": [
                            "light_degradation",
                            "lens_contamination",
                            "calibration_drift",
                            "batch_drift",
                            "threshold_misconfig",
                            "other",
                        ],
                        "description": (
                            "create：根因分类，用于幂等去重（同设备同分类同时只允许一张未关闭的工单）。"
                            "light_degradation 光源衰减/超寿命；lens_contamination 镜头污染；"
                            "calibration_drift 标定漂移；batch_drift 物料批次漂移；"
                            "threshold_misconfig 判定阈值不当；other 其他"
                        ),
                    },
                    "severity": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                        "description": "create：high 需停机/设备科介入；medium 需工艺或算法调整；low 班组自处理",
                    },
                    "actions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "create：处置动作列表，每条一句话",
                    },
                    "evidence_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "create：支撑该根因的证据引用。每条必须是一个可解析的指针，"
                            "格式「工具名#字段路径」；同一工具在一轮里调过多次时，"
                            "写成「工具名{参数名=值}#字段路径」以区分是哪一次调用。"
                            "数组里某一条记录用内容指认，写「数组名{字段=值}」，不要用位置下标："
                            "inspect_device{group_by=station}#defect.groups{key=1号工位}.rate；"
                            "没有能唯一定位的字段时才退回 groups[0]。"
                            "例如：inspect_device#defect.false_positive_rate。"
                            "不要写「1号工位误判率57.6%」这类自然语言复述——那样的引用"
                            "无法被程序核对，等于没有证据。"
                        ),
                    },
                },
                "required": ["action"],
            },
        },
    },
]
