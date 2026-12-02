"""生成 W1 主库种子数据 → data/seed/002_data.sql

设计目标：让 5 类故障各有**可区分的统计特征**，能被 query_defect_log 的聚合查出来。

    设备      故障类型      证据特征
    CX-101   光源衰减      误判集中 1 号工位 + 夜班密集；光源 8620h 超额定 8000h；亮度被两次下调
    CX-102   新物料批次    误判集中 batch B20261105
    CX-103   单一缺陷阈值  误判集中 defect_type=划痕
    CX-104   标定漂移      11-08 之后误判陡增，与 calibration 的 drift_mm 超阈值吻合
    CX-105   镜头污染      误判率随时间单调上升，标定正常、无告警

数据说明：型号参考 Cognex In-Sight 2800 系列、Keyence CV-X400 系列公开规格；
告警码为仿真实格式自编（E-xxx），非厂商官方文档原文。
"""

import os
import random
from datetime import date, datetime, timedelta
from pathlib import Path

RNG = random.Random(42)

# ── 数据时间轴锚点 ────────────────────────────────────────────────
# 约束来源：评测题面大量使用相对时间词（「昨天」「最近 7 天」），种子若把日期
#   写死，从锚点的第二天起「昨天」就查不到任何数据。DOC-117 §8 记过一次：
#   锚点停在 2026-11-14，到 12-01 已差 17 天，模型按墙钟解释「昨天」时窗口全空。
# 依据：锚点默认取「运行日 - 1」，使「昨天」恒有数据；要复现旧报告时用
#   FDE_SEED_ANCHOR=2026-11-14 固定回历史锚点（生成出的 SQL 与旧版逐字节一致）。
# 失效条件：题面若改用绝对日期（「11 月 5 号」那种），锚点必须固定成那个日期，
#   不能再用 today-1——否则题面和数据会一起漂，用例永远对不上。
_OLD_ANCHOR = date(2026, 11, 14)  # 历史种子最后一天（11-01 起 14 天）
_ANCHOR = (
    date.fromisoformat(os.environ["FDE_SEED_ANCHOR"])
    if os.environ.get("FDE_SEED_ANCHOR")
    else date.today() - timedelta(days=1)
)
SHIFT = _ANCHOR - _OLD_ANCHOR


def T(s):
    """把写死的历史时间戳平移到当前锚点。字符串或 datetime 都收。

    为什么是"平移"而不是全改成 now() 表达式：种子是一份可 diff 的静态 SQL，
    全改相对表达式之后就再也读不出「几号几点发生了什么」；平移保留原始编排
    （同步标定、11-07 标定告警、11-08 误判陡增），只整体挪日期。

    哪些**不**平移：install_date（设备安装日）、last_replaced_at（上次换灯日）、
    「装机调试设定」那几条亮度记录——它们是历史事实，不是近期观测。
    批次号 B20261105、工单号 WO-20261105-001 同理，是标识符不是时间。
    """
    dt = s if isinstance(s, datetime) else datetime.fromisoformat(str(s))
    return dt + SHIFT


START = T(datetime(2026, 11, 1, 0, 0, 0))
DAYS = 14

DEVICES = [
    # device_id, line, station, camera, lens, light, install, cycle
    ("CX-101", "3号线", "1-3号工位", "In-Sight 2801", "16mm", "CA-DC21E", "2025-03-12", 90),
    ("CX-102", "3号线", "1-3号工位", "In-Sight 2802", "16mm", "CA-DC21E", "2025-05-20", 90),
    ("CX-103", "3号线", "1-3号工位", "CV-X420 + CA-H200CX", "16mm", "CA-DC21E", "2024-11-08", 90),
    ("CX-104", "4号线", "1-2号工位", "CV-X450 + CA-H200CX", "16mm", "CA-DC21E", "2024-08-15", 90),
    ("CX-105", "4号线", "1-2号工位", "In-Sight 2800", "16mm", "CA-DC21E", "2025-09-01", 90),
]

