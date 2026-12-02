"""⛔ 已废弃（v1.0 legacy）：旧版 Agent 包（market_analyst / bull_researcher 等）。

v3.0 起旧版 Agent 的执行入口已全部封堵；v2.0 新 Agent 位于 core/agents/。
请勿在新代码中使用本包导出；计划于 v4.0 删除。
详见 docs/99-archive/deprecated-features/legacy-agents-deprecation.md
"""

from .utils.agent_utils import Toolkit, create_msg_delete
from .utils.agent_states import AgentState, InvestDebateState, RiskDebateState
from .utils import memory as _legacy_memory_module

from .analysts.fundamentals_analyst import create_fundamentals_analyst
from .analysts.market_analyst import create_market_analyst
from .analysts.news_analyst import create_news_analyst
from .analysts.social_media_analyst import create_social_media_analyst
from .analysts.index_analyst import create_index_analyst
from .analysts.sector_analyst import create_sector_analyst

from .researchers.bear_researcher import create_bear_researcher
from .researchers.bull_researcher import create_bull_researcher

from .risk_mgmt.aggresive_debator import create_risky_debator
from .risk_mgmt.conservative_debator import create_safe_debator
from .risk_mgmt.neutral_debator import create_neutral_debator

from .managers.research_manager import create_research_manager
from .managers.risk_manager import create_risk_manager

from .trader.trader import create_trader

# 导入统一日志系统
from tradingagents.utils.logging_init import get_logger
logger = get_logger("default")

__all__ = [
    "Toolkit",
    "AgentState",
    "create_msg_delete",
    "InvestDebateState",
    "RiskDebateState",
    "create_bear_researcher",
    "create_bull_researcher",
    "create_research_manager",
    "create_fundamentals_analyst",
    "create_market_analyst",
    "create_neutral_debator",
    "create_news_analyst",
    "create_risky_debator",
    "create_risk_manager",
    "create_safe_debator",
    "create_social_media_analyst",
    "create_index_analyst",
    "create_sector_analyst",
    "create_trader",
]
