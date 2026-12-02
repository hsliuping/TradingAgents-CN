# TradingAgents/graph/trading_graph.py

import os
from pathlib import Path
import json
from datetime import date
from typing import Dict, Any, Tuple, List, Optional
import time
import threading

from langchain_openai import ChatOpenAI
from langchain_anthropic import ChatAnthropic
from langchain_google_genai import ChatGoogleGenerativeAI
from tradingagents.llm_adapters import ChatDashScopeOpenAI, ChatGoogleOpenAI

from langgraph.prebuilt import ToolNode

from tradingagents.agents import *
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.core.engine.memory_provider import MemoryProvider

# 导入统一日志系统
from tradingagents.utils.logging_init import get_logger

# 导入日志模块
from tradingagents.utils.logging_manager import get_logger
logger = get_logger('agents')
from tradingagents.agents.utils.agent_states import (
    AgentState,
    InvestDebateState,
    RiskDebateState,
)
from tradingagents.dataflows.interface import set_config

from .conditional_logic import ConditionalLogic
from .setup import GraphSetup
from .propagation import Propagator
from .reflection import Reflector
from .signal_processing import SignalProcessor
from app.utils.api_key_utils import truncate_api_key
from app.core.jdyun import get_llm_max_retries, is_jdyun_mode

# ============================================================================
# 京东云 / X6.AI 等按 IP 限流网关的 LLM 分厂家限速（保并行、不撞 429、互不干扰）
#
# 核心思路：限制"发送速率"而不是"并发数"，且各厂家独立配置——
#   1. 发送节奏控制：每厂家独立按最小间隔放行请求，稳态速率 ≤ 各自上限
#      （X6.AI 按 IP 约 120 次/分钟，默认 100 留余量；京东云网关宽松，默认 300）
#   2. 在途并发上限：每厂家独立的在途并发信号量，防慢请求（推理模型 10-30s）堆积
#   3. 429 安全网：每厂家独立冷却 + 指数退避重试（稳态速率内不应触发）
# 厂家之间完全隔离：x6 撞限流冷却不会拖慢 jdyun，反之亦然。
# 限速值优先级：厂家配置界面（llm_providers.rate_limit_per_minute，推荐）>
#              环境变量兜底 > 0（不限速，默认）。
# 环境变量（次/分钟，0=不限速）：
#   LLM_RATE_LIMIT_X6_PER_MINUTE / LLM_RATE_LIMIT_JDYUN_PER_MINUTE（默认 0）
#   LLM_RATE_LIMIT_DEFAULT_PER_MINUTE（默认 0）
#   LLM_MAX_CONCURRENT_REQUESTS（默认 8，每厂家独立生效）
# ============================================================================
def _env_rate(name: str, default: str) -> int:
    """读取厂家限速环境变量（容错：空值/非法值回退默认）"""
    raw = os.getenv(name, default) or default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(default)


_PROVIDER_RATE_LIMITS = {
    "x6": _env_rate("LLM_RATE_LIMIT_X6_PER_MINUTE", "0"),
    "jdyun": _env_rate("LLM_RATE_LIMIT_JDYUN_PER_MINUTE", "0"),
}
_LLM_DEFAULT_RATE_PER_MINUTE = _env_rate("LLM_RATE_LIMIT_DEFAULT_PER_MINUTE", "0")
_LLM_MAX_CONCURRENT_REQUESTS = max(1, _env_rate("LLM_MAX_CONCURRENT_REQUESTS", "8"))
_LLM_RETRY_DELAYS = [3, 6, 12]

# 429 冷却间隔（秒）：连续限流时逐次翻倍，15s 起步、2 分钟封顶
_LLM_COOLDOWN_DELAYS = [15, 30, 60, 120]


def _resolve_provider_rate_limit(provider: str) -> int:
    """解析厂家限速（次/分钟）。

    优先级：厂家配置界面（llm_providers.rate_limit_per_minute）>
            环境变量兜底 > 0（不限速，默认）。
    DB 中厂家已存在且值为 0/未填 → 视为用户明确选择不限速，不再看环境变量。
    """
    key = str(provider or "").strip().lower()
    try:
        from tradingagents.config.database_manager import (
            get_mongodb_client,
            get_database_manager,
        )

        client = get_mongodb_client()
        if client is not None:
            db_name = "tradingagents"
            try:
                db_name = get_database_manager().mongodb_config.get("database", "tradingagents")
            except Exception:
                pass
            doc = client[db_name]["llm_providers"].find_one(
                {"name": key}, {"rate_limit_per_minute": 1, "_id": 0}
            )
            if doc is not None:
                return max(0, int(doc.get("rate_limit_per_minute") or 0))
    except Exception as e:
        logger.debug(f"🔒 [限流保护] 读取厂家 {key} 限速配置失败，回退环境变量: {e}")
    return _PROVIDER_RATE_LIMITS.get(key, _LLM_DEFAULT_RATE_PER_MINUTE)


class _ProviderRateLimiter:
    """单厂家的 LLM 限速器：发送节奏 + 在途并发 + 429 冷却（互不干扰）。

    实例按厂家名全局唯一（见 _get_provider_limiter），线程安全。
    """

    def __init__(self, name: str, max_per_minute: int, max_concurrent: int):
        self.name = name
        self.max_per_minute = max_per_minute
        self.min_interval = 60.0 / max_per_minute if max_per_minute > 0 else 0.0
        # 发送节奏状态（time.monotonic 基准）
        self.pacing_lock = threading.Lock()
        self.next_send_time = 0.0
        # 在途并发上限
        self.concurrency_sem = threading.BoundedSemaphore(max_concurrent)
        # 429 冷却状态（time.time() 基准）
        self.cooldown_lock = threading.Lock()
        self.cooldown_until = 0.0
        self.consecutive_cooldowns = 0

    def wait_cooldown(self) -> None:
        """等待本厂家冷却结束（调用前检查）"""
        with self.cooldown_lock:
            until = self.cooldown_until
            if until <= time.time():
                self.consecutive_cooldowns = 0
                return
        remaining = until - time.time()
        logger.info(f"🧊 [LLM限流] {self.name} 冷却中，等待 {remaining:.0f}s 后放行...")
        time.sleep(remaining)

    def trigger_cooldown(self, retry_after: float | None = None) -> None:
        """429 后触发本厂家的全局冷却：期间该厂家所有 LLM 调用暂停"""
        with self.cooldown_lock:
            self.consecutive_cooldowns += 1
            idx = min(self.consecutive_cooldowns - 1, len(_LLM_COOLDOWN_DELAYS) - 1)
            delay = _LLM_COOLDOWN_DELAYS[idx]
            if retry_after and retry_after > 0:
                delay = max(delay, retry_after)
            now = time.time()
            # 连续限流：冷却叠加，避免冷却期满后又立刻打满
            self.cooldown_until = max(now + delay, self.cooldown_until + delay / 2)
        logger.warning(
            f"⏸️ [LLM限流] {self.name} 检测到 429，冷却 "
            f"{delay:.0f}s（连续限流第 {self.consecutive_cooldowns} 次）"
        )

    def acquire_send_slot(self) -> None:
        """按本厂家发送间隔放行一个请求（平滑限速，不限制在途并发）。

        冷却期内不放行，避免冷却期满瞬间突发打限流。
        """
        if self.min_interval <= 0:
            self.wait_cooldown()
            return
        while True:
            self.wait_cooldown()
            with self.pacing_lock:
                now = time.monotonic()
                if now >= self.next_send_time:
                    self.next_send_time = now + self.min_interval
                    return
                wait = self.next_send_time - now
            time.sleep(min(wait, 1.0))


# 厂家限速器注册表（按厂家名全局唯一）
_provider_limiters = {}
_provider_limiters_lock = threading.Lock()


def _get_provider_limiter(provider: str) -> _ProviderRateLimiter:
    """获取（或创建）厂家限速器实例，限速值厂家配置（DB）优先"""
    key = str(provider or "").strip().lower()
    rate = _resolve_provider_rate_limit(key)
    with _provider_limiters_lock:
        limiter = _provider_limiters.get(key)
        if limiter is None:
            limiter = _ProviderRateLimiter(key, rate, _LLM_MAX_CONCURRENT_REQUESTS)
            _provider_limiters[key] = limiter
            logger.info(
                f"🔒 [限流保护] 厂家 {key} 限速器就绪："
                f"{'不限速' if rate <= 0 else f'≤{rate} 次/分钟'}、在途≤{_LLM_MAX_CONCURRENT_REQUESTS}"
            )
        elif limiter.max_per_minute != rate:
            # 厂家配置已修改（配置界面调整限速），热更新节奏参数
            limiter.max_per_minute = rate
            limiter.min_interval = 60.0 / rate if rate > 0 else 0.0
            logger.info(
                f"🔒 [限流保护] 厂家 {key} 限速调整为："
                f"{'不限速' if rate <= 0 else f'≤{rate} 次/分钟'}"
            )
        return limiter


def _is_rate_limit_error(exc: Exception) -> bool:
    """判断是否为 429 限流错误"""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status == 429:
        return True
    msg = str(exc).lower()
    return "429" in msg or "rate limit" in msg or "too many requests" in msg


def _extract_retry_after(exc: Exception) -> float | None:
    """从 Retry-After 响应头/响应体中提取冷却秒数"""
    for holder in (getattr(exc, "response", None), exc):
        headers = getattr(holder, "headers", None)
        if headers and headers.get("retry-after"):
            try:
                return float(str(headers.get("retry-after")).strip())
            except (TypeError, ValueError):
                pass
        body = getattr(holder, "body", None) or getattr(holder, "text", None)
        if body and isinstance(body, str) and "retry-after" in body.lower():
            import re

            m = re.search(r"retry-after[\s:\"]*(\d+)", body, re.IGNORECASE)
            if m:
                return float(m.group(1))
    return None