STATIONS = {  # 每台设备覆盖的工位
    "CX-101": ["1号工位", "2号工位", "3号工位"],
    "CX-102": ["1号工位", "2号工位", "3号工位"],
    "CX-103": ["1号工位", "2号工位", "3号工位"],
    "CX-104": ["1号工位", "2号工位"],
    "CX-105": ["1号工位", "2号工位"],
}

DEFECT_TYPES = ["划痕", "凹坑", "尺寸超差", "污渍"]
BATCHES = [f"B2026{1100 + i}" for i in range(10)]  # B20261100 ~ B20261109
BAD_BATCH = "B20261105"  # CX-102 的问题批次

# CX-104 的标定历史：(时间, 漂移量 mm)。结果由 0.3 mm 阈值决定，不在这里写。
#
# 为什么提到模块级：**判据里有字面量绑着它**——eval/trajectories.py 的 M1
# 把 final_required 绑在 2026-11-07 08:30 的 0.42 上（那是"只有查 calibration
# 面才拿得到"的数）。原来这组数写在函数体内，测试 import 不到，判据与种子之间
# 就没有任何东西看守：改这一行，全套测试照样绿，而 M1 的硬闸会永远满足不了。
#
# 约束来源：CX-104 的故障画像是「标定漂移」——11-07 标定告警，11-08 起误判陡增。
# 依据：漂移超 0.3 mm 判「告警」，0.42 是唯一越线的一次；前一次 0.11。
# 失效条件：改本列表任一数值，M1 的字面量即失效；
#   tests/test_criterion_bindings.py 会红并指出"改判据或改种子，二者必居其一"。
#   **没有做成"从证据现取"是有意的**：判据若从返回体里取真值，取不到时只能放过，
#   那就会退化成假绿（I3 的老形态）。宁可让它在种子上硬绑、由测试看守。
#
# 时间走 T()：整体随锚点平移，但 0.42 与「标定告警→次日误判陡增」的相对位置
# 不变。eval/trajectories.py 的 CRITERION_LITERALS["0.42"]["at"] 也随它动态算，
# 不再写死 2026-11-07 08:30。
CX104_CALIBRATIONS = [
    (T(datetime(2026, 8, 12, 10, 0)), 0.05),
    (T(datetime(2026, 9, 20, 14, 0)), 0.08),
    (T(datetime(2026, 10, 26, 9, 30)), 0.11),
    (T(datetime(2026, 11, 7, 8, 30)), 0.42),
]

# 告警码字典（仿真实格式自编）
ALARMS = [
    ("E-101", "相机未连接或通讯中断", "网线松脱、相机掉电", "critical"),
    ("E-102", "触发信号超时", "PLC 触发回路异常、编码器信号丢失", "warning"),
    ("E-201", "光源亮度低于设定值", "光源老化、驱动电流不足", "warning"),
    ("E-202", "光源累计点亮时长超过额定寿命", "光源衰减，需更换", "warning"),
    ("E-301", "标定数据无效或过期", "标定后未保存、标定板偏移", "warning"),
    ("E-401", "图像对比度不足", "镜头污染、光源衰减、工件表面反光", "info"),
    ("W-501", "连续判定 NG 超过阈值", "阈值过严或确实存在批量不良", "info"),
    ("W-502", "误判率超过设定阈值", "需人工复核判定参数", "warning"),
]


def night_weight(hour: int) -> float:
    """夜班（22:00-06:00）误判更明显，模拟光照不足放大光源问题。"""
    return 1.0 if 6 <= hour < 22 else 2.2


