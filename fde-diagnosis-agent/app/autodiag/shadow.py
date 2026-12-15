"""影子库：结构比对、来历、年龄。**唯一**知道 `FDE_SHADOW_DSN` 的模块。

为什么要影子库（DOC-153）
------------------------
回归模式读活库，读到的红有三种成因分不开：模型没答出、判据错了、
数据被人刚改坏。第三种会一路被记成 `model`——和「环境没起记成模型退化」
同一个错换了个方向。影子库把「数据」冻住，让这条线只剩前两种。

三条探针里这里管两条
--------------------
1. **结构漂移**：主库加表、影子库没有，回归会撞「表不存在」。
   这个错必须红在「库不同构」（exit 3 / verdict=env），不能红在「模型答错」。
2. **年龄**：影子库的价值是稳定，代价是过时。超期不拒跑，但要把
   「数据快照 N 小时前」标出来——不标就是在拿旧数据说现在。

第三条（控制组）不在这里：它要调 `sample` 落设备，属于 runner 那一层。

为什么 `_shadow_meta` 要排除在结构比对之外
------------------------------------------
那张表是影子库**自己**的来历（谁建的、什么时候同步的），主库没有，
也永远不会有。不排除的话，每次比对都会报「多一张表」，探针就废了。
排除是显式白名单，不是「以 `_` 开头的都跳过」——那种规则会静默放过真的漏表。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone

# 影子库的连接串。**只在 `.env` 里显式写全串**，不做「把 fde_client 换成
# fde_client_shadow」的字符串手术：换实例、换端口时那种推导会静默连错库，
# 而连错库的后果是「以为在隔离，其实在读生产」——比连不上坏得多。
SHADOW_ENV = "FDE_SHADOW_DSN"

# 影子库自带的来历表。存 `synced_at` 与 `source`（主库 DSN 的库名部分）。
META_TABLE = "_shadow_meta"

# 多久没同步就算过期。依据：巡检每 30 分钟一轮、巡检事件 24 小时窗口，
# 影子库隔一天不同步，里面的「活事件」就与现网对不上了。
# 失效条件：巡检频率或事件窗口改了，这个值要跟着改，不是独立常量。
SHADOW_MAX_AGE_H = 24

# 结构签名：每张表一行，列按 ordinal_position 排，
# 把「列名 + 类型 + 可空」拼起来做 md5。类型与可空都要进签名——
# 只比表名会漏掉「列改名」和「加了 NOT NULL」，那两种一样会让诊断读错。
SHAPE_SQL = """
SELECT c.table_name,
       md5(string_agg(
             c.column_name || ':' || c.data_type || ':' || c.is_nullable,
             ',' ORDER BY c.ordinal_position)) AS sig
  FROM information_schema.columns c
 WHERE c.table_schema = 'public'
   AND c.table_name <> %(meta)s
 GROUP BY c.table_name
 ORDER BY c.table_name
