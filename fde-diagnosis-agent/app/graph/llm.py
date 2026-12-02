"""LLM 适配层：三种 provider，靠环境变量切换，不靠改代码。

- deepseek  ：官方端点（默认）
- ollama    ：本地 Ollama，零成本兜底，断网可演示
- openai    ：任意 OpenAI 兼容端点（中转站/自建网关），必须配 FDE_BASE_URL

配置（写在项目根 .env，_load_env 会读进 os.environ）：
    FDE_PROVIDER=openai
    FDE_BASE_URL=https://minekuai.cn/v1
    FDE_MODEL=deepseek-v4.1-flash-1017
    FDE_API_KEY=sk-xxx          # 没写则回落到 DEEPSEEK_API_KEY

为什么默认官方 API 而不是本地（2026-11-16 同 case 实测）：
- 语义正确率 95.8% vs 25%，本地在取证维度上系统性不全（缺 station / 缺 day / 不建单）
- 本地并不省 token：同一条 H3，DeepSeek 21853（7 步走完），本地 9739（2 步停手）。
  本地"省下"的 55% 是没干完的活。
- 耗时 4.1s vs 35.6s（6GB 显存装不下 7b，必走 CPU）

换本地必须的前置：Ollama 要能吃下 3000+ token 的 prompt（单条 plan 已 2146）。
Ollama 默认上下文 2050，超长 prompt 静默截断且不报错——
需设用户级 OLLAMA_CONTEXT_LENGTH=8192 后重启 Ollama，实测可吃到 6629。

任何新 provider 接入前，先跑 scripts/probe_provider.py 证明它真的返回 tool_calls：
中转站常把 tool_calls 降级成普通文本，那样图里所有分支都失效。
"""

import os
import threading
from pathlib import Path

from openai import OpenAI

_ROOT = Path(__file__).resolve().parents[2]


def _load_env():
    for path in (_ROOT / ".env", _ROOT / "w0" / ".env"):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


_load_env()

PROVIDER = os.environ.get("FDE_PROVIDER", "deepseek").strip().lower()

# 各 provider 的默认模型；FDE_MODEL 覆盖一切
_DEFAULTS = {
    "ollama": "qwen2.5:7b",
    "deepseek": "deepseek-flash",
    "openai": "deepseek-v4.1-flash-1017",
}
MODEL = os.environ.get("FDE_MODEL") or _DEFAULTS.get(PROVIDER, "deepseek-flash")

BASE_URL = os.environ.get("FDE_BASE_URL", "").strip()
if not BASE_URL and PROVIDER == "deepseek":
    BASE_URL = "https://api.deepseek.com"

# 本地上下文的硬上限。Ollama 超长 prompt 是静默截断（不报错），
# 所以这个数必须和 nodes.py 的 MAX_CTX_TURNS 一起算，不能各写各的。
LOCAL_NUM_CTX = int(os.environ.get("FDE_NUM_CTX", "4096"))

# 单次调用超时。必须集中成一个变量：nodes.py 里曾各自硬编码 20s/30s，
# 换了中转站之后实测单次调用会出现 54.7s（同参同 prompt，18 倍波动），
# 那些硬编码会绕开 client 的 timeout，表现为"意图偶尔判错/知识分支答不出"，
# 而且不报错、只在结果上体现，极难排查。
CALL_TIMEOUT = int(os.environ.get("FDE_TIMEOUT", "180" if PROVIDER == "ollama" else "120"))

# 思考模式开关。**必须是显式的**，因为默认值变了：
#   - 遗留别名 deepseek-chat 指向 V4-Flash 的「非思考」模式；
#   - 新模型名 deepseek-flash 默认是「开启思考」。
# 实测同一句"3加4等于多少"（2026-12-01，官方端点）：
#   deepseek-chat          → 命中 deepseek-flash，无 reasoning，输出 1 token
#   deepseek-flash（默认）  → 命中 deepseek-flash，有 60 字 reasoning，输出 21 token
# 也就是说，只把模型名改过来、不显式关思考，等于把整条链路从非思考换成思考——
# 延迟和输出费用一起涨，而 27 条基线的 CALL_TIMEOUT / 步数口径全是按非思考定的。
# 要试思考模式就设 FDE_THINKING=enabled，别靠"没写"来得到它。
THINKING = os.environ.get("FDE_THINKING", "disabled").strip().lower()

_THINKING_VALUES = {
    "disabled": "disabled", "off": "disabled", "0": "disabled", "false": "disabled",
    "enabled": "enabled", "on": "enabled", "1": "enabled", "true": "enabled",
}


def chat_kwargs() -> dict:
    """每次 chat.completions.create 都要展开的 provider 级参数。

    只对 deepseek 官方端点注入：ollama 的 /v1 和中转站多半不认识 thinking 字段，
    传了可能直接 400。返回值也可能是空字典，所以调用点写 **chat_kwargs() 即可。
    """
    if PROVIDER != "deepseek":
        return {}
    mode = _THINKING_VALUES.get(THINKING)
    if mode is None:
        return {}
    return {"extra_body": {"thinking": {"type": mode}}}

_client = None