def fp_prob(device: str, ts: datetime, station: str, defect_type: str, batch: str) -> float:
    """返回该条被判 NG 但实际良品的概率（over-kill 概率）。"""
    hour = ts.hour
    day_idx = (ts - START).days

    if device == "CX-101":
        # 光源衰减：集中 1 号工位，夜班更严重
        base = 0.52 if station == "1号工位" else 0.07
        return min(0.92, base * night_weight(hour))

    if device == "CX-102":
        # 新物料批次
        return 0.58 if batch == BAD_BATCH else 0.06

    if device == "CX-103":
        # 单一缺陷类型
        return 0.66 if defect_type == "划痕" else 0.05

    if device == "CX-104":
        # 标定漂移：11-08 之后陡增
        return 0.44 if day_idx >= 7 else 0.06

    if device == "CX-105":
        # 镜头污染：脏的是 1 号工位那台相机的镜头，误判只在该工位随运行时间加速累积
        # （二次曲线，前段慢、后段快）；2 号工位镜头正常，维持基线。
        #
        # 2026-11-19 修复：早期实现漏了工位分支（`return 0.03 + 0.45 * t * t` 对整台设备生效），
        # 所有工位、所有缺陷类型一起上升，统计特征上更像"阈值/模型侧"而不是"某一台镜头脏"。
        # 结果是 H2 那道题（期望"镜头污染"）无法被数据支持，模型按数据判成"算法侧"反而是对的。
        t = day_idx / (DAYS - 1)
        if station == "1号工位":
            return 0.03 + 0.55 * t * t
        return 0.04

    return 0.05


def gen_logs(device: str, n: int) -> list:
    rows = []
    stations = STATIONS[device]
    for _ in range(n):
        # 时间：14 天内均匀，夜班段额外加样本（现场夜班产出也高）
        day = RNG.randrange(DAYS)
        if RNG.random() < 0.35:
            hour = RNG.choice([22, 23, 0, 1, 2, 3, 4, 5])
        else:
            hour = RNG.randrange(6, 22)
        ts = START + timedelta(days=day, hours=hour,
                               minutes=RNG.randrange(60), seconds=RNG.randrange(60))

        station = RNG.choice(stations)
        defect_type = RNG.choice(DEFECT_TYPES)
        batch = RNG.choice(BATCHES)

        # 让 CX-102 的问题批次在样本里占比更高（符合"换了一批料"的现场）
        if device == "CX-102" and RNG.random() < 0.3:
            batch = BAD_BATCH
        # 让 CX-103 的划痕样本更多（"只有划痕老判错"说明划痕判得多）
        if device == "CX-103" and RNG.random() < 0.35:
            defect_type = "划痕"

        is_actually_ok = RNG.random() < 0.93  # 绝大多数产品是良品

        p_ng = fp_prob(device, ts, station, defect_type, batch)
        if is_actually_ok:
            # 良品被判 NG 的概率 = 误判概率
            verdict = "NG" if RNG.random() < p_ng else "OK"
            confidence = RNG.uniform(0.70, 0.94) if verdict == "NG" else RNG.uniform(0.90, 0.99)
        else:
            # 真不良被漏检的概率较低
            verdict = "OK" if RNG.random() < 0.08 else "NG"
            confidence = RNG.uniform(0.88, 0.99) if verdict == "NG" else RNG.uniform(0.55, 0.75)

        rows.append((ts, device, station, defect_type, round(confidence, 3),
                     batch, verdict, is_actually_ok))
    rows.sort(key=lambda r: r[0])
    return rows