"""


@dataclass
class ShadowReport:
    """影子库这一轮能不能用。`ok=False` 时 `why` 是给人看的中文原因。"""

    ok: bool
    why: str = ""
    age_h: float | None = None
    stale: bool = False
    diff: list[str] = field(default_factory=list)

    @property
    def banner(self) -> str:
        """写进事件 detail 与标题的那半句话。没跑影子库时为空。"""
        if self.age_h is None:
            return ""
        return f"数据快照 {self.age_h:.0f} 小时前" + ("（已过期）" if self.stale else "")


def shadow_dsn(explicit: str | None = None) -> str:
    """影子库连接串。没配就是没配，不回退到主库——静默回退等于隔离没有。
    """
    return explicit or os.environ.get(SHADOW_ENV, "")


def shape(conn) -> dict[str, str]:
    """当前库 `public` 下每张表的结构签名。"""
    with conn.cursor() as cur:
        cur.execute(SHAPE_SQL, {"meta": META_TABLE})
        rows = cur.fetchall()
    out: dict[str, str] = {}
    for r in rows:
        name, sig = (r["table_name"], r["sig"]) if isinstance(r, dict) else (r[0], r[1])
        out[name] = sig
    return out


def diff_shape(main: dict[str, str], shadow: dict[str, str]) -> list[str]:
    """两份签名的差异，返回人话。空列表 = 同构。

    三种差异分开说，因为处理方式不同：少表是真漂移（影子库落后了），
    多表多半是上一轮实验残留（要清），改结构是列变了（最容易被误判成模型问题）。
    """
    out: list[str] = []
    for name in sorted(set(main) - set(shadow)):
        out.append(f"影子库缺表 {name}")
    for name in sorted(set(shadow) - set(main)):
        out.append(f"影子库多表 {name}（主库没有）")
    for name in sorted(set(main) & set(shadow)):
        if main[name] != shadow[name]:
            out.append(f"表 {name} 的列结构不同")
    return out


def read_meta(conn) -> dict:
    """读 `_shadow_meta`。表不存在返回空字典（不是错误：那是「从没同步过」）。"""
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT k, v FROM {META_TABLE}")  # noqa: S608 — 表名是模块常量
            rows = cur.fetchall()
    except Exception:  # noqa: BLE001 — 没有这张表就当作没同步过
        return {}
    out: dict = {}
    for r in rows:
        k, v = (r["k"], r["v"]) if isinstance(r, dict) else (r[0], r[1])
        out[k] = v
    return out


def age_hours(meta: dict, now: datetime | None = None) -> float | None:
    """距上次同步多少小时。不知道就返回 None（不知道就是不知道）。

    三种「不知道」分开：没有 `synced_at`、解析不了、**解析得出但没带时区**。
    第三种以前是当 UTC 算的，那是个会静默出错的假设：同步侧若写的是
    `datetime.now()`（本地时间），年龄会差 8 小时——影子库该报过期时
    显示 16 小时前、该是 1 小时时显示 9 小时前，而且**不报错**。
    一个探针算出错的数，比一个探针说「我不知道」坏得多。

    依据：PostgreSQL 的 `timestamptz` 存 UTC 瞬间、`timestamp` 存无时区墙上
    时间，两者混用是官方文档反复警告的坑；Python 的 naive `datetime` 同理，
    它不带偏移，任何「它大概是哪个时区」的判断都是猜。
    """
    raw = str(meta.get("synced_at") or "").strip()
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace(" ", "T", 1))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - when).total_seconds() / 3600.0)


def check(main_dsn: str, shadow_conn, now: datetime | None = None, *,
          main_conn=None, connect=None) -> ShadowReport:
    """三条探针里的前两条：同构 + 年龄。

    `main_dsn` 用来取主库结构；`shadow_conn` 是已经连好的影子库连接——
    调用方本来就要用它跑回归，这里不再开一条。
    """
    own = False
    try:
        if main_conn is None:
            if connect is None:
                import psycopg

                connect = psycopg.connect
            main_conn = connect(main_dsn)
            own = True
        diffs = diff_shape(shape(main_conn), shape(shadow_conn))
    except Exception as exc:  # noqa: BLE001 — 探不动就是探不动，归 env
        return ShadowReport(ok=False, why=f"结构比对失败：{type(exc).__name__}: {exc}")
    finally:
        if own and main_conn is not None:
            try:
                main_conn.close()
            except Exception:  # noqa: BLE001
                pass

    meta = read_meta(shadow_conn)
    age = age_hours(meta, now)

    if diffs:
        return ShadowReport(ok=False, why="影子库与主库不同构：" + "；".join(diffs[:5]),
                            age_h=age, stale=age is None or age >= SHADOW_MAX_AGE_H,
                            diff=diffs)
    if age is None:
        raw = str(meta.get("synced_at") or "").strip()
        if raw:
            # 有记录但没时区。这和「没有记录」是两件事：前者是同步脚本要改，
            # 后者是影子库根本没建过。混成一句会让人去重建影子库，白跑一遍。
            why = (f"影子库同步时间没带时区（{META_TABLE}.synced_at={raw!r}）："
                   "不知道时区就不猜年龄，同步脚本要写成带偏移的 ISO 串")
        else:
            why = f"影子库没有同步记录（缺 {META_TABLE}.synced_at）"
        return ShadowReport(ok=False, why=why, age_h=None)
    return ShadowReport(ok=True, age_h=age, stale=age >= SHADOW_MAX_AGE_H)
