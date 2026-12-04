"""消费面口径投影：源端口径（MES 台账写法）→ 我方对外的叫法。

它不是什么
----------
不是 T20 否决的那种「别名表」。别名表干的是**推断**：拿「2号工位」去猜它
等于字典里的「产线A-01」，推错了也看不出来，而且会拿推出来的结果去改事实。
投影干的是**改写**：`产线A-01 → 1号工位` 是一对一声明的，可逆、可枚举、
缺项立刻抛错。前者制造事实，后者只换称呼。

为什么不能硬编码在脚本里
------------------------
第一版写在 `align_client_mes.py` 里（`QMS_LINE` / `QMS_STATION`）。问题不是
硬编码本身，是**只有一处**：`devices` 按它写过一次，`facts` 的同步脚本不知道
它存在，于是同一个「我方叫法」有两个定义点——改一处，另一边静默不变。
登记成一份 JSON 之后，谁要投影都必须读它；读不到就抛，不给默认值
（同 `CheckNotConfigured` 的口径：缺词表必须抛，不能假设「空表 = 全都不用」）。
"""

import json


class DisplayProjectionError(ValueError):
    """投影表里没有这个值。不回落原值——回落等于让未登记的叫法静默通过。"""


class DisplayProjection:
    def __init__(self, spec: dict):
        self.columns = {str(k): {str(a): b for a, b in (v or {}).items()}
                        for k, v in (spec.get("columns") or {}).items()}

    @classmethod
    def from_file(cls, path):
        with open(path, "r", encoding="utf-8") as fh:
            return cls(json.load(fh))

    def project(self, rows):
        """逐行套投影。只改 `columns` 里登记过的列，其余列原样带过。"""
        out = []
        for i, row in enumerate(rows, start=1):
            rec = dict(row)
            for col, table in self.columns.items():
                if col not in rec:
                    continue
                v = rec.get(col)
                if v is None:
                    continue
                key = str(v)
                if key not in table:
                    raise DisplayProjectionError(
                        f"第{i}行 {col}={v!r} 没在投影表里（已登记：{sorted(table)}）"
                    )
                rec[col] = table[key]
            out.append(rec)
        return out

    def unproject(self, rows):
        """逆投影：我方叫法 → 源端口径。用来校验「消费面是否真由中间层派生」。"""
        reverse = {c: {b: a for a, b in t.items()} for c, t in self.columns.items()}
        out = []
        for i, row in enumerate(rows, start=1):
            rec = dict(row)
            for col, table in reverse.items():
                if col not in rec:
                    continue
                v = rec.get(col)
                if v is None:
                    continue
                key = str(v)
                if key not in table:
                    raise DisplayProjectionError(
                        f"第{i}行 {col}={v!r} 不在投影表的像里（已登记：{sorted(table)}）"
                    )
                rec[col] = table[key]
            out.append(rec)
        return out