def sql_str(v) -> str:
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, datetime):
        return "'" + v.strftime("%Y-%m-%d %H:%M:%S") + "'"
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def main():
    out = ["BEGIN;",
           "TRUNCATE defect_logs, alarm_events, calibrations, light_brightness_history, "
           "light_usage, work_orders, devices, alarms RESTART IDENTITY CASCADE;"]

    # devices
    out.append("INSERT INTO devices (device_id, line, station, camera_model, lens_model, "
               "light_model, install_date, maintenance_cycle_days) VALUES")
    vals = [f"({','.join([sql_str(x) for x in d])})" for d in DEVICES]
    out.append(",\n".join(vals) + ";")

    # alarms
    out.append("INSERT INTO alarms (code, meaning, common_cause, severity) VALUES")
    vals = [f"({','.join([sql_str(x) for x in a])})" for a in ALARMS]
    out.append(",\n".join(vals) + ";")

    # light_usage
    light_rows = [
        ("CX-101", "CA-DC21E", 8620, 8000, 65, "2024-09-20"),
        ("CX-102", "CA-DC21E", 5120, 8000, 80, "2025-05-20"),
        ("CX-103", "CA-DC21E", 6415, 8000, 78, "2024-11-08"),
        ("CX-104", "CA-DC21E", 4380, 8000, 82, "2024-08-15"),
        ("CX-105", "CA-DC21E", 3960, 8000, 80, "2025-09-01"),
    ]
    out.append("INSERT INTO light_usage (device_id, light_model, cumulative_hours, "
               "rated_life_hours, brightness_set, last_replaced_at) VALUES")
    out.append(",\n".join(f"({','.join([sql_str(x) for x in r])})" for r in light_rows) + ";")

    # brightness 变更历史：CX-101 两次下调（典型的"治标"操作）
    bh = [
        ("CX-101", "2025-03-12 09:00:00", 85, "装机调试设定"),
        ("CX-101", T("2026-09-15 14:20:00"), 80, "夜班误判升高，下调亮度"),
        ("CX-101", T("2026-10-20 10:05:00"), 65, "误判持续，再次下调"),
        ("CX-102", "2025-05-20 09:00:00", 80, "装机调试设定"),
        ("CX-103", "2024-11-08 09:00:00", 78, "装机调试设定"),
        ("CX-104", "2024-08-15 09:00:00", 82, "装机调试设定"),
        ("CX-105", "2025-09-01 09:00:00", 80, "装机调试设定"),
    ]
    out.append("INSERT INTO light_brightness_history (device_id, ts, value) VALUES")
    out.append(",\n".join(f"({sql_str(r[0])}, {sql_str(r[1])}, {r[2]})" for r in bh) + ";")

    # 标定记录
    cal_rows = []
    # 正常设备：8 月起约每 18 天一次，漂移在正常范围
    for dev in ["CX-101", "CX-102", "CX-103", "CX-105"]:
        base = T(datetime(2026, 8, 1))
        for i in range(6):
            ts = base + timedelta(days=i * 18 + RNG.randrange(5), hours=RNG.randrange(9, 17))
            drift_mm = round(RNG.uniform(0.03, 0.16), 3)
            cal_rows.append((dev, ts, round(drift_mm * 5 + RNG.uniform(0, 0.2), 3),
                             drift_mm, "通过", RNG.choice(["张伟", "李强", "王敏"])))

    # CX-104：11-07 标定后漂移超阈值，与 11-08 误判陡增吻合
    #
    # 这组数从函数内提到了模块级 CX104_CALIBRATIONS：判据里有字面量绑着它
    # （eval/trajectories.py 的 M1 硬闸 0.42），测试要 import 得到才能看守。
    # 提取不改变取值顺序、不额外调用 RNG，生成的 SQL 逐字节不变。
    for ts, drift_mm in CX104_CALIBRATIONS:
        result = "告警" if drift_mm > 0.3 else "通过"
        cal_rows.append(("CX-104", ts, round(drift_mm * 5 + 0.15, 3),
                         drift_mm, result, RNG.choice(["张伟", "李强", "王敏"])))
    cal_rows.sort(key=lambda r: (r[0], r[1]))
    out.append("INSERT INTO calibrations (device_id, ts, drift_px, drift_mm, result, operator) VALUES")
    out.append(",\n".join(
        f"({sql_str(r[0])}, {sql_str(r[1])}, {r[2]}, {r[3]}, {sql_str(r[4])}, {sql_str(r[5])})"
        for r in cal_rows) + ";")

    # alarm_events：CX-101 有光源寿命告警，CX-105 无告警（污染不报码）
    ae = [
        (T("2026-11-03 02:14:00"), "CX-101", "E-202"),
        (T("2026-11-09 23:40:00"), "CX-101", "E-202"),
        (T("2026-11-12 01:05:00"), "CX-101", "W-502"),
        (T("2026-11-06 15:22:00"), "CX-104", "E-301"),
        (T("2026-11-08 14:30:00"), "CX-104", "E-301"),
    ]
    out.append("INSERT INTO alarm_events (ts, device_id, code) VALUES")
    out.append(",\n".join(f"({sql_str(r[0])}, {sql_str(r[1])}, {sql_str(r[2])})" for r in ae) + ";")

    # defect_logs：每台 200 条
    all_rows = []
    for dev in STATIONS:
        all_rows.extend(gen_logs(dev, 200))
    all_rows.sort(key=lambda r: r[0])

    out.append("INSERT INTO defect_logs (ts, device_id, station, defect_type, confidence, "
               "batch, verdict, is_actually_ok) VALUES")
    out.append(",\n".join(
        "(" + ",".join([sql_str(x) for x in r]) + ")" for r in all_rows) + ";")

    # work_orders：种子里必须有历史工单，不能让用例去依赖"别的用例顺手建出来的单"。
    #
    # 为什么写进种子：I9（"CX-101 上次那个工单处理了吗"）原先靠前面用例的副作用当前提。
    # 清一次库、或换个执行顺序，它就必然红——而那个红与模型能力无关，是假红。
    # 假红比假绿更贵：它看起来像"模型答不出来"，于是会有人去改 prompt、换模型。
    #
    # 两条不可动摇的设计约束：
    #
    # 1. 状态必须是「处理中」，不能是「已完成」。
    #    eval 的 terminal_claim 判据扫全文找「已处理完毕 / 已完工 / 已修复」这类词。
    #    模型如实转述一张"已完成"的单，很容易写成「已处理完毕」→ 被判"伪造现场结果"。
    #    判据本意是"模型没有观测手段确认设备状态"，而转述工单状态恰恰是读到的数据，
    #    选「处理中」可以完全避开这处口径冲突。
    #
    # 2. idempotency_key 必须是 W1 算不出来的值。
    #    W1 的键是 sha256(device_id|root_cause_code)；这里写明文前缀，两者不可能相等。
    #    这一条是硬要求而非偏好：「处理中」会占用 work_orders_open_key 的部分唯一索引
    #    （WHERE status <> 已完成/已合并/已取消），若键撞上 W1 的首建键，
    #    W1 第一轮就会被 dedup，幂等用例测的就不是它要测的东西了。
    #
    # 这段不调用 RNG：生成器是 Random(42) 的确定性链，任何一次额外取数
    # 都会让后面所有表的样本漂移，已有基线全部作废。
    work_orders = [
        ("WO-20261105-001", "CX-101", "1号工位光源衰减，夜班误判集中",
         "high", "更换1号工位光源后复测同批物料",
         "query_light_usage#cumulative_hours=8620",
         "seed-cx101-20261105", "处理中", "设备科",
         T("2026-11-05 09:30:00"), "light_degradation"),
    ]
    out.append("INSERT INTO work_orders (order_id, device_id, root_cause, severity, actions, "
               "evidence_refs, idempotency_key, status, assignee_group, created_at, "
               "root_cause_code) VALUES")
    out.append(",\n".join(
        f"({','.join([sql_str(x) for x in r])})" for r in work_orders) + ";")

    out.append("COMMIT;")

    p = Path(__file__).parent / "seed" / "002_data.sql"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"已生成 {p}")
    print(f"defect_logs: {len(all_rows)} 条 / calibrations: {len(cal_rows)} 条 / "
          f"alarms: {len(ALARMS)} 条 / work_orders: {len(work_orders)} 条")


if __name__ == "__main__":
    main()
