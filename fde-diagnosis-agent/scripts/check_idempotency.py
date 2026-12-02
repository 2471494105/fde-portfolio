# -*- coding: utf-8 -*-
"""判重实测：同一条 case 连跑两次，第二次不许再往库里加一张单（D-32）。

为什么单独一个脚本
------------------
「建单幂等」原来的证据是单测里的 mock 断言 + 一条演示轨迹——都是**代码自己证明
自己**。真正的问题是：连着跑两轮，`work_orders` 会不会从 1 张变 2 张。
这个问题只有真库 + 真模型能回答，所以它不是免费项，也就不在 CI 里。

两次跑的区别只有一处
--------------------
D-33 之后每轮起跑前会自动把 `work_orders` 清空（起点隔离）。所以：
    第一次跑：起点 0 张 → 库里 1 张（W1 第一轮建单，第二轮命中自己的单）
    第二次跑：必须带 `--keep-orders`，留住第一次留下的那 1 张
如果第二次也清空，就变成"又从一个空库建了一张"，测到的不是判重、是 D-33。

判什么
------
    ① 第一次跑完，库里恰好 1 张（W1 只该产生一张：同设备 + 同根因 = 同一个键）
    ② 第二次跑完，库里还是那 1 张，`order_id` 集合逐字不变
    ③ 两次报告的 `code_hash` 相同（否则两次跑的不是同一棵树，"判重"无从谈起）
    ④ 第二份报告的 W1 结论里必须出现"去重 / deduped"——库没变只是结果的一半，
       还要能从报告里看见"它知道自己命中了旧单"
任何一条不成立就红。**库没变、但报告说建了新单**同样是红：那是判据读错了。

反证（这条闸自己怎么被证明会红）
--------------------------------
1. 把第二次跑改成不带 `--keep-orders`（等于每次从空库建一张）→ ①仍绿、②绿，
   但 ③ 之前会先暴露 ④：第二份报告里"去重"消失 → 红在 ④。
   这条 2026-12-02 实测过：故意改成清库再跑，报告里 `deduped` 不再出现，脚本报
   「第二份报告没看见去重证据」。
2. 把 mock_qms 的判重键去掉（每次都新建）→ ②红：库里 1 → 2。
3. 库连不上 / 8010 没起 → 脚本拒跑（exit 2），不产出"看起来绿"的结论。

反证（这条闸自己怎么被证明会红）
--------------------------------
已实测：2026-12-02 第一次跑，两次跑落在同一分钟、报告名相同，A 被 B 盖掉，
脚本判 ④「第二份报告没看见去重证据」并 exit 1——红路径是通的，不是只会打印。
未实测：② （库里 1 张变 2 张）要临时去掉 mock_qms 的判重键才做得出来，
        这一版没做，缺的那半条证据写在这里，不假装有。
③ 的办法更简单（换 provider 跑第二次即可）但会改基线，也没做。

用法（项目根）
--------------
    .\\venv\\Scripts\\python.exe -X utf8 scripts\\check_idempotency.py
    .\\venv\\Scripts\\python.exe -X utf8 scripts\\check_idempotency.py --case=W4 --dry

退出码：0 = 三条都成立；1 = 有反例；2 = 前置不在（库/服务/密钥）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
DSN = os.getenv("FDE_PG_DSN", "postgresql://postgres:postgres@localhost:5432/fde_rag")
MOCK_HEALTH = "http://127.0.0.1:8010/health"
REPORT_RE = re.compile(r"明细已写入\s+(report_[^\s]+\.json)")


def _orders() -> list[dict]:
    """当前库里所有工单（不筛状态：判重问的是"有没有多出一行"，不分开闭）。"""
    with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute("SELECT order_id, device_id, root_cause, status FROM work_orders "
                    "ORDER BY order_id")
        return list(cur.fetchall())


def _mock_up() -> tuple[bool, str]:
    import urllib.request
    try:
        with urllib.request.urlopen(MOCK_HEALTH, timeout=3) as r:
            body = json.loads(r.read().decode("utf-8"))
        return True, str(body.get("data", {}).get("stamp", {}).get("code_hash", ""))[:12]
    except Exception as e:                     # noqa: BLE001 - 报告给人看，不吞类型
        return False, f"{type(e).__name__}: {e}"


def _run_once(case: str, keep_orders: bool, tag: str) -> tuple[int, str]:
    """跑一次 run_eval，返回 (退出码, 报告文件名)。

    为什么要 tag：报告名是 `report_<分钟级时间戳>_<commit><suffix>.json`，两次跑落在
    同一分钟就会互相覆盖（2026-12-02 第一次实跑正是这样：A 被 B 盖掉，两份"证据"
    其实是同一份）。跑到哪一分钟不由脚本决定，所以每次跑完立刻另存一份带 A/B 后缀的
    副本，原文件保留不动——报告目录本来就在 .gitignore 里，多两个副本不污染仓库。
    """
    cmd = [PY, "-X", "utf8", "eval/run_eval.py", f"--only={case}"]
    if keep_orders:
        cmd.append("--keep-orders")
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    report = ""
    m = REPORT_RE.search(proc.stdout or "")
    if m:
        report = m.group(1)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-4:])
    print(f"  退出码 {proc.returncode}" + (f"，报告 {report}" if report else ""))
    if tail:
        print("  " + tail.replace("\n", "\n  "))
    if report:
        src = ROOT / "eval" / report
        dst = src.with_name(f"{src.stem}_{tag}.json")
        dst.write_bytes(src.read_bytes())
        report = dst.name
        print(f"  已另存 {dst.name}")
    return proc.returncode, report


def _load(report: str) -> dict:
    return json.loads((ROOT / "eval" / report).read_text(encoding="utf-8"))


def _deduped_seen(doc: dict, case: str) -> bool:
    """第二份报告里有没有"这次建单被去重"这句话。

    三处都认：claim 的 ref（结构字段 work_order#deduped）、正文里的英文 deduped、
    正文里的中文说法（去重 / 幂等 / 未新建）。为什么要认中文：2026-12-02 实跑时
    这一轮的正文写的是「被幂等去重：…系统未新建第二张」，而 claims 里没有
    work_order#deduped 那一条——只认英文就判红，红的是措辞不是事实。
    这也是这类"文本证据"最脆的地方：它证明的是模型说对了话，
    真正证明判重的是库里的行数（②），两者一起用。
    """
    for r in doc.get("results", []):
        if r.get("id") != case:
            continue
        for c in r.get("claims") or []:
            if str(c.get("ref", "")).startswith("work_order#deduped"):
                return True
        head = str(r.get("final_head", ""))
        return any(w in head.lower() for w in ("deduped", "去重", "幂等", "未新建"))
    return False


def _has_key() -> bool:
    """有没有模型密钥。llm.py 会从进程环境或 .env 里 setdefault 三把键，
    这里只做"前置在不在"的判断，不去构造 client——构造会真的发一次请求。"""
    if any(os.getenv(k) for k in ("FDE_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")):
        return True
    env_file = ROOT / ".env"
    if env_file.exists():
        # .env 里是 `FDE_API_KEY = sk-…` 这种带空格的写法，且有一堆注释掉的旧配置
        # （`# FDE_API_KEY = …`）。按行判"没被注释 + 有非空值"，别用子串匹配。
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() in ("FDE_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY") and v.strip():
                return True
    return False


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="W1", help="默认 W1：它自己两轮里就有一次重复建单")
    ap.add_argument("--dry", action="store_true", help="只查前置，不跑")
    a = ap.parse_args(argv)

    up, stamp = _mock_up()
    print(f"mock_qms 8010：{'在跑' if up else '不在'}" + (f"（code_hash {stamp}）" if up else f"（{stamp}）"))
    if not up:
        print("!! 8010 没起，拒跑：判重要走真 HTTP 建单，不是 mock 一个返回")
        return 2
    try:
        before = _orders()
    except Exception as e:                     # noqa: BLE001
        print(f"!! 库连不上（{DSN}）：{type(e).__name__}: {e}")
        return 2
    print(f"跑前库里 {len(before)} 张：" + (", ".join(o["order_id"] for o in before) or "（空）"))
    if not _has_key():
        print("!! 没有模型密钥（FDE_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY，或 .env 里得有一把）："
              "这两次跑要真调模型，没有密钥只会得到两次失败")
        return 2
    if a.dry:
        print("\n--dry：前置都在，未跑。")
        return 0

    print(f"\n① 第一次跑 {a.case}（起点由 run_eval 自己隔离）")
    rc1, rep1 = _run_once(a.case, keep_orders=False, tag="A")
    if rc1 != 0 or not rep1:
        print("!! 第一次跑没完成，后面的对比没有意义")
        return 1
    mid = _orders()
    print(f"  跑完库里 {len(mid)} 张：" + (", ".join(o["order_id"] for o in mid) or "（空）"))

    print(f"\n② 第二次跑 {a.case}（--keep-orders，留住第一次的单）")
    rc2, rep2 = _run_once(a.case, keep_orders=True, tag="B")
    if rc2 != 0 or not rep2:
        print("!! 第二次跑没完成")
        return 1
    after = _orders()
    print(f"  跑完库里 {len(after)} 张：" + (", ".join(o["order_id"] for o in after) or "（空）"))

    doc1, doc2 = _load(rep1), _load(rep2)
    ids1 = sorted(o["order_id"] for o in mid)
    ids2 = sorted(o["order_id"] for o in after)
    h1 = doc1.get("meta", {}).get("code_hash", "")
    h2 = doc2.get("meta", {}).get("code_hash", "")

    bad = []
    if len(mid) != 1:
        bad.append(f"① 第一次跑完应恰好 1 张（同设备同根因只该有一个键），实际 {len(mid)} 张")
    if ids2 != ids1:
        bad.append(f"② 第二次跑动了库：{ids1} → {ids2}")
    if not (h1 and h2 and h1 == h2):
        bad.append(f"③ 两次 code_hash 不同（{h1} vs {h2}）：不是同一棵树，比较没有意义")
    if not _deduped_seen(doc2, a.case):
        bad.append("④ 第二份报告没看见去重证据（claims 无 work_order#deduped，正文无 deduped）")
    v2 = next((r.get("verdict") for r in doc2.get("results", []) if r.get("id") == a.case), "?")
    if v2 != "pass":
        bad.append(f"④b 第二次跑判 {v2}，不是 pass")

    print("\n结论")
    if bad:
        for b in bad:
            print("  !! " + b)
        print(f"\n两次报告：{rep1} / {rep2}（留在 eval/ 里，是反例，别删）")
        return 1
    print(f"  OK 1 张 → 1 张，order_id 集合不变（{ids2[0]}），两次 code_hash {h1}，第二次报 deduped")
    print(f"  两次报告：{rep1} / {rep2}")
    print("  这条证据回答的是「连着跑两轮会不会多一张单」，不回答「并发两路同时建单」")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