def _guarded_llm_invoke(limiter, _invoke_callable, messages, *args, **kwargs):
    """带厂家限速保护的 LLM 调用（保并行，分厂家隔离）。

    流程：冷却等待 → 发送节奏放行 → 在途并发许可 → 调用。
    遇 429 触发本厂家冷却并退避重试（安全网，稳态速率内不应触发）。
    """
    last_error = None
    for attempt in range(1 + len(_LLM_RETRY_DELAYS)):
        limiter.wait_cooldown()
        limiter.acquire_send_slot()
        if not limiter.concurrency_sem.acquire(timeout=300):
            raise RuntimeError(
                f"[LLM限流] 获取 {limiter.name} 在途并发许可超时（300s），可能存在泄漏"
            )
        try:
            return _invoke_callable(messages, *args, **kwargs)
        except Exception as exc:
            last_error = exc
            if _is_rate_limit_error(exc) and attempt < len(_LLM_RETRY_DELAYS):
                limiter.trigger_cooldown(_extract_retry_after(exc))
                delay = _LLM_RETRY_DELAYS[attempt]
                logger.warning(
                    f"⚠️ [LLM限流] {limiter.name} 遇到 429，{delay}s 后重试 "
                    f"(第 {attempt+1}/{len(_LLM_RETRY_DELAYS)} 次)"
                )
                time.sleep(delay)
            else:
                raise
        finally:
            limiter.concurrency_sem.release()

    raise last_error


class _RateLimitedLLMProxy:
    """限流网关 LLM 代理（分厂家限速，保留并行）。

    同时覆盖 invoke 与 bind_tools 两个入口：v2 引擎的并行分析师
    使用 self._llm.bind_tools(tools).invoke(messages) 做工具调用，
    若只包装 invoke，bind_tools 返回的 Runnable 会绕过限流保护。
    """

    def __init__(self, _llm, provider: str):
        self.__llm = _llm
        self.__limiter = _get_provider_limiter(provider)

    def invoke(self, messages, *args, **kwargs):
        return _guarded_llm_invoke(self.__limiter, self.__llm.invoke, messages, *args, **kwargs)

    def bind_tools(self, tools, *args, **kwargs):
        return _RateLimitedBoundLLM(self.__llm.bind_tools(tools, *args, **kwargs), self.__limiter)

    def __getattr__(self, name):
        return getattr(self.__llm, name)


class _RateLimitedBoundLLM:
    """bind_tools 返回的 LangChain Runnable 的限流包装"""

    def __init__(self, _bound, limiter):
        self.__bound = _bound
        self.__limiter = limiter

    def invoke(self, messages, *args, **kwargs):
        return _guarded_llm_invoke(self.__limiter, self.__bound.invoke, messages, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.__bound, name)


def _maybe_wrap_rate_guard(llm, provider: str):
    """按厂家配置决定是否包装限速代理（所有厂家统一入口）。

    限速值取厂家配置界面（llm_providers.rate_limit_per_minute，DB 优先）；
    jdyun/x6 即使不限速也保留 429 冷却保护；其他厂家填 >0 即启用。
    """
    _provider_key = str(provider or "").strip().lower()
    _resolved_rate = _resolve_provider_rate_limit(_provider_key)
    if _provider_key in ("jdyun", "x6") or _resolved_rate > 0:
        # 限流网关：SDK 内部重试降为 1 次，429 由包装器长间隔处理
        try:
            if getattr(llm, "max_retries", None):
                llm.max_retries = 1
        except Exception:
            pass
        logger.info(
            f"🔒 [限流保护] {provider} 限速："
            f"{'不限速（仅429冷却保护）' if _resolved_rate <= 0 else f'≤{_resolved_rate} 次/分钟'}、"
            f"在途≤{_LLM_MAX_CONCURRENT_REQUESTS}（厂家配置界面可调），429 时仅本厂家冷却"
        )
        return _RateLimitedLLMProxy(llm, provider)
    return llm


def _normalize_provider_qualified_model(provider: str, model: str) -> tuple[str, str]:
    """Normalize provider-qualified model selections like provider::model."""
    raw_model = str(model or "").strip()
    normalized_provider = str(provider or "").strip()

    if "::" not in raw_model:
        return normalized_provider, raw_model

    provider_hint, model_name = raw_model.split("::", 1)
    provider_hint = provider_hint.strip()
    model_name = model_name.strip()

    if provider_hint and model_name:
        return provider_hint, model_name

    return normalized_provider, raw_model


# 火山方舟 reasoning_effort 档位顺序（低→高）
_REASONING_EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]


def _lower_reasoning_effort(effort: Optional[str], steps: int = 2) -> Optional[str]:
    """快速模型思考预算在深度档位基础上降档（最低到 minimal，不降到 none 以免关闭思考）"""
    if not effort:
        return None
    try:
        idx = _REASONING_EFFORT_ORDER.index(effort)
    except ValueError:
        return effort
    return _REASONING_EFFORT_ORDER[max(1, idx - steps)]


def resolve_reasoning_efforts(
    config: dict, quick_model_config: dict, deep_model_config: dict
) -> tuple:
    """合并快速/深度模型的 reasoning_effort。

    优先级：DB 模型配置显式值 > 本次分析档位映射默认（config["depth_reasoning_effort"]）。
    档位默认仅注入火山方舟 Agent Plan（provider=volcengine）推理模型；
    Coding Plan（volcengine_coding）与其他厂家不注入；快速模型在深度档位上降两档。
    """
    quick_effort = quick_model_config.get("reasoning_effort")
    deep_effort = deep_model_config.get("reasoning_effort")
    depth_effort = config.get("depth_reasoning_effort")
    if not depth_effort:
        return quick_effort, deep_effort

    quick_provider = (config.get("quick_provider") or config.get("llm_provider") or "").lower()
    deep_provider = (config.get("deep_provider") or config.get("llm_provider") or "").lower()
    if not quick_effort and quick_provider == "volcengine":
        quick_effort = _lower_reasoning_effort(depth_effort)
    if not deep_effort and deep_provider == "volcengine":
        deep_effort = depth_effort
    return quick_effort, deep_effort