# ---------------- token 用量记账（D-31，2026-12-02） ----------------
#
# 为什么记在适配层，而不是各调用点：
#   `nodes.py` 有三处 `chat.completions.create`（意图判断 370 / 主循环 687 /
#   另一处 1359）。计数写在调用点，漏一处就少一块数字；而且**漏了不报错**——
#   报告只是某项偏小，读报告的人无从发现。适配层是唯一必经之地。
#
# 为什么不让调用方自己读 `resp.usage`：
#   调用方拿到 resp 只关心 choices，没有一处会顺手读 usage；这不是纪律问题，
#   是一个人只会写自己需要的东西。探针挂在 create 上，谁都绕不过。
#
# 不上 OpenTelemetry：这一层要回答的是"这一轮花了多少 token、哪类任务更贵"，
# 不是链路追踪。真需要跨进程汇总时再说，不要为一句统计引入一个 SDK。
_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens",
               "cached_prompt_tokens", "reasoning_tokens")

_lock = threading.Lock()
_usage = dict({k: 0 for k in _USAGE_KEYS}, calls=0)


def reset_usage():
    """把本轮计数清零。评测每条用例前后各调一次，才能算"这条花了多少"。"""
    with _lock:
        for k in _USAGE_KEYS:
            _usage[k] = 0
        _usage["calls"] = 0


def usage_snapshot():
    """当前累计用量（拷贝，不许外部直接改内部字典）。"""
    with _lock:
        return dict(_usage)


def _int_or_zero(v):
    return v if isinstance(v, int) else 0


def _record_usage(resp):
    """把一次响应的 usage 累进全局计数。

    三处"取不到"都按 0 记，**不按 0 当成"没花 token"**——两者的区别由 `calls`
    承担：`calls` 永远 +1，所以"调了 5 次但 token 是 0"在报告里是看得出来的
    （calls=5 而 total=0），不会被当成"这一轮没花钱"。
    取不到的原因有三类：provider 不返回 usage、流式响应（stream=True 时这里拿到
    的是 Stream 对象不是一个响应）、以及中转站把 usage 字段剥了。
    """
    u = getattr(resp, "usage", None)
    pid = getattr(u, "prompt_tokens_details", None)
    cid = getattr(u, "completion_tokens_details", None)
    vals = {
        "prompt_tokens": _int_or_zero(getattr(u, "prompt_tokens", None)),
        "completion_tokens": _int_or_zero(getattr(u, "completion_tokens", None)),
        "total_tokens": _int_or_zero(getattr(u, "total_tokens", None)),
        "cached_prompt_tokens": _int_or_zero(getattr(pid, "cached_tokens", None)),
        "reasoning_tokens": _int_or_zero(getattr(cid, "reasoning_tokens", None)),
    }
    # total 缺失时用两项之和补：DeepSeek 官方端点一直给 total，中转站常只给前两项。
    if not vals["total_tokens"]:
        vals["total_tokens"] = vals["prompt_tokens"] + vals["completion_tokens"]
    with _lock:
        _usage["calls"] += 1
        for k, v in vals.items():
            _usage[k] += v


def attach_usage_probe(client):
    """把 `client.chat.completions.create` 包一层，返回**同一个** client 对象。

    幂等：`get_client()` 是懒加载单例，但测试会拿新 client 反复调本函数。
    不改类型、不换对象：`nodes.py` 把返回值标注成 `OpenAI`，换成代理类会让
    类型标注变成谎话，也会让任何 `isinstance` 判断在别处失效。
    """
    comps = client.chat.completions
    if getattr(comps, "_usage_probe", False):
        return client
    orig = comps.create

    def create(*args, **kwargs):
        resp = orig(*args, **kwargs)
        # 流式：resp 是 Stream，没有 usage，`_record_usage` 会按"取不到"处理。
        _record_usage(resp)
        return resp

    comps.create = create
    comps._usage_probe = True
    return client



def get_client() -> OpenAI:
    """OpenAI 兼容客户端。

    本地也走 OpenAI 兼容端点（Ollama 的 /v1），这样图里的 messages / tool_calls
    结构和 API 完全一致，切 provider 不用改调用方。
    """
    global _client
    if _client is None:
        if PROVIDER == "ollama":
            base = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
            if not base.startswith("http"):
                base = "http://" + base
            # 6GB 显存装不下 7b，会走 CPU，单次可能十几秒；超时给宽一点。
            # SDK 语义校准（2026-11-29）：max_retries=1 是「最多 2 次尝试」（首次 + 1 次重试），
            # 不是「总共 1 次」。所以最坏耗时是 2 × CALL_TIMEOUT(180) = 360 s。
            _client = OpenAI(api_key="ollama", base_url=f"{base}/v1",
                             timeout=CALL_TIMEOUT, max_retries=1)
        else:
            api_key = os.environ.get("FDE_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")
            if not api_key:
                raise RuntimeError("缺少 key：设置 FDE_API_KEY（项目根 .env 或 w0/.env）")
            if not BASE_URL:
                raise RuntimeError("FDE_PROVIDER=openai 时必须设置 FDE_BASE_URL，例如 https://xxx/v1")
            # 中转站质量不稳定，多给一次重试比直接抛错有用。
            # SDK 语义校准（2026-11-29）：max_retries=2 是「最多 3 次尝试」（首次 + 2 次重试）。
            # 这句注释原来写的是「失败时重试一次」，与数字不符——一处措辞错误会让
            # 面试里把最坏耗时算成 240 s，实际是 3 × CALL_TIMEOUT(120) = 360 s。
            # 360 s 这个上界正是 start.ps1 里 --limit-concurrency 12 的依据：
            # 12 个并发 × 360 s 是单 worker 最坏的线程占用时长，不设闸就是等它自己耗尽。
            _client = OpenAI(api_key=api_key, base_url=BASE_URL,
                             timeout=CALL_TIMEOUT, max_retries=2)
        attach_usage_probe(_client)
    return _client
