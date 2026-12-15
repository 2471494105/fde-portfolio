"""把 `fde_client` 复制成影子库 `fde_client_shadow`，并记下「什么时候同步的」。

为什么不用 `CREATE DATABASE ... TEMPLATE`
----------------------------------------
PG 官方限制写得很死：用模板克隆时**模板库不许有其它会话连着**，
否则一开始就失败，而且成功前新连接也被挡在外面。演示时中控台、
巡检脚本随时连着主库——要求「跑之前先踢掉所有连接」是给人添一道必踩的坑。

`fde_client` 只有 13 MB / 15 表，`pg_dump | psql` 走的是普通连接，
不受模板限制，实测 < 2 s。**等库到 GB 级再换模板 + 维护窗口，现在不预付。**

为什么要 `--no-owner --no-privileges`
------------------------------------
影子库是给 autodiag 一个人读的，不需要复刻主库的角色与授权。
带上 owner 会要求同名角色存在，换机器就废。

同步记录写在影子库自己身上（`_shadow_meta`）
---------------------------------------------
`synced_at` 必须跟着影子库走，不能写在主库或某个文件里：
影子库被重建、被换成另一份，记录要跟着一起变。这也是「探针读到的东西
就在被测对象里」——和 Google 的 hermetic 是同一条道理。

用法：
    python -X utf8 scripts/shadow_init.py            # 建库（若不存在）并同步
    python -X utf8 scripts/shadow_init.py --check    # 只体检，不动库

退出码：0 成功 / 2 自身出错 / 3 环境不满足（找不到 pg_dump、连不上）。
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import argparse
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MAIN_DEFAULT = admin(db="fde_client")


def _load_dotenv(path: Path) -> None:
    """与 `scripts/autodiag.py` 同一份实现：补齐尚未存在的键，显式导出优先。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def find_bin(name: str) -> str:
    """找 pg_dump / psql。

    顺序：PATH → 注册在服务的那个 `bin` 目录 → 放弃。
    **不做「找个最近的 pg_dump」那种搜索**：版本不比服务端大就会报
    "server version mismatch"，与其猜，不如明确告诉人去装。
    """
    import shutil

    hit = shutil.which(name)
    if hit:
        return hit

    # 从 postgres 服务的 ImagePath 推同一个 bin 目录（本机是 E:\POSTGRESQL\bin）。
    # 读注册表而不是起一个 PowerShell 去查服务：同一个进程里就能拿到，
    # 少一层引号嵌套，也不会因为 `$_.Name` 在传参时被展开而静默查空。
    if os.name == "nt":
        try:
            import winreg

            root = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Services\postgresql-x64-18",
            )
            try:
                image, _ = winreg.QueryValueEx(root, "ImagePath")
            finally:
                root.Close()
            exe = str(image).strip().strip('"').split('"')[0].split(" -")[0].strip()
            cand = Path(exe).parent / f"{name}.exe"
            if cand.exists():
                return str(cand)
        except Exception:  # noqa: BLE001 — 找不到就是找不到，交给调用方报错
            pass
    return ""


def _db_name(dsn: str) -> str:
    from urllib.parse import urlparse

    return (urlparse(dsn).path or "/").lstrip("/")


def _ensure_database(shadow_dsn: str) -> str:
    """影子库不存在就建。返回空字符串表示就绪，否则返回原因。"""
    import psycopg

    target = _db_name(shadow_dsn)
    if not target:
        return "影子库 DSN 里没有库名"
    admin_dsn = shadow_dsn.replace(f"/{target}", "/postgres", 1)
    try:
        with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target,))
            if cur.fetchone():
                return ""
            # 库名来自 DSN，仍按标识符拼，不写字符串插值
            from psycopg import sql

            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target)))
    except Exception as exc:  # noqa: BLE001
        return f"建库失败：{type(exc).__name__}: {exc}"
    return ""


