# -*- coding: utf-8 -*-
"""判据里「绑到种子」的字面量登记册。

为什么单独一个模块（2026-12-02，D-27）
    它原来住在 `eval/trajectories.py` 里，而那个文件在 `GRADER_FILES`（尺子轴）里。
    可这份登记册**一次都不参与 `judge()`**，只被 `tests/test_criterion_bindings.py`
    和 `scripts/check_criterion_bindings.py` 拿去对账。

    住在尺子轴的文件里，后果是闭环的：改一个时点 → `grader_hash` 变 →
    基线报告被判「尺子不同轴」→ 于是没人愿意动这个登记册，而它正是判据字面量
    唯一的来源账本。实测 `26ed54b0407d` → `65ecc66cb5cf`，判法一个字没改。

    按 `app/meta.py` 写下的分界线（「这个文件参与 judge() 的决策吗。参与 → 尺子；
    不参与 → 考卷」），它属于考卷，登记在 `FIXTURE_FILES`，算 `fixture_hash`。
    这是 2026-12-01 把 `eval/fixtures/*.json` 搬出 `GRADER_FILES` 的同一件事，
    当时漏了这一个模块。

登记在这里的东西会被逐个对账：
    · 值要在声明的来源里真的存在（时点表还要对得上时点）；
    · 登记的项必须真的被某条判据用着，**没人用就报「过期登记」**——
      断言失效不该靠人记得删。

失效条件：来源里换了值却没改这里，或改了判据却没删这里，测试都会红。

时点字段为什么不再写死
    种子时间轴随运行日平移（`seed_generate.T()`），「2026-11-07 08:30」每天都会变。
    写死它，种子每重生成一次这条登记就过期，而对账测试只会报「声明的时点在来源里
    不存在」——把「数据在动」误报成「判据坏了」。
    所以时点从种子自己算：值和时点必须同源，否则守的是两样东西。
"""

try:
    from data.seed_generate import CX104_CALIBRATIONS as _CX104_CALIBRATIONS
except ImportError:  # 以 eval/ 为工作目录直接运行时
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from data.seed_generate import CX104_CALIBRATIONS as _CX104_CALIBRATIONS

_AT_042 = next(ts for ts, d in _CX104_CALIBRATIONS if d == 0.42).strftime("%Y-%m-%d %H:%M")

CRITERION_LITERALS = {
    # 漂移量(mm)：CX-104 最近一次越线标定（0.42 mm）那天，故障画像的根因点
    "0.42": {"where": "data.seed_generate:CX104_CALIBRATIONS",
             "at": _AT_042},
    # 工位名：CX-101 光源衰减集中在 1 号工位
    # 2026-12-04（DOC-142）删除：H1/H4/M2 的判据改成只绑"工位"这个维度
    # （结构锚，由 expect_group_by 守），不再要求说出具体几号。
    # 判据不绑它，登记就该跟着删——留着的过期登记会在单测里报红。
    # 这一条删掉不损失判据强度：说"1号工位"或"该工位"都是答对了方向。
    # 问题批次：CX-102 的 BAD_BATCH
    "B20261105": {"where": "data.seed_generate:BAD_BATCH"},
    # 漂移量的**格式锚**（2026-12-04，DOC-142）：要求结论给出毫米级两位小数，
    # 不绑是哪一个值。它替代的是 M1 硬闸里 `["0.42"]` 的用法——
    # 值随数据换代就换人，形状不会换。
    #
    # `where="shape"` 的意思是"这条不查库"：形状没有"库里有没有"这回事，
    # 它的看守在 tests/test_criterion_bindings.py `_bare_numbers()`——
    # 正则里一旦夹带具体数字（`0\.42|0\.38`）就退回绑值，那条闸会红。
    # 失效条件：把 `\d{2}` 改成 `\d+` 就等于放弃"毫秒级精度"这个要求，
    # 但仍算格式锚（不绑值），不该被闸拦。
    "re:\\d+\\.\\d{2}(mm|毫米|px|像素)": {
        "where": "shape",
        "why": "漂移量形状：毫米/像素级两位小数即可，不绑具体值",
    },
}
