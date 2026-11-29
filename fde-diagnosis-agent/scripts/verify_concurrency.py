"""并发 + 持久化同库的验收（DOC-90）。

三组断言，全部可复现：

  接线   两个诊断接口都挂了会话闸（内省 FastAPI 依赖树，不靠读代码猜）
  真锁   同一 thread_id 两条独立连接，第二条抢不到；释放后可再抢；不同 thread 互不影响
  反证   把开关关掉（FDE_THREAD_LOCK=off）第二条也能抢到 → 证明 409 就是这把闸造成的
         再次反证：内省时把依赖摘掉，检查函数必须变红（否则断言本身是假闸）

另有静态检查：start.ps1 带 --limit-concurrency / $MaxConcurrency=12 / --timeout-graceful-shutdown。

用法：
  & venv\\Scripts\\python.exe -X utf8 scripts\\verify_concurrency.py
      快速版，约 1 s，需要 5432 在听；不进 pre_demo 也不慢。

  & venv\\Scripts\\python.exe -X utf8 scripts\\verify_concurrency.py --live http://127.0.0.1:8020
      再加两条：同 session 并发 → 一个 200 一个 409；换个 session 顺序跑 → 200。
      要跑一整轮诊断（26–122 s），所以单独跑，不进兜底。
"""

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_RESULTS = []


def check(name, ok, detail=""):
    _RESULTS.append((name, bool(ok), detail))
    tag = "OK  " if ok else "FAIL"
    line = f"[{tag}] {name}"
    if detail:
        line += f"  ({detail})"
    print(line)
    return ok


def has_guard(route) -> bool:
    """这条路由的依赖树里有没有会话闸（内省，不看源码文本）。"""
    dep = getattr(route, "dependant", None)
    if dep is None:
        return False
    return any(getattr(d.call, "is_thread_dependency", False) for d in dep.dependencies)


def main() -> int:
    import anyio  # noqa: F401  只是确认 FastAPI 栈在
    from app.web.server import app as web_app

    routes = {r.path: r for r in web_app.routes if getattr(r, "path", None)}

    # ---------- C1 接线 ----------
    for path in ("/api/diagnose", "/api/diagnose/stream"):
        route = routes.get(path)
        check(f"C1 {path} 挂了会话闸", route is not None and has_guard(route),
              "内省 dependant.dependencies")
    # 不该挂的别挂：只读接口加锁会让人看轨迹也要排队
    for path in ("/api/runs", "/api/runs/{run_id}", "/api/whoami"):
        route = routes.get(path)
        check(f"C2 {path} 不该挂会话闸", route is not None and not has_guard(route))

    # ---------- C3 反证：摘掉依赖后检查函数必须变红 ----------
    class _Stub:
        dependant = type("D", (), {"dependencies": []})()

    check("C3 反证：依赖被摘掉时 C1 的检查必须为假", has_guard(_Stub) is False,
          "否则 C1 是恒真断言")

    # ---------- C4 真锁 ----------
    from app.thread_lock import try_lock

    tid = f"verify-lock-{uuid.uuid4().hex[:8]}"
    a = try_lock(tid)
    check("C4 第一条连接抢到锁", a.ok, a.reason)
    b = try_lock(tid)
    check("C5 第二条连接抢不到（同一 thread_id）", not b.ok, b.reason)

    c_other = try_lock(f"verify-lock-other-{uuid.uuid4().hex[:8]}")
    check("C6 不同 thread_id 互不影响", c_other.ok, c_other.reason)
    c_other.release()

    a.release()
    c_again = try_lock(tid)
    check("C7 释放后可以再抢（不会留僵尸锁）", c_again.ok, c_again.reason)
    c_again.release()
    # 抢不到的那条没有连接可放，调 release 也只是防御性
    b.release()

    # 一次性会话 / 非法 id 不加锁：这两种情况本来就没有第二个人要防
    once = try_lock(None)
    check("C8 一次性会话（thread_id 为空）不加锁", once.ok and once.reason == "no-thread",
          once.reason)
    once.release()
    bad = try_lock("../etc/passwd")
    check("C9 非法 id 不加锁，交给路由回 400", bad.ok and bad.reason == "no-thread",
          bad.reason)
    bad.release()

    # ---------- C10 反证：闸可以被关掉 ----------
    old = os.environ.get("FDE_THREAD_LOCK")
    os.environ["FDE_THREAD_LOCK"] = "off"
    try:
        t1 = try_lock(tid)
        t2 = try_lock(tid)
        check("C10 反证：FDE_THREAD_LOCK=off 时两条都能抢到", t1.ok and t2.ok,
              "证明 409 确由这把闸产生，不是 auth/参数校验带出的")
        t1.release()
        t2.release()
    finally:
        if old is None:
            os.environ.pop("FDE_THREAD_LOCK", None)
        else:
            os.environ["FDE_THREAD_LOCK"] = old

    # ---------- C11 静态：start.ps1 ----------
    start = (ROOT / "scripts" / "start.ps1").read_text(encoding="utf-8")
    check("C11 start.ps1 带 --limit-concurrency", "--limit-concurrency" in start)
    check("C12 start.ps1 默认并发上限=12", "$MaxConcurrency = 12" in start)
    check("C13 start.ps1 带 --timeout-graceful-shutdown", "--timeout-graceful-shutdown" in start)

    # ---------- D 可选：真 HTTP 并发 ----------
    live = None
    for i, a_ in enumerate(sys.argv):
        if a_ == "--live" and i + 1 < len(sys.argv):
            live = sys.argv[i + 1].rstrip("/")
    if live:
        _live(live)

    ok = all(r[1] for r in _RESULTS)
    print()
    print("[ALL OK]" if ok else "[FAIL]")
    return 0 if ok else 1


def _live(base: str) -> None:
    import httpx

    sid = f"lk-{uuid.uuid4().hex[:8]}"
    msg = "CX-101 误判率有点高，你看看怎么回事"
    out = {}

    def fire(tag):
        try:
            r = httpx.post(f"{base}/api/diagnose", json={"msg": msg, "session_id": sid},
                           timeout=200.0)
            out[tag] = r.status_code
        except Exception as exc:  # 网络层错误也要落在断言里，不当成"通过"
            out[tag] = f"err:{type(exc).__name__}"

    gate = threading.Barrier(2)
    t0 = time.time()

    def worker(tag):
        gate.wait()
        fire(tag)

    ts = [threading.Thread(target=worker, args=(f"r{i}",)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    codes = sorted(str(v) for v in out.values())
    print(f"      live: {out}  用时 {time.time() - t0:.1f}s")
    check("D1 同 session 两条并发 → 恰好一条 409", "409" in codes and len(codes) == 2,
          f"实际 {out}")
    check("D2 并发里另一条正常出结果（200）", "200" in codes, f"实际 {out}")


if __name__ == "__main__":
    raise SystemExit(main())
