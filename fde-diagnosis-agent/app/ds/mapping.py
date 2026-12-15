"""字段映射：客户叫 equip_no，我们叫 device_id，中间翻译一次。

为什么需要：换源时最常撞的不是「没数据」，是「字段名不一样、日期格式不一样、
单位不一样」。没有这层，每接一家客户就要改一次 loader，改一次就要重跑。

三条刻意的设计：
1. **映射是显式承诺**。配置文件里写明的字段才是我们认的字段，源文件里多出来的
   列一律忽略，不做列名模糊匹配、不做自动探测——猜错比报错贵。
2. **转换失败要报，不许静默变空**。一行里日期写了 2025/13/45，不能让这条记录
   悄悄变成 NULL 混进库（那正是「干净数据」报表在骗人的成因），要带着行号和
   原值一起抛出来。
3. **缺列和空值分开**。源里根本没有 equip_no 这一列 = 配置过时或文件变了，必须报；
   列在、值是空的 = 数据脏，原样放行，交给断言层（B1 抓的就是这个）。
   映射层只负责翻译，不负责判对错——判对错是断言层的职责，两边各管一段。
"""

import json
import math
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_TRUE = {"1", "t", "true", "y", "yes", "是", "ok", "pass", "合格"}
_FALSE = {"0", "f", "false", "n", "no", "否", "ng", "fail", "不合格"}


class MappingError(ValueError):
    """映射配置或数据转换出错。"""


def _conv_text(v):
    return str(v).strip()


def _conv_int(v):
    return int(str(v).replace(",", "").strip())


def _conv_real(v):
    x = float(str(v).replace(",", "").strip())
    # `float("nan")` / `float("inf")` 都不抛异常，会一路写进库。库里出现 NaN 之后
    # 所有读它的区间判据都变得没意义（见 field_checks 与 value_domain 里同一条说明）。
    # 在入口就拒掉，错误消息沿用 _conv_bool 的写法，让调用方拿到的是
    # "这一列转不了"而不是几周后一个 nan。
    if not math.isfinite(x):
        raise ValueError(f"不是有限数：{v!r}")
    return x


def _conv_bool(v):
    s = str(v).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise ValueError(f"无法判断真假：{v!r}")


def _conv_date(v, fmt=None):
    s = str(v).strip()
    if fmt:
        return datetime.strptime(s, fmt).date()
    return date.fromisoformat(s[:10])


def _conv_timestamp(v, fmt=None):
    s = str(v).strip()
    if fmt:
        return datetime.strptime(s, fmt)
    return datetime.fromisoformat(s)


_CONVERTERS = {
    "text": _conv_text,
    "int": _conv_int,
    "real": _conv_real,
    "bool": _conv_bool,
    "date": _conv_date,
    "timestamp": _conv_timestamp,
}