def _dump_and_load(pg_dump: str, psql: str, main_dsn: str, shadow_dsn: str) -> str:
    """dump 到临时文件再灌入。返回空字符串表示成功。"""
    env = dict(os.environ, PGCLIENTENCODING="UTF8")
    fd, tmp = tempfile.mkstemp(suffix=".sql")
    os.close(fd)
    try:
        dump = subprocess.run(
            [pg_dump, "--clean", "--if-exists", "--no-owner", "--no-privileges",
             "--no-acl", f"--dbname={main_dsn}", f"--file={tmp}"],
            capture_output=True, text=True, env=env, check=False,
        )
        if dump.returncode != 0:
            return f"pg_dump 失败（{dump.returncode}）：{(dump.stderr or '').strip()[:300]}"

        load = subprocess.run(
            [psql, "--quiet", "-v", "ON_ERROR_STOP=1", f"--dbname={shadow_dsn}", f"--file={tmp}"],
            capture_output=True, text=True, env=env, check=False,
        )
        if load.returncode != 0:
            return f"psql 灌入失败（{load.returncode}）：{(load.stderr or '').strip()[:300]}"
        return ""
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _stamp(shadow_dsn: str, main_dsn: str) -> str:
    """写同步记录。返回空字符串表示成功。"""
    import psycopg

    from app.autodiag.shadow import META_TABLE

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with psycopg.connect(shadow_dsn, autocommit=True) as conn, conn.cursor() as cur:
            # 表名是模块常量（白名单），不是用户输入
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS {META_TABLE} "
                "(k text PRIMARY KEY, v text NOT NULL)"  # noqa: S608
            )
            for k, v in (("synced_at", now), ("source_db", _db_name(main_dsn)),
                         ("source_dsn_hint", _dsn_hint(main_dsn))):
                cur.execute(
                    f"INSERT INTO {META_TABLE} (k, v) VALUES (%s, %s) "  # noqa: S608
                    "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
                    (k, v),
                )
    except Exception as exc:  # noqa: BLE001
        return f"写同步记录失败：{type(exc).__name__}: {exc}"
    return ""


def _dsn_hint(dsn: str) -> str:
    """去掉密码的连接串，只用来让人看出「这份影子是谁的影子」。"""
    import re

    return re.sub(r"://[^:/@]+:[^@]*@", "://<user>:<pw>@", dsn)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="建/同步影子库 fde_client_shadow")
    ap.add_argument("--check", action="store_true", help="只体检，不动库")
    ap.add_argument("--main-dsn", default="", help="覆盖 FDE_CLIENT_DSN")
    ap.add_argument("--shadow-dsn", default="", help="覆盖 FDE_SHADOW_DSN")
    a = ap.parse_args(argv)

    _load_dotenv(ROOT / ".env")

    from app.autodiag import shadow

    main_dsn = a.main_dsn or os.environ.get("FDE_CLIENT_DSN") or MAIN_DEFAULT
    shadow_dsn = shadow.shadow_dsn(a.shadow_dsn or None)
    if not shadow_dsn:
        print(f"没配 {shadow.SHADOW_ENV}。影子库的连接串必须显式写在 .env 里——"
              "不做「把库名换成 _shadow」的推导，那种推导换实例时会静默连错库。",
              file=sys.stderr)
        return 3
    if _db_name(shadow_dsn) == _db_name(main_dsn):
        print(f"{shadow.SHADOW_ENV} 与主库是同一个库，拒绝执行（那等于没有隔离）。",
              file=sys.stderr)
        return 3

    print(f"主库  ：{_dsn_hint(main_dsn)}")
    print(f"影子库：{_dsn_hint(shadow_dsn)}")

    if not a.check:
        pg_dump, psql = find_bin("pg_dump"), find_bin("psql")
        if not pg_dump or not psql:
            print("找不到 pg_dump / psql。装 PostgreSQL 客户端后重试；"
                  "本机 PostgreSQL 服务在跑但 bin 不在 PATH 上。", file=sys.stderr)
            return 3
        why = _ensure_database(shadow_dsn)
        if why:
            print(why, file=sys.stderr)
            return 3
        why = _dump_and_load(pg_dump, psql, main_dsn, shadow_dsn)
        if why:
            print(why, file=sys.stderr)
            return 2
        why = _stamp(shadow_dsn, main_dsn)
        if why:
            print(why, file=sys.stderr)
            return 2

    import psycopg
    from psycopg.rows import dict_row

    try:
        with psycopg.connect(shadow_dsn, row_factory=dict_row) as sc:
            rep = shadow.check(main_dsn, sc)
    except Exception as exc:  # noqa: BLE001
        print(f"连影子库失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3

    if rep.age_h is not None:
        print(f"同步于 {rep.age_h:.1f} 小时前" + ("（已过期）" if rep.stale else ""))
    if not rep.ok:
        print(f"不一致：{rep.why}", file=sys.stderr)
        return 2
    print("结构一致。影子库可用。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