def create_llm_by_provider(provider: str, model: str, backend_url: str, temperature: float, max_tokens: int, timeout: int, api_key: str = None, reasoning_effort: Optional[str] = None):
    """
    根据 provider 创建对应的 LLM 实例

    Args:
        provider: 供应商名称 (google, dashscope, deepseek, openai, etc.)
        model: 模型名称
        backend_url: API 地址
        temperature: 温度参数
        max_tokens: 最大 token 数
        timeout: 超时时间
        api_key: API Key（可选，如果未提供则从环境变量读取）
        reasoning_effort: 推理模型思考深度 (none/minimal/low/medium/high/xhigh/max)，仅火山方舟推理模型支持

    Returns:
        LLM 实例
    """
    from tradingagents.llm_adapters.deepseek_adapter import ChatDeepSeek
    from tradingagents.llm_adapters.openai_compatible_base import create_openai_compatible_llm, normalize_openai_temperature

    # 🔧 reasoning_effort: 火山方舟推理模型思考深度控制，通过 model_kwargs 传递
    # 🛡️ Q1: 推理模型（reasoning_effort 已设置）深度思考耗时长（实测单次 300s+），
    # SDK 重试从全局默认降为 1 次（共 2 次尝试），避免最坏 3×timeout 空等
    _extra = {}
    _base_max_retries = get_llm_max_retries()
    if reasoning_effort:
        _extra["model_kwargs"] = {"reasoning_effort": reasoning_effort}
        if _base_max_retries > 1:
            _base_max_retries = 1
        logger.info(f"🔧 [reasoning_effort] 设置为 {reasoning_effort}（max_retries=1）")

    normalized_provider, normalized_model = _normalize_provider_qualified_model(provider, model)
    if normalized_provider != provider or normalized_model != model:
        logger.info(
            f"🔧 [创建LLM] 归一化 provider/model: provider={provider}, model={model} -> "
            f"provider={normalized_provider}, model={normalized_model}"
        )
        provider = normalized_provider
        model = normalized_model

    temperature = normalize_openai_temperature(
        provider=provider,
        model=model,
        temperature=temperature,
        base_url=backend_url,
    )

    logger.info(f"🔧 [创建LLM] provider={provider}, model={model}, url={backend_url}")
    logger.info(f"🔑 [API Key] 传入值: {'有值' if api_key else 'None（将使用环境变量）'}")
    if api_key:
        logger.info(f"🔑 [API Key] 传入脱敏值: {truncate_api_key(api_key)}")
    logger.info(f"🌡️ [参数] temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")

    if provider.lower() == "google":
        # 优先使用传入的 API Key，否则从环境变量读取
        google_api_key = api_key or os.getenv('GOOGLE_API_KEY')
        if not google_api_key:
            raise ValueError("使用Google需要设置GOOGLE_API_KEY环境变量或在数据库中配置API Key")
        
        logger.info(f"✅ [Google] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        logger.info(f"🔑 [Google] 最终使用的 API Key: {truncate_api_key(google_api_key)}")

        # 传递 base_url 参数，使厂家配置的 default_base_url 生效
        _google_llm = ChatGoogleOpenAI(
            model=model,
            google_api_key=google_api_key,
            base_url=backend_url if backend_url else None,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout
        )
        return _maybe_wrap_rate_guard(_google_llm, provider)

    elif provider.lower() == "dashscope":
        # 优先使用传入的 API Key，否则从环境变量读取
        dashscope_api_key = api_key or os.getenv('DASHSCOPE_API_KEY')
        
        logger.info(f"✅ [DashScope] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        #logger.info(f"🔑 [DashScope] 最终使用的 API Key: {truncate_api_key(dashscope_api_key)}")

        # 传递 base_url 参数，使厂家配置的 default_base_url 生效
        _dashscope_llm = ChatDashScopeOpenAI(
            model=model,
            api_key=dashscope_api_key,  # 🔥 传递 API Key
            base_url=backend_url if backend_url else None,  # 如果有自定义 URL 则使用
            temperature=temperature,
            max_tokens=max_tokens,
            request_timeout=timeout
        )
        return _maybe_wrap_rate_guard(_dashscope_llm, provider)

    elif provider.lower() == "deepseek":
        # 优先使用传入的 API Key，否则从环境变量读取
        deepseek_api_key = api_key or os.getenv('DEEPSEEK_API_KEY')
        if not deepseek_api_key:
            raise ValueError("使用DeepSeek需要设置DEEPSEEK_API_KEY环境变量或在数据库中配置API Key")
        
        logger.info(f"✅ [DeepSeek] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        logger.info(f"🔑 [DeepSeek] 最终使用的 API Key: {truncate_api_key(deepseek_api_key)}")

        _deepseek_llm = ChatDeepSeek(
            model=model,
            api_key=deepseek_api_key,
            base_url=backend_url,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout
        )
        return _maybe_wrap_rate_guard(_deepseek_llm, provider)

    elif provider.lower() == "zhipu":
        # 智谱AI处理
        zhipu_api_key = api_key or os.getenv('ZHIPU_API_KEY')
        if not zhipu_api_key:
            raise ValueError("使用智谱AI需要设置ZHIPU_API_KEY环境变量或在数据库中配置API Key")
        
        logger.info(f"✅ [Zhipu] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        logger.info(f"🔑 [Zhipu] 最终使用的 API Key: {truncate_api_key(zhipu_api_key)}")
        
        _zhipu_llm = create_openai_compatible_llm(
            provider="zhipu",
            model=model,
            api_key=zhipu_api_key,
            base_url=backend_url,  # 使用用户提供的backend_url
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=_base_max_retries,
            **_extra
        )
        return _maybe_wrap_rate_guard(_zhipu_llm, provider)

    elif provider.lower() in ["openai", "siliconflow", "openrouter", "aihubmix", "ollama", "jdyun", "modelflare", "x6"]:
        # 优先使用传入的 API Key，否则从环境变量读取
        if not api_key:
            if provider.lower() == "siliconflow":
                api_key = os.getenv('SILICONFLOW_API_KEY')
            elif provider.lower() == "openrouter":
                api_key = os.getenv('OPENROUTER_API_KEY') or os.getenv('OPENAI_API_KEY')
            elif provider.lower() == "aihubmix":
                api_key = os.getenv('AIHUBMIX_API_KEY')
            elif provider.lower() == "openai":
                api_key = os.getenv('OPENAI_API_KEY')
            elif provider.lower() == "jdyun":
                # 🔧 京东云：使用 OPENAI_API_KEY 环境变量
                api_key = os.getenv('OPENAI_API_KEY')
            elif provider.lower() == "ollama":
                # 🔥 Ollama 是本地模型，不需要 API Key，使用占位符
                api_key = "ollama"
                logger.info(f"ℹ️  [Ollama] 本地模型，不需要 API Key，使用占位符")
        
        final_api_key = api_key  # 保存最终使用的 API Key
        logger.info(f"✅ [{provider.capitalize()}] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        if final_api_key:
            logger.info(f"🔑 [{provider.capitalize()}] 最终使用的 API Key: {truncate_api_key(final_api_key)}")
        else:
            logger.info(f"🔑 [{provider.capitalize()}] 最终使用的 API Key: None（将使用环境变量）")

        # 京东云 / X6.AI 等按 IP 限流的网关：底层只保留 1 次快速重试（应对瞬时网络抖动），
        # 429 限流由限流包装器用长间隔处理（X6 按 IP 约 120 次/分钟，所有用户共享）。
        # 限速值取厂家配置界面（llm_providers.rate_limit_per_minute）；
        # 其他厂家只要配置了限速（>0）也启用包装器（含 429 冷却保护）。
        _provider_key = provider.lower()
        _resolved_rate = _resolve_provider_rate_limit(_provider_key)
        _max_retries = (
            1 if (_provider_key in ("jdyun", "x6") or _resolved_rate > 0) else _base_max_retries
        )
        llm = ChatOpenAI(
            model=model,
            base_url=backend_url,
            api_key=api_key,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=_max_retries,
            **_extra
        )
        return _maybe_wrap_rate_guard(llm, provider)

    elif provider.lower() in ["volcengine", "volcengine_coding"]:
        # 🔧 火山方舟：使用专用适配器，支持 reasoning_effort
        if not api_key:
            env_key = "VOLCENGINE_CODING_API_KEY" if provider.lower() == "volcengine_coding" else "VOLCENGINE_API_KEY"
            api_key = os.getenv(env_key)
        logger.info(f"✅ [火山方舟] provider={provider}, model={model}, reasoning_effort={reasoning_effort or '未设置'}")
        if api_key:
            logger.info(f"🔑 [火山方舟] API Key: {truncate_api_key(api_key)}")

        _volc_llm = create_openai_compatible_llm(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=backend_url,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=_base_max_retries,
            **_extra
        )
        return _maybe_wrap_rate_guard(_volc_llm, provider)

    elif provider.lower() == "anthropic":
        _anthropic_llm = ChatAnthropic(
            model=model,
            base_url=backend_url,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout
        )
        return _maybe_wrap_rate_guard(_anthropic_llm, provider)

    elif provider.lower() in ["qianfan", "custom_openai"]:
        logger.info(f"✅ [{provider.capitalize()}] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        if api_key:
            logger.info(f"🔑 [{provider.capitalize()}] 最终使用的 API Key: {truncate_api_key(api_key)}")
        else:
            logger.info(f"🔑 [{provider.capitalize()}] 最终使用的 API Key: None（将使用环境变量）")
        
        _custom_llm = create_openai_compatible_llm(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=backend_url,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=_base_max_retries,
            **_extra
        )
        return _maybe_wrap_rate_guard(_custom_llm, provider)

    else:
        # 🔧 自定义厂家：使用 OpenAI 兼容模式
        logger.info(f"🔧 使用 OpenAI 兼容模式处理自定义厂家: {provider}")

        # 🔥 优先使用传入的 api_key 参数
        custom_api_key = api_key
        
        # 如果传入的 api_key 为空，尝试从环境变量获取 API Key（支持多种命名格式）
        if not custom_api_key:
            api_key_candidates = [
                f"{provider.upper()}_API_KEY",  # 例如: KYX_API_KEY
                f"{provider}_API_KEY",          # 例如: kyx_API_KEY
                "CUSTOM_OPENAI_API_KEY"         # 通用环境变量
            ]

            for env_var in api_key_candidates:
                custom_api_key = os.getenv(env_var)
                if custom_api_key:
                    logger.info(f"✅ 从环境变量 {env_var} 获取到 API Key")
                    break

        if not custom_api_key:
            logger.error(f"❌ 未找到自定义厂家 {provider} 的 API Key（既没有传入参数，也没有环境变量）")
            raise ValueError(f"使用自定义厂家 {provider} 需要设置 API Key，请在数据库中配置或设置环境变量")
        
        logger.info(f"✅ [{provider.capitalize()}] 最终参数: model={model}, temperature={temperature}, max_tokens={max_tokens}, timeout={timeout}s")
        logger.info(f"🔑 [{provider.capitalize()}] 最终使用的 API Key: {truncate_api_key(custom_api_key)}")

        _fallback_llm = ChatOpenAI(
            model=model,
            base_url=backend_url,
            api_key=custom_api_key,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=_base_max_retries,
            **_extra
        )
        return _maybe_wrap_rate_guard(_fallback_llm, provider)


class TradingAgentsGraph:
    """⛔ 已废弃（v1.0 legacy）：v1.0 串行分析图主类。

    v3.0 起所有执行入口已封堵（抛 RuntimeError / HTTP 400），
    请勿在新代码中实例化本类；v2.0 新引擎请使用 core/workflow/builder.py。

    注意：本模块的 create_llm / create_llm_by_provider 仍被 v2.0 引擎
    （core/workflow/builder.py）复用，请勿整模块删除。
    详见 docs/99-archive/deprecated-features/legacy-agents-deprecation.md
    """

    def __init__(
        self,
        selected_analysts=["market", "social", "news", "fundamentals"],
        debug=False,
        config: Dict[str, Any] = None,
    ):
        """Initialize the trading agents graph and components.

        Args:
            selected_analysts: List of analyst types to include
            debug: Whether to run in debug mode
            config: Configuration dictionary. If None, uses default config
        """
        self.debug = debug
        self.config = config or DEFAULT_CONFIG

        logger.warning(
            "⛔ [已废弃] TradingAgentsGraph（v1.0 串行引擎）被实例化——"
            "v3.0 起入口已封堵，新代码请勿使用。"
            "详见 docs/99-archive/deprecated-features/legacy-agents-deprecation.md"
        )

        # Update the interface's config
        set_config(self.config)

        # Create necessary directories
        os.makedirs(
            os.path.join(self.config["project_dir"], "dataflows/data_cache"),
            exist_ok=True,
        )

        # Initialize LLMs
        # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
        quick_config = self.config.get("quick_model_config", {})
        deep_config = self.config.get("deep_model_config", {})

        # 读取快速模型参数
        quick_max_tokens = quick_config.get("max_tokens", 4000)
        quick_temperature = quick_config.get("temperature", 0.7)
        quick_timeout = quick_config.get("timeout", 180)

        # 读取深度模型参数
        deep_max_tokens = deep_config.get("max_tokens", 4000)
        deep_temperature = deep_config.get("temperature", 0.7)
        deep_timeout = deep_config.get("timeout", 180)

        # 🔧 reasoning_effort 合并：DB 模型配置显式值 > 本次分析档位映射默认（depth_reasoning_effort）
        # 档位默认仅注入火山方舟 Agent Plan（volcengine）推理模型；Coding Plan 与其他厂家不注入；
        # 快速模型在深度档位基础上降两档（轻查询用低档提效）
        quick_reasoning_effort, deep_reasoning_effort = resolve_reasoning_efforts(
            self.config, quick_config, deep_config
        )
        depth_reasoning_effort = self.config.get("depth_reasoning_effort")
        if depth_reasoning_effort:
            logger.info(
                f"🧠 [reasoning_effort] 档位默认={depth_reasoning_effort}，"
                f"quick={quick_reasoning_effort or '未设置'}，deep={deep_reasoning_effort or '未设置'}"
            )

        # 🔧 检查是否为混合模式（快速模型和深度模型来自不同厂家）
        quick_provider = self.config.get("quick_provider")
        deep_provider = self.config.get("deep_provider")
        quick_backend_url = self.config.get("quick_backend_url")
        deep_backend_url = self.config.get("deep_backend_url")

        if quick_provider and deep_provider:
            if quick_provider != deep_provider:
                logger.info(f"🔀 [混合模式] 检测到不同厂家的模型组合")
            else:
                logger.info(f"🧩 [显式模型配置] 检测到同厂家的模型组合，优先使用请求携带的 provider/api_key/backend_url")

            logger.info(f"   快速模型: {self.config['quick_think_llm']} ({quick_provider})")
            logger.info(f"   深度模型: {self.config['deep_think_llm']} ({deep_provider})")

            # 使用统一的函数创建 LLM 实例
            self.quick_thinking_llm = create_llm_by_provider(
                provider=quick_provider,
                model=self.config["quick_think_llm"],
                backend_url=quick_backend_url or self.config.get("backend_url", ""),
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                api_key=self.config.get("quick_api_key"),  # 🔥 传递 API Key
                reasoning_effort=quick_reasoning_effort  # 🔧 推理模型思考深度
            )

            self.deep_thinking_llm = create_llm_by_provider(
                provider=deep_provider,
                model=self.config["deep_think_llm"],
                backend_url=deep_backend_url or self.config.get("backend_url", ""),
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                api_key=self.config.get("deep_api_key"),  # 🔥 传递 API Key
                reasoning_effort=deep_reasoning_effort  # 🔧 推理模型思考深度
            )

            logger.info(f"✅ [显式模型配置] LLM 实例创建成功")

        elif self.config["llm_provider"].lower() in ["volcengine", "volcengine_coding"]:
            # 🔧 火山方舟：使用 create_llm_by_provider 支持 reasoning_effort
            logger.info(f"🔧 [火山方舟] llm_provider={self.config['llm_provider']}")
            volc_api_key = self.config.get("quick_api_key") or self.config.get("deep_api_key")

            self.deep_thinking_llm = create_llm_by_provider(
                provider=self.config["llm_provider"],
                model=self.config["deep_think_llm"],
                backend_url=self.config.get("backend_url", ""),
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                api_key=volc_api_key,
                reasoning_effort=deep_reasoning_effort
            )
            self.quick_thinking_llm = create_llm_by_provider(
                provider=self.config["llm_provider"],
                model=self.config["quick_think_llm"],
                backend_url=self.config.get("backend_url", ""),
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                api_key=volc_api_key,
                reasoning_effort=quick_reasoning_effort
            )

        elif self.config["llm_provider"].lower() == "openai":
            logger.info(f"🔧 [OpenAI-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [OpenAI-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            self.deep_thinking_llm = ChatOpenAI(
                model=self.config["deep_think_llm"],
                base_url=self.config["backend_url"],
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                max_retries=get_llm_max_retries()
            )
            self.quick_thinking_llm = ChatOpenAI(
                model=self.config["quick_think_llm"],
                base_url=self.config["backend_url"],
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                max_retries=get_llm_max_retries()
            )
        elif self.config["llm_provider"] == "siliconflow":
            # SiliconFlow支持：使用OpenAI兼容API
            siliconflow_api_key = os.getenv('SILICONFLOW_API_KEY')
            if not siliconflow_api_key:
                raise ValueError("使用SiliconFlow需要设置SILICONFLOW_API_KEY环境变量")

            logger.info(f"🌐 [SiliconFlow] 使用API密钥: {siliconflow_api_key[:20]}...")
            logger.info(f"🔧 [SiliconFlow-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [SiliconFlow-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            self.deep_thinking_llm = ChatOpenAI(
                model=self.config["deep_think_llm"],
                base_url=self.config["backend_url"],
                api_key=siliconflow_api_key,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                max_retries=get_llm_max_retries()
            )
            self.quick_thinking_llm = ChatOpenAI(
                model=self.config["quick_think_llm"],
                base_url=self.config["backend_url"],
                api_key=siliconflow_api_key,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                max_retries=get_llm_max_retries()
            )
        elif self.config["llm_provider"] == "openrouter":
            # OpenRouter支持：优先使用OPENROUTER_API_KEY，否则使用OPENAI_API_KEY
            openrouter_api_key = os.getenv('OPENROUTER_API_KEY') or os.getenv('OPENAI_API_KEY')
            if not openrouter_api_key:
                raise ValueError("使用OpenRouter需要设置OPENROUTER_API_KEY或OPENAI_API_KEY环境变量")

            logger.info(f"🌐 [OpenRouter] 使用API密钥: {openrouter_api_key[:20]}...")
            logger.info(f"🔧 [OpenRouter-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [OpenRouter-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            self.deep_thinking_llm = ChatOpenAI(
                model=self.config["deep_think_llm"],
                base_url=self.config["backend_url"],
                api_key=openrouter_api_key,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                max_retries=get_llm_max_retries()
            )
            self.quick_thinking_llm = ChatOpenAI(
                model=self.config["quick_think_llm"],
                base_url=self.config["backend_url"],
                api_key=openrouter_api_key,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                max_retries=get_llm_max_retries()
            )
        elif self.config["llm_provider"] == "aihubmix":
            aihubmix_api_key = os.getenv('AIHUBMIX_API_KEY')
            if not aihubmix_api_key:
                raise ValueError("使用AIHubMix需要设置AIHUBMIX_API_KEY环境变量")

            logger.info(f"🌐 [AIHubMix] 使用API密钥: {aihubmix_api_key[:20]}...")
            logger.info(f"🔧 [AIHubMix-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [AIHubMix-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            self.deep_thinking_llm = ChatOpenAI(
                model=self.config["deep_think_llm"],
                base_url=self.config["backend_url"],
                api_key=aihubmix_api_key,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                max_retries=get_llm_max_retries()
            )
            self.quick_thinking_llm = ChatOpenAI(
                model=self.config["quick_think_llm"],
                base_url=self.config["backend_url"],
                api_key=aihubmix_api_key,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                max_retries=get_llm_max_retries()
            )
        elif self.config["llm_provider"] == "ollama":
            logger.info(f"🔧 [Ollama-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [Ollama-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            self.deep_thinking_llm = ChatOpenAI(
                model=self.config["deep_think_llm"],
                base_url=self.config["backend_url"],
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout,
                max_retries=get_llm_max_retries()
            )
            self.quick_thinking_llm = ChatOpenAI(
                model=self.config["quick_think_llm"],
                base_url=self.config["backend_url"],
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                max_retries=get_llm_max_retries()
            )
        elif self.config["llm_provider"].lower() == "anthropic":
            logger.info(f"🔧 [Anthropic-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [Anthropic-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            self.deep_thinking_llm = ChatAnthropic(
                model=self.config["deep_think_llm"],
                base_url=self.config["backend_url"],
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = ChatAnthropic(
                model=self.config["quick_think_llm"],
                base_url=self.config["backend_url"],
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout
            )
        elif self.config["llm_provider"].lower() == "google":
            # 使用 Google OpenAI 兼容适配器，解决工具调用格式不匹配问题
            logger.info(f"🔧 使用Google AI OpenAI 兼容适配器 (解决工具调用问题)")

            # 🔥 优先使用数据库配置的 API Key，否则从环境变量读取
            google_api_key = self.config.get("quick_api_key") or self.config.get("deep_api_key") or os.getenv('GOOGLE_API_KEY')
            if not google_api_key:
                raise ValueError("使用Google AI需要在数据库中配置API Key或设置GOOGLE_API_KEY环境变量")

            logger.info(f"🔑 [Google AI] API Key 来源: {'数据库配置' if self.config.get('quick_api_key') or self.config.get('deep_api_key') else '环境变量'}")

            # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})

            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)

            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)

            logger.info(f"🔧 [Google-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [Google-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            # 获取 backend_url（如果配置中有的话）
            backend_url = self.config.get("backend_url")
            if backend_url:
                logger.info(f"🔧 [Google AI] 使用配置的 backend_url: {backend_url}")
            else:
                logger.info(f"🔧 [Google AI] 未配置 backend_url，使用默认端点")

            self.deep_thinking_llm = ChatGoogleOpenAI(
                model=self.config["deep_think_llm"],
                google_api_key=google_api_key,
                base_url=backend_url if backend_url else None,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = ChatGoogleOpenAI(
                model=self.config["quick_think_llm"],
                google_api_key=google_api_key,
                base_url=backend_url if backend_url else None,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout,
                transport="rest"
            )

            logger.info(f"✅ [Google AI] 已启用优化的工具调用和内容格式处理并应用用户配置的模型参数")
        elif (self.config["llm_provider"].lower() == "dashscope" or
              self.config["llm_provider"].lower() == "alibaba" or
              "dashscope" in self.config["llm_provider"].lower() or
              "阿里百炼" in self.config["llm_provider"]):
            # 使用 OpenAI 兼容适配器，支持原生 Function Calling
            logger.info(f"🔧 使用阿里百炼 OpenAI 兼容适配器 (支持原生工具调用)")

            # 🔥 优先使用数据库配置的 API Key，否则从环境变量读取
            dashscope_api_key = self.config.get("quick_api_key") or self.config.get("deep_api_key") or os.getenv('DASHSCOPE_API_KEY')
            logger.info(f"🔑 [阿里百炼] API Key 来源: {'数据库配置' if self.config.get('quick_api_key') or self.config.get('deep_api_key') else '环境变量'}")

            # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})

            # 读取快速模型参数
            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)

            # 读取深度模型参数
            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)

            logger.info(f"🔧 [阿里百炼-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [阿里百炼-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            # 获取 backend_url（如果配置中有的话）
            backend_url = self.config.get("backend_url")
            if backend_url:
                logger.info(f"🔧 [阿里百炼] 使用自定义 API 地址: {backend_url}")

            # 🔥 详细日志：打印所有 LLM 初始化参数
            logger.info("=" * 80)
            logger.info("🤖 [LLM初始化] 阿里百炼深度模型参数:")
            logger.info(f"   model: {self.config['deep_think_llm']}")
            logger.info(f"   api_key: {'有值' if dashscope_api_key else '空'} (长度: {len(dashscope_api_key) if dashscope_api_key else 0})")
            logger.info(f"   base_url: {backend_url if backend_url else '默认'}")
            logger.info(f"   temperature: {deep_temperature}")
            logger.info(f"   max_tokens: {deep_max_tokens}")
            logger.info(f"   request_timeout: {deep_timeout}")
            logger.info("=" * 80)

            self.deep_thinking_llm = ChatDashScopeOpenAI(
                model=self.config["deep_think_llm"],
                api_key=dashscope_api_key,  # 🔥 传递 API Key
                base_url=backend_url if backend_url else None,  # 传递 base_url
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                request_timeout=deep_timeout
            )

            logger.info("=" * 80)
            logger.info("🤖 [LLM初始化] 阿里百炼快速模型参数:")
            logger.info(f"   model: {self.config['quick_think_llm']}")
            logger.info(f"   api_key: {'有值' if dashscope_api_key else '空'} (长度: {len(dashscope_api_key) if dashscope_api_key else 0})")
            logger.info(f"   base_url: {backend_url if backend_url else '默认'}")
            logger.info(f"   temperature: {quick_temperature}")
            logger.info(f"   max_tokens: {quick_max_tokens}")
            logger.info(f"   request_timeout: {quick_timeout}")
            logger.info("=" * 80)

            self.quick_thinking_llm = ChatDashScopeOpenAI(
                model=self.config["quick_think_llm"],
                api_key=dashscope_api_key,  # 🔥 传递 API Key
                base_url=backend_url if backend_url else None,  # 传递 base_url
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                request_timeout=quick_timeout
            )
            logger.info(f"✅ [阿里百炼] 已应用用户配置的模型参数")
        elif (self.config["llm_provider"].lower() == "deepseek" or
              "deepseek" in self.config["llm_provider"].lower()):
            # DeepSeek V3配置 - 使用支持token统计的适配器
            from tradingagents.llm_adapters.deepseek_adapter import ChatDeepSeek

            deepseek_api_key = os.getenv('DEEPSEEK_API_KEY')
            if not deepseek_api_key:
                raise ValueError("使用DeepSeek需要设置DEEPSEEK_API_KEY环境变量")

            deepseek_base_url = os.getenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')

            # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})

            # 读取快速模型参数
            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)

            # 读取深度模型参数
            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)

            logger.info(f"🔧 [DeepSeek-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [DeepSeek-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            # 使用支持token统计的DeepSeek适配器
            self.deep_thinking_llm = ChatDeepSeek(
                model=self.config["deep_think_llm"],
                api_key=deepseek_api_key,
                base_url=deepseek_base_url,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = ChatDeepSeek(
                model=self.config["quick_think_llm"],
                api_key=deepseek_api_key,
                base_url=deepseek_base_url,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout
            )

            logger.info(f"✅ [DeepSeek] 已启用token统计功能并应用用户配置的模型参数")
        elif self.config["llm_provider"].lower() == "custom_openai":
            # 自定义OpenAI端点配置
            from tradingagents.llm_adapters.openai_compatible_base import create_openai_compatible_llm

            custom_api_key = os.getenv('CUSTOM_OPENAI_API_KEY')
            if not custom_api_key:
                raise ValueError("使用自定义OpenAI端点需要设置CUSTOM_OPENAI_API_KEY环境变量")

            custom_base_url = self.config.get("custom_openai_base_url", "https://api.openai.com/v1")

            # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})

            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)

            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)

            logger.info(f"🔧 [自定义OpenAI] 使用端点: {custom_base_url}")
            logger.info(f"🔧 [自定义OpenAI-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [自定义OpenAI-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            # 使用OpenAI兼容适配器创建LLM实例
            self.deep_thinking_llm = create_openai_compatible_llm(
                provider="custom_openai",
                model=self.config["deep_think_llm"],
                base_url=custom_base_url,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = create_openai_compatible_llm(
                provider="custom_openai",
                model=self.config["quick_think_llm"],
                base_url=custom_base_url,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout
            )

            logger.info(f"✅ [自定义OpenAI] 已配置自定义端点并应用用户配置的模型参数")
        elif self.config["llm_provider"].lower() == "qianfan":
            # 百度千帆（文心一言）配置 - 统一由适配器内部读取与校验 QIANFAN_API_KEY
            from tradingagents.llm_adapters.openai_compatible_base import create_openai_compatible_llm

            # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})

            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)

            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)

            logger.info(f"🔧 [千帆-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [千帆-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            # 使用OpenAI兼容适配器创建LLM实例（基类会使用千帆默认base_url并负责密钥校验）
            self.deep_thinking_llm = create_openai_compatible_llm(
                provider="qianfan",
                model=self.config["deep_think_llm"],
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = create_openai_compatible_llm(
                provider="qianfan",
                model=self.config["quick_think_llm"],
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout
            )
            logger.info("✅ [千帆] 文心一言适配器已配置成功并应用用户配置的模型参数")
        elif self.config["llm_provider"].lower() == "zhipu":
            # 智谱AI GLM配置 - 使用专门的ChatZhipuOpenAI适配器
            from tradingagents.llm_adapters.openai_compatible_base import ChatZhipuOpenAI
            
            # 🔥 优先使用数据库配置的 API Key，否则从环境变量读取
            zhipu_api_key = self.config.get("quick_api_key") or self.config.get("deep_api_key") or os.getenv('ZHIPU_API_KEY')
            logger.info(f"🔑 [智谱AI] API Key 来源: {'数据库配置' if self.config.get('quick_api_key') or self.config.get('deep_api_key') else '环境变量'}")
            
            if not zhipu_api_key:
                raise ValueError("使用智谱AI需要在数据库中配置API Key或设置ZHIPU_API_KEY环境变量")
            
            # 🔧 从配置中读取模型参数（优先使用用户配置，否则使用默认值）
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})
            
            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)
            
            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)
            
            logger.info(f"🔧 [智谱AI-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [智谱AI-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")
            
            # 获取 backend_url（如果配置中有的话）
            backend_url = self.config.get("backend_url")
            if backend_url:
                logger.info(f"🔧 [智谱AI] 使用配置的 backend_url: {backend_url}")
            else:
                logger.info(f"🔧 [智谱AI] 未配置 backend_url，使用默认端点")
            
            # 使用专门的ChatZhipuOpenAI适配器创建LLM实例
            self.deep_thinking_llm = ChatZhipuOpenAI(
                model=self.config["deep_think_llm"],
                api_key=zhipu_api_key,
                base_url=backend_url,  # 使用用户配置的backend_url
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = ChatZhipuOpenAI(
                model=self.config["quick_think_llm"],
                api_key=zhipu_api_key,
                base_url=backend_url,  # 使用用户配置的backend_url
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout
            )
            
            logger.info("✅ [智谱AI] 已使用专用适配器配置成功并应用用户配置的模型参数")
        else:
            # 🔧 通用的 OpenAI 兼容厂家支持（用于自定义厂家）
            logger.info(f"🔧 使用通用 OpenAI 兼容适配器处理自定义厂家: {self.config['llm_provider']}")
            from tradingagents.llm_adapters.openai_compatible_base import create_openai_compatible_llm

            # 获取厂家配置中的 API Key 和 base_url
            provider_name = self.config['llm_provider']

            # 尝试从环境变量获取 API Key（支持多种命名格式）
            api_key_candidates = [
                f"{provider_name.upper()}_API_KEY",  # 例如: KYX_API_KEY
                f"{provider_name}_API_KEY",          # 例如: kyx_API_KEY
                "CUSTOM_OPENAI_API_KEY"              # 通用环境变量
            ]

            custom_api_key = None
            for env_var in api_key_candidates:
                custom_api_key = os.getenv(env_var)
                if custom_api_key:
                    logger.info(f"✅ 从环境变量 {env_var} 获取到 API Key")
                    break

            if not custom_api_key:
                raise ValueError(
                    f"使用自定义厂家 {provider_name} 需要设置以下环境变量之一:\n"
                    f"  - {provider_name.upper()}_API_KEY\n"
                    f"  - CUSTOM_OPENAI_API_KEY"
                )

            # 获取 backend_url（从配置中获取）
            backend_url = self.config.get("backend_url")
            if not backend_url:
                raise ValueError(
                    f"使用自定义厂家 {provider_name} 需要在数据库配置中设置 default_base_url"
                )

            logger.info(f"🔧 [自定义厂家 {provider_name}] 使用端点: {backend_url}")

            # 🔧 从配置中读取模型参数
            quick_config = self.config.get("quick_model_config", {})
            deep_config = self.config.get("deep_model_config", {})

            quick_max_tokens = quick_config.get("max_tokens", 4000)
            quick_temperature = quick_config.get("temperature", 0.7)
            quick_timeout = quick_config.get("timeout", 180)

            deep_max_tokens = deep_config.get("max_tokens", 4000)
            deep_temperature = deep_config.get("temperature", 0.7)
            deep_timeout = deep_config.get("timeout", 180)

            logger.info(f"🔧 [{provider_name}-快速模型] max_tokens={quick_max_tokens}, temperature={quick_temperature}, timeout={quick_timeout}s")
            logger.info(f"🔧 [{provider_name}-深度模型] max_tokens={deep_max_tokens}, temperature={deep_temperature}, timeout={deep_timeout}s")

            # 使用 custom_openai 适配器创建 LLM 实例
            self.deep_thinking_llm = create_openai_compatible_llm(
                provider="custom_openai",
                model=self.config["deep_think_llm"],
                api_key=custom_api_key,
                base_url=backend_url,
                temperature=deep_temperature,
                max_tokens=deep_max_tokens,
                timeout=deep_timeout
            )
            self.quick_thinking_llm = create_openai_compatible_llm(
                provider="custom_openai",
                model=self.config["quick_think_llm"],
                api_key=custom_api_key,
                base_url=backend_url,
                temperature=quick_temperature,
                max_tokens=quick_max_tokens,
                timeout=quick_timeout
            )

            logger.info(f"✅ [自定义厂家 {provider_name}] 已配置自定义端点并应用用户配置的模型参数")
        
        self.toolkit = Toolkit(config=self.config)

        # Initialize memories (如果启用)
        memory_enabled = self.config.get("memory_enabled", True)
        if memory_enabled:
            memory_provider = MemoryProvider(config=self.config, memory_enabled=True)
            self.bull_memory = memory_provider.get_memory("bull_memory")
            self.bear_memory = memory_provider.get_memory("bear_memory")
            self.trader_memory = memory_provider.get_memory("trader_memory")
            self.invest_judge_memory = memory_provider.get_memory("invest_judge_memory")
            self.risk_manager_memory = memory_provider.get_memory("risk_manager_memory")
        else:
            # 创建空的内存对象
            self.bull_memory = None
            self.bear_memory = None
            self.trader_memory = None
            self.invest_judge_memory = None
            self.risk_manager_memory = None

        # Create tool nodes
        self.tool_nodes = self._create_tool_nodes()

        # Initialize components
        # 🔥 [修复] 从配置中读取辩论轮次参数
        self.conditional_logic = ConditionalLogic(
            max_debate_rounds=self.config.get("max_debate_rounds", 1),
            max_risk_discuss_rounds=self.config.get("max_risk_discuss_rounds", 1)
        )
        logger.info(f"🔧 [ConditionalLogic] 初始化完成:")
        logger.info(f"   - max_debate_rounds: {self.conditional_logic.max_debate_rounds}")
        logger.info(f"   - max_risk_discuss_rounds: {self.conditional_logic.max_risk_discuss_rounds}")

        self.graph_setup = GraphSetup(
            self.quick_thinking_llm,
            self.deep_thinking_llm,
            self.toolkit,
            self.tool_nodes,
            self.bull_memory,
            self.bear_memory,
            self.trader_memory,
            self.invest_judge_memory,
            self.risk_manager_memory,
            self.conditional_logic,
            self.config,
            getattr(self, 'react_llm', None),
        )

        self.propagator = Propagator()
        self.reflector = Reflector(self.quick_thinking_llm)
        self.signal_processor = SignalProcessor(self.quick_thinking_llm)

        # State tracking
        self.curr_state = None
        self.ticker = None
        self.log_states_dict = {}  # date to full state dict

        # Set up the graph
        self.graph = self.graph_setup.setup_graph(selected_analysts)

    def _create_tool_nodes(self) -> Dict[str, ToolNode]:
        """Create tool nodes for different data sources.

        注意：ToolNode 包含所有可能的工具，但 LLM 只会调用它绑定的工具。
        ToolNode 的作用是执行 LLM 生成的 tool_calls，而不是限制 LLM 可以调用哪些工具。
        """
        return {
            "market": ToolNode(
                [
                    # 统一工具（推荐）
                    self.toolkit.get_stock_market_data_unified,
                    # 在线工具（备用）
                    self.toolkit.get_YFin_data_online,
                    self.toolkit.get_stockstats_indicators_report_online,
                    # 离线工具（备用）
                    self.toolkit.get_YFin_data,
                    self.toolkit.get_stockstats_indicators_report,
                ]
            ),
            "social": ToolNode(
                [
                    # 统一工具（推荐）
                    self.toolkit.get_stock_sentiment_unified,
                    # 在线工具（备用）
                    self.toolkit.get_stock_news_openai,
                    # 离线工具（备用）
                    self.toolkit.get_reddit_stock_info,
                ]
            ),
            "news": ToolNode(
                [
                    # 统一工具（推荐）
                    self.toolkit.get_stock_news_unified,
                    # 在线工具（备用）
                    self.toolkit.get_global_news_openai,
                    self.toolkit.get_google_news,
                    # 离线工具（备用）
                    self.toolkit.get_finnhub_news,
                    self.toolkit.get_reddit_news,
                ]
            ),
            "fundamentals": ToolNode(
                [
                    # 统一工具（推荐）
                    self.toolkit.get_stock_fundamentals_unified,
                    # 离线工具（备用）
                    self.toolkit.get_finnhub_company_insider_sentiment,
                    self.toolkit.get_finnhub_company_insider_transactions,
                    self.toolkit.get_simfin_balance_sheet,
                    self.toolkit.get_simfin_cashflow,
                    self.toolkit.get_simfin_income_stmt,
                    # 中国市场工具（备用）
                    self.toolkit.get_china_stock_data,
                    self.toolkit.get_china_fundamentals,
                ]
            ),
            "index_analyst": ToolNode(
                [
                    # 大盘/指数分析工具
                    self.toolkit.get_stock_market_data_unified,
                    self.toolkit.get_YFin_data_online,
                    self.toolkit.get_stockstats_indicators_report_online,
                ]
            ),
            "sector_analyst": ToolNode(
                [
                    # 行业/板块分析工具
                    self.toolkit.get_stock_market_data_unified,
                    self.toolkit.get_china_stock_data,
                    self.toolkit.get_china_fundamentals,
                ]
            ),
        }

    def propagate(self, company_name, trade_date, progress_callback=None, task_id=None, agent_context: Dict[str, Any] = None):
        """Run the trading agents graph for a company on a specific date.

        Args:
            company_name: Company name or stock symbol
            trade_date: Date for analysis
            progress_callback: Optional callback function for progress updates
            task_id: Optional task ID for tracking performance data
        """

        # 添加详细的接收日志
        logger.debug(f"🔍 [GRAPH DEBUG] ===== TradingAgentsGraph.propagate 接收参数 =====")
        logger.debug(f"🔍 [GRAPH DEBUG] 接收到的company_name: '{company_name}' (类型: {type(company_name)})")
        logger.debug(f"🔍 [GRAPH DEBUG] 接收到的trade_date: '{trade_date}' (类型: {type(trade_date)})")
        logger.debug(f"🔍 [GRAPH DEBUG] 接收到的task_id: '{task_id}'")

        self.ticker = company_name
        logger.debug(f"🔍 [GRAPH DEBUG] 设置self.ticker: '{self.ticker}'")

        # Initialize state
        logger.debug(f"🔍 [GRAPH DEBUG] 创建初始状态，传递参数: company_name='{company_name}', trade_date='{trade_date}'")
        init_agent_state = self.propagator.create_initial_state(
            company_name, trade_date, agent_context
        )
        logger.debug(f"🔍 [GRAPH DEBUG] 初始状态中的company_of_interest: '{init_agent_state.get('company_of_interest', 'NOT_FOUND')}'")
        logger.debug(f"🔍 [GRAPH DEBUG] 初始状态中的trade_date: '{init_agent_state.get('trade_date', 'NOT_FOUND')}'")

        # 初始化计时器
        node_timings = {}  # 记录每个节点的执行时间
        total_start_time = time.time()  # 总体开始时间
        current_node_start = None  # 当前节点开始时间
        current_node_name = None  # 当前节点名称

        # 保存task_id用于后续保存性能数据
        self._current_task_id = task_id

        # 根据是否有进度回调选择不同的stream_mode
        args = self.propagator.get_graph_args(use_progress_callback=bool(progress_callback))

        if self.debug:
            # Debug mode with tracing and progress updates
            trace = []
            final_state = None
            for chunk in self.graph.stream(init_agent_state, **args):
                # 记录节点计时
                for node_name in chunk.keys():
                    if not node_name.startswith('__'):
                        # 如果有上一个节点，记录其结束时间
                        if current_node_name and current_node_start:
                            elapsed = time.time() - current_node_start
                            node_timings[current_node_name] = elapsed
                            logger.info(f"⏱️ [{current_node_name}] 耗时: {elapsed:.2f}秒")

                        # 开始新节点计时
                        current_node_name = node_name
                        current_node_start = time.time()
                        break

                # 在 updates 模式下，chunk 格式为 {node_name: state_update}
                # 在 values 模式下，chunk 格式为完整的状态
                if progress_callback and args.get("stream_mode") == "updates":
                    # updates 模式：chunk = {"Market Analyst": {...}}
                    self._send_progress_update(chunk, progress_callback)
                    # 累积状态更新
                    if final_state is None:
                        final_state = init_agent_state.copy()
                    for node_name, node_update in chunk.items():
                        if not node_name.startswith('__'):
                            if isinstance(node_update, dict):
                                try:
                                    final_state.update(node_update)
                                except Exception:
                                    final_state[node_name] = node_update
                            else:
                                final_state[node_name] = node_update
                else:
                    # values 模式：chunk = {"messages": [...], ...}
                    if len(chunk.get("messages", [])) > 0:
                        chunk["messages"][-1].pretty_print()
                    trace.append(chunk)
                    final_state = chunk

            if not trace and final_state:
                # updates 模式下，使用累积的状态
                pass
            elif trace:
                final_state = trace[-1]
        else:
            # Standard mode without tracing but with progress updates
            if progress_callback:
                # 使用 updates 模式以便获取节点级别的进度
                trace = []
                final_state = None
                for chunk in self.graph.stream(init_agent_state, **args):
                    # 记录节点计时
                    for node_name in chunk.keys():
                        if not node_name.startswith('__'):
                            # 如果有上一个节点，记录其结束时间
                            if current_node_name and current_node_start:
                                elapsed = time.time() - current_node_start
                                node_timings[current_node_name] = elapsed
                                logger.info(f"⏱️ [{current_node_name}] 耗时: {elapsed:.2f}秒")
                                logger.info(f"🔍 [TIMING] 节点切换: {current_node_name} → {node_name}")

                            # 开始新节点计时
                            current_node_name = node_name
                            current_node_start = time.time()
                            logger.info(f"🔍 [TIMING] 开始计时: {node_name}")
                            break

                    self._send_progress_update(chunk, progress_callback)
                    # 累积状态更新
                    if final_state is None:
                        final_state = init_agent_state.copy()
                    for node_name, node_update in chunk.items():
                        if not node_name.startswith('__'):
                            if isinstance(node_update, dict):
                                try:
                                    final_state.update(node_update)
                                except Exception:
                                    final_state[node_name] = node_update
                            else:
                                final_state[node_name] = node_update
            else:
                # 原有的invoke模式（也需要计时）
                logger.info("⏱️ 使用 invoke 模式执行分析（无进度回调）")
                # 使用stream模式以便计时，但不发送进度更新
                trace = []
                final_state = None
                for chunk in self.graph.stream(init_agent_state, **args):
                    # 记录节点计时
                    for node_name in chunk.keys():
                        if not node_name.startswith('__'):
                            # 如果有上一个节点，记录其结束时间
                            if current_node_name and current_node_start:
                                elapsed = time.time() - current_node_start
                                node_timings[current_node_name] = elapsed
                                logger.info(f"⏱️ [{current_node_name}] 耗时: {elapsed:.2f}秒")

                            # 开始新节点计时
                            current_node_name = node_name
                            current_node_start = time.time()
                            break

                    # 累积状态更新
                    if final_state is None:
                        final_state = init_agent_state.copy()
                    for node_name, node_update in chunk.items():
                        if not node_name.startswith('__'):
                            if isinstance(node_update, dict):
                                try:
                                    final_state.update(node_update)
                                except Exception:
                                    final_state[node_name] = node_update
                            else:
                                final_state[node_name] = node_update

        # 记录最后一个节点的时间
        if current_node_name and current_node_start:
            elapsed = time.time() - current_node_start
            node_timings[current_node_name] = elapsed
            logger.info(f"⏱️ [{current_node_name}] 耗时: {elapsed:.2f}秒")

        # 计算总时间
        total_elapsed = time.time() - total_start_time

        # 调试日志
        logger.info(f"🔍 [TIMING DEBUG] 节点计时数量: {len(node_timings)}")
        logger.info(f"🔍 [TIMING DEBUG] 总耗时: {total_elapsed:.2f}秒")
        logger.info(f"🔍 [TIMING DEBUG] 节点列表: {list(node_timings.keys())}")

        # 打印详细的时间统计
        logger.info("🔍 [TIMING DEBUG] 准备调用 _print_timing_summary")
        self._print_timing_summary(node_timings, total_elapsed)
        logger.info("🔍 [TIMING DEBUG] _print_timing_summary 调用完成")

        # 构建性能数据
        performance_data = self._build_performance_data(node_timings, total_elapsed)

        # 将性能数据添加到状态中
        final_state['performance_metrics'] = performance_data

        # Store current state for reflection
        self.curr_state = final_state

        # Log state
        self._log_state(trade_date, final_state)

        # 获取模型信息
        model_info = ""
        try:
            if hasattr(self.deep_thinking_llm, 'model_name'):
                model_info = f"{self.deep_thinking_llm.__class__.__name__}:{self.deep_thinking_llm.model_name}"
            else:
                model_info = self.deep_thinking_llm.__class__.__name__
        except Exception:
            model_info = "Unknown"

        # 处理决策并添加模型信息
        decision = self.process_signal(final_state["final_trade_decision"], company_name)
        decision['model_info'] = model_info

        # Return decision and processed signal
        return final_state, decision

    def _send_progress_update(self, chunk, progress_callback):
        """发送进度更新到回调函数

        LangGraph stream 返回的 chunk 格式：{node_name: {...}}
        节点名称示例：
        - "Market Analyst", "Fundamentals Analyst", "News Analyst", "Social Analyst"
        - "tools_market", "tools_fundamentals", "tools_news", "tools_social"
        - "Msg Clear Market", "Msg Clear Fundamentals", etc.
        - "Bull Researcher", "Bear Researcher", "Research Manager"
        - "Trader"
        - "Risky Analyst", "Safe Analyst", "Neutral Analyst", "Risk Judge"
        """
        try:
            # 从chunk中提取当前执行的节点信息
            if not isinstance(chunk, dict):
                return

            # 获取第一个非特殊键作为节点名
            node_name = None
            for key in chunk.keys():
                if not key.startswith('__'):
                    node_name = key
                    break

            if not node_name:
                return

            logger.info(f"🔍 [Progress] 节点名称: {node_name}")

            # 检查是否为结束节点
            if '__end__' in chunk:
                logger.info(f"📊 [Progress] 检测到__end__节点")
                progress_callback("📊 生成报告")
                return

            # 节点名称映射表（匹配 LangGraph 实际节点名）
            node_mapping = {
                # 分析师节点
                'Market Analyst': "📊 市场分析师",
                'Fundamentals Analyst': "💼 基本面分析师",
                'News Analyst': "📰 新闻分析师",
                'Social Analyst': "💬 社交媒体分析师",
                # 工具节点（不发送进度更新，避免重复）
                'tools_market': None,
                'tools_fundamentals': None,
                'tools_news': None,
                'tools_social': None,
                # 消息清理节点（不发送进度更新）
                'Msg Clear Market': None,
                'Msg Clear Fundamentals': None,
                'Msg Clear News': None,
                'Msg Clear Social': None,
                # 研究员节点
                'Bull Researcher': "🐂 看涨研究员",
                'Bear Researcher': "🐻 看跌研究员",
                'Research Manager': "👔 研究经理",
                # 研究整合节点
                'Trader': "🧩 研究整合员汇总",
                # 风险评估节点
                'Risky Analyst': "🔥 激进风险评估",
                'Safe Analyst': "🛡️ 保守风险评估",
                'Neutral Analyst': "⚖️ 中性风险评估",
                'Risk Judge': "🎯 风险经理",
            }

            # 查找映射的消息
            message = node_mapping.get(node_name)

            if message is None:
                # None 表示跳过（工具节点、消息清理节点）
                logger.debug(f"⏭️ [Progress] 跳过节点: {node_name}")
                return

            if message:
                # 发送进度更新
                logger.info(f"📤 [Progress] 发送进度更新: {message}")
                progress_callback(message)
            else:
                # 未知节点，使用节点名称
                logger.warning(f"⚠️ [Progress] 未知节点: {node_name}")
                progress_callback(f"🔍 {node_name}")

        except Exception as e:
            logger.error(f"❌ 进度更新失败: {e}", exc_info=True)

    def _build_performance_data(self, node_timings: Dict[str, float], total_elapsed: float) -> Dict[str, Any]:
        """构建性能数据结构

        Args:
            node_timings: 每个节点的执行时间字典
            total_elapsed: 总执行时间

        Returns:
            性能数据字典
        """
        # 节点分类（注意：风险管理节点要先于分析师节点判断，因为它们也包含'Analyst'）
        analyst_nodes = {}
        tool_nodes = {}
        msg_clear_nodes = {}
        research_nodes = {}
        trader_nodes = {}
        risk_nodes = {}
        other_nodes = {}

        for node_name, elapsed in node_timings.items():
            # 优先匹配风险管理团队（因为它们也包含'Analyst'）
            if 'Risky' in node_name or 'Safe' in node_name or 'Neutral' in node_name or 'Risk Judge' in node_name:
                risk_nodes[node_name] = elapsed
            # 然后匹配分析师团队
            elif 'Analyst' in node_name:
                analyst_nodes[node_name] = elapsed
            # 工具节点
            elif node_name.startswith('tools_'):
                tool_nodes[node_name] = elapsed
            # 消息清理节点
            elif node_name.startswith('Msg Clear'):
                msg_clear_nodes[node_name] = elapsed
            # 研究团队
            elif 'Researcher' in node_name or 'Research Manager' in node_name:
                research_nodes[node_name] = elapsed
            # 交易团队
            elif 'Trader' in node_name:
                trader_nodes[node_name] = elapsed
            # 其他节点
            else:
                other_nodes[node_name] = elapsed

        # 计算统计数据
        slowest_node = max(node_timings.items(), key=lambda x: x[1]) if node_timings else (None, 0)
        fastest_node = min(node_timings.items(), key=lambda x: x[1]) if node_timings else (None, 0)
        avg_time = sum(node_timings.values()) / len(node_timings) if node_timings else 0

        return {
            "total_time": round(total_elapsed, 2),
            "total_time_minutes": round(total_elapsed / 60, 2),
            "node_count": len(node_timings),
            "average_node_time": round(avg_time, 2),
            "slowest_node": {
                "name": slowest_node[0],
                "time": round(slowest_node[1], 2)
            } if slowest_node[0] else None,
            "fastest_node": {
                "name": fastest_node[0],
                "time": round(fastest_node[1], 2)
            } if fastest_node[0] else None,
            "node_timings": {k: round(v, 2) for k, v in node_timings.items()},
            "category_timings": {
                "analyst_team": {
                    "nodes": {k: round(v, 2) for k, v in analyst_nodes.items()},
                    "total": round(sum(analyst_nodes.values()), 2),
                    "percentage": round(sum(analyst_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                },
                "tool_calls": {
                    "nodes": {k: round(v, 2) for k, v in tool_nodes.items()},
                    "total": round(sum(tool_nodes.values()), 2),
                    "percentage": round(sum(tool_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                },
                "message_clearing": {
                    "nodes": {k: round(v, 2) for k, v in msg_clear_nodes.items()},
                    "total": round(sum(msg_clear_nodes.values()), 2),
                    "percentage": round(sum(msg_clear_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                },
                "research_team": {
                    "nodes": {k: round(v, 2) for k, v in research_nodes.items()},
                    "total": round(sum(research_nodes.values()), 2),
                    "percentage": round(sum(research_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                },
                "trader_team": {
                    "nodes": {k: round(v, 2) for k, v in trader_nodes.items()},
                    "total": round(sum(trader_nodes.values()), 2),
                    "percentage": round(sum(trader_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                },
                "risk_management_team": {
                    "nodes": {k: round(v, 2) for k, v in risk_nodes.items()},
                    "total": round(sum(risk_nodes.values()), 2),
                    "percentage": round(sum(risk_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                },
                "other": {
                    "nodes": {k: round(v, 2) for k, v in other_nodes.items()},
                    "total": round(sum(other_nodes.values()), 2),
                    "percentage": round(sum(other_nodes.values()) / total_elapsed * 100, 1) if total_elapsed > 0 else 0
                }
            },
            "llm_config": {
                "provider": self.config.get('llm_provider', 'unknown'),
                "deep_think_model": self.config.get('deep_think_llm', 'unknown'),
                "quick_think_model": self.config.get('quick_think_llm', 'unknown')
            }
        }

    def _print_timing_summary(self, node_timings: Dict[str, float], total_elapsed: float):
        """打印详细的时间统计报告

        Args:
            node_timings: 每个节点的执行时间字典
            total_elapsed: 总执行时间
        """
        logger.info("🔍 [_print_timing_summary] 方法被调用")
        logger.info("🔍 [_print_timing_summary] node_timings 数量: " + str(len(node_timings)))
        logger.info("🔍 [_print_timing_summary] total_elapsed: " + str(total_elapsed))

        logger.info("=" * 80)
        logger.info("⏱️  分析性能统计报告")
        logger.info("=" * 80)

        # 节点分类（注意：风险管理节点要先于分析师节点判断，因为它们也包含'Analyst'）
        analyst_nodes = []
        tool_nodes = []
        msg_clear_nodes = []
        research_nodes = []
        trader_nodes = []
        risk_nodes = []
        other_nodes = []

        for node_name, elapsed in node_timings.items():
            # 优先匹配风险管理团队（因为它们也包含'Analyst'）
            if 'Risky' in node_name or 'Safe' in node_name or 'Neutral' in node_name or 'Risk Judge' in node_name:
                risk_nodes.append((node_name, elapsed))
            # 然后匹配分析师团队
            elif 'Analyst' in node_name:
                analyst_nodes.append((node_name, elapsed))
            # 工具节点
            elif node_name.startswith('tools_'):
                tool_nodes.append((node_name, elapsed))
            # 消息清理节点
            elif node_name.startswith('Msg Clear'):
                msg_clear_nodes.append((node_name, elapsed))
            # 研究团队
            elif 'Researcher' in node_name or 'Research Manager' in node_name:
                research_nodes.append((node_name, elapsed))
            # 交易团队
            elif 'Trader' in node_name:
                trader_nodes.append((node_name, elapsed))
            # 其他节点
            else:
                other_nodes.append((node_name, elapsed))

        # 打印分类统计
        def print_category(title: str, nodes: List[Tuple[str, float]]):
            if not nodes:
                return
            logger.info(f"\n📊 {title}")
            logger.info("-" * 80)
            total_category_time = sum(t for _, t in nodes)
            for node_name, elapsed in sorted(nodes, key=lambda x: x[1], reverse=True):
                percentage = (elapsed / total_elapsed * 100) if total_elapsed > 0 else 0
                logger.info(f"  • {node_name:40s} {elapsed:8.2f}秒  ({percentage:5.1f}%)")
            logger.info(f"  {'小计':40s} {total_category_time:8.2f}秒  ({total_category_time/total_elapsed*100:5.1f}%)")

        print_category("分析师团队", analyst_nodes)
        print_category("工具调用", tool_nodes)
        print_category("消息清理", msg_clear_nodes)
        print_category("研究团队", research_nodes)
        print_category("交易团队", trader_nodes)
        print_category("风险管理团队", risk_nodes)
        print_category("其他节点", other_nodes)

        # 打印总体统计
        logger.info("\n" + "=" * 80)
        logger.info(f"🎯 总执行时间: {total_elapsed:.2f}秒 ({total_elapsed/60:.2f}分钟)")
        logger.info(f"📈 节点总数: {len(node_timings)}")
        if node_timings:
            avg_time = sum(node_timings.values()) / len(node_timings)
            logger.info(f"⏱️  平均节点耗时: {avg_time:.2f}秒")
            slowest_node = max(node_timings.items(), key=lambda x: x[1])
            logger.info(f"🐌 最慢节点: {slowest_node[0]} ({slowest_node[1]:.2f}秒)")
            fastest_node = min(node_timings.items(), key=lambda x: x[1])
            logger.info(f"⚡ 最快节点: {fastest_node[0]} ({fastest_node[1]:.2f}秒)")

        # 打印LLM配置信息
        logger.info(f"\n🤖 LLM配置:")
        logger.info(f"  • 提供商: {self.config.get('llm_provider', 'unknown')}")
        logger.info(f"  • 深度思考模型: {self.config.get('deep_think_llm', 'unknown')}")
        logger.info(f"  • 快速思考模型: {self.config.get('quick_think_llm', 'unknown')}")
        logger.info("=" * 80)

    def _log_state(self, trade_date, final_state):
        """Log the final state to a JSON file."""
        # 使用 .get() 安全访问所有字段，支持用户只选择部分分析师的情况
        investment_debate = final_state.get("investment_debate_state", {})
        risk_debate = final_state.get("risk_debate_state", {})

        self.log_states_dict[str(trade_date)] = {
            "company_of_interest": final_state.get("company_of_interest", ""),
            "trade_date": final_state.get("trade_date", ""),
            "market_report": final_state.get("market_report", ""),
            "sentiment_report": final_state.get("sentiment_report", ""),
            "news_report": final_state.get("news_report", ""),
            "fundamentals_report": final_state.get("fundamentals_report", ""),
            "investment_debate_state": {
                "bull_history": investment_debate.get("bull_history", ""),
                "bear_history": investment_debate.get("bear_history", ""),
                "history": investment_debate.get("history", ""),
                "current_response": investment_debate.get("current_response", ""),
                "judge_decision": investment_debate.get("judge_decision", ""),
            },
            "trader_investment_decision": final_state.get("trader_investment_plan", ""),
            "risk_debate_state": {
                "risky_history": risk_debate.get("risky_history", ""),
                "safe_history": risk_debate.get("safe_history", ""),
                "neutral_history": risk_debate.get("neutral_history", ""),
                "history": risk_debate.get("history", ""),
                "judge_decision": risk_debate.get("judge_decision", ""),
            },
            "investment_plan": final_state.get("investment_plan", ""),
            "final_trade_decision": final_state.get("final_trade_decision", ""),
        }

        # Save to file
        directory = Path(f"eval_results/{self.ticker}/TradingAgentsStrategy_logs/")
        directory.mkdir(parents=True, exist_ok=True)

        with open(
            f"eval_results/{self.ticker}/TradingAgentsStrategy_logs/full_states_log.json",
            "w",
        ) as f:
            json.dump(self.log_states_dict, f, indent=4)

    def reflect_and_remember(self, returns_losses):
        """Reflect on decisions and update memory based on returns."""
        self.reflector.reflect_bull_researcher(
            self.curr_state, returns_losses, self.bull_memory
        )
        self.reflector.reflect_bear_researcher(
            self.curr_state, returns_losses, self.bear_memory
        )
        self.reflector.reflect_trader(
            self.curr_state, returns_losses, self.trader_memory
        )
        self.reflector.reflect_invest_judge(
            self.curr_state, returns_losses, self.invest_judge_memory
        )
        self.reflector.reflect_risk_manager(
            self.curr_state, returns_losses, self.risk_manager_memory
        )

    def process_signal(self, full_signal, stock_symbol=None):
        """Process a signal to extract the core decision."""
        return self.signal_processor.process_signal(full_signal, stock_symbol)