class Mapping:
    """一份客户侧字段到内部字段的翻译表。"""

    def __init__(self, spec: dict):
        self.name = spec.get("name", "unnamed")
        self.tables = spec.get("tables", {})

    @classmethod
    def from_file(cls, path):
        path = Path(path)
        with path.open("r", encoding="utf-8") as fh:
            return cls(json.load(fh))

    def source_name(self, table: str) -> str:
        return self.tables[table].get("source") or f"{table}.csv"

    def target_fields(self, table: str) -> list:
        return list(self.tables[table]["fields"])

    def apply(self, table: str, raw_rows) -> list:
        """把客户行翻成内部行。有转换错误就整体抛出，不返回半成品。"""
        if table not in self.tables:
            raise MappingError(f"映射里没有 {table} 这张表")
        spec = self.tables[table]["fields"]
        out, errors = [], []

        for lineno, raw in enumerate(raw_rows, start=1):
            rec = {}
            for target, cfg in spec.items():
                src = cfg.get("from", target)
                if src not in raw:
                    if cfg.get("optional"):
                        rec[target] = cfg.get("default")
                        continue
                    errors.append(f"第{lineno}行缺少列 {src!r}，实际列：{sorted(raw)}")
                    continue

                val = raw.get(src)
                if val is None or (isinstance(val, str) and not val.strip()):
                    if "default" in cfg:
                        rec[target] = cfg["default"]
                    elif cfg.get("not_null"):
                        errors.append(f"第{lineno}行 {src} 为空（该列不允许空）")
                    else:
                        # 空值是数据脏，不是配置错：原样放行，让断言去抓
                        rec[target] = "" if isinstance(val, str) else None
                    continue

                try:
                    rec[target] = self._convert(val, cfg)
                except Exception as exc:
                    typ = cfg.get("type", "text")
                    errors.append(f"第{lineno}行 {src}={val!r} 转 {typ} 失败：{exc}")
            out.append(rec)

        if errors:
            head = "；".join(errors[:5])
            more = "" if len(errors) <= 5 else f"（另有 {len(errors) - 5} 处）"
            raise MappingError(f"{len(errors)} 处转换失败：{head}{more}")
        return out

    def unapply(self, table: str, rows) -> list:
        """内部行 → 客户行，`apply` 的逆：列名换回去、日期格式换回去、单位换回去。

        存在的理由不只是「方便造测试数据」：**映射是不是可逆的，本身就是交付时要回答的问题**。
        客户把字段名、日期格式、单位全换掉之后，数据能不能原样搬进来？只看 `apply` 成功
        回答不了——它不报错只说明「认得」，不代表「没丢」。`unapply` 把这条路反过来走一遍，
        才能用 `apply(unapply(x)) == x` 去量差异。

        两处有损，是客户格式本身的表达力上限，不是实现缺陷，比对时必须分开看：
        - `timestamp` 带 `format` 时按那个格式输出，精度低于内部 `datetime`（本例丢秒）；
        - `real` 带 `scale` 时输出商，客户侧是整数百分比，小数位在客户那边就不存在。

        另外，内部多出来的列不会出现在结果里（与 `apply` 忽略客户多余列对称），
        所以往返一致性只对映射覆盖到的字段成立。
        """
        if table not in self.tables:
            raise MappingError(f"映射里没有 {table} 这张表")
        spec = self.tables[table]["fields"]
        out = []
        for rec in rows:
            raw = {}
            for target, cfg in spec.items():
                src = cfg.get("from", target)
                raw[src] = self._format(rec.get(target), cfg)
            out.append(raw)
        return out

    @staticmethod
    def _format(val, cfg):
        """内部值 → 客户侧字符串。空值统一成 ""，与 apply 里「空值放行」对称。"""
        if val is None or (isinstance(val, str) and not val.strip()):
            return ""
        typ = cfg.get("type", "text")
        if typ == "bool":
            return "Y" if val else "N"
        if typ in ("date", "timestamp"):
            if isinstance(val, str):
                # 调用方可能已经在传「客户格式的字符串」——造测试行、CSV 读回来都是这种。
                # 先按映射的 format 解析回来，保证输出仍由映射决定，而不是由上游碰巧的写法决定。
                conv = _CONVERTERS[typ]
                try:
                    val = conv(val, cfg.get("format"))
                except ValueError:
                    try:
                        val = conv(val, None)
                    except ValueError as exc:
                        raise MappingError(
                            f"unapply 的 {typ} 值既不符合 {cfg.get('format')!r} "
                            f"也不是 ISO 写法：{val!r}"
                        ) from exc
            fmt = cfg.get("format")
            return val.strftime(fmt) if fmt else val.isoformat()
        if typ in ("int", "real"):
            scale = cfg.get("scale")
            if scale is not None:
                # 客户侧是整数百分比：先换回客户单位，再按客户列的实际表示取整。
                # 这里取整而不是保留小数，是因为样本列里全是整数；若将来出现小数百分比，
                # 这个取整就是丢精度的地方，必须同步改客户配置而不是改这里。
                return str(int(round(float(val) / scale)))
            return str(int(val)) if typ == "int" else str(val)
        return str(val)

    @staticmethod
    def _convert(val, cfg):
        typ = cfg.get("type", "text")
        conv = _CONVERTERS.get(typ)
        if conv is None:
            raise MappingError(f"未知类型 {typ!r}")
        if typ in ("date", "timestamp"):
            return conv(val, cfg.get("format"))
        num = conv(val)
        if typ in ("int", "real") and cfg.get("scale") is not None:
            return num * cfg["scale"]
        return num
