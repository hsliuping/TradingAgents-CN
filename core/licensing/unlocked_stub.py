"""
全量解锁门控（白盒审计：Pro 功能回迁 + 去除 License 认证）

背景：
    Pro 版通过 App Token / License 授权体系（LicenseInfo.plan / features）控制
    「特权凭证状态」的功能可见性。本次将 Pro 专属功能模块（app/pro/**）回迁到
    开源 Git 后，本模块作为门控的「无认证」替换实现：

    - 不做任何 App Token / License 在线验证，不发网络请求；
    - 所有已登录用户一律视为 ENTERPRISE 最高授权（is_pro=True, 全功能放行）；
    - 配额取 models.TIER_FEATURES[ENTERPRISE] 的全量值。

对外签名与 core.licensing.community_stub 完全一致，只是语义由「Free 档社区版」
改为「全量解锁（无认证）」：
    get_app_token / get_license_info / require_pro / require_feature / PRO_FEATURES
    LicenseInfo / LicenseService / get_license_service / FREE_ACCESS_FEATURES
    LicenseManager（core/licensing/__init__.py re-export）

注意：原始社区版 stub 保留不动（tests/unit/core/licensing/test_community_stub.py
仍验证社区版契约）；本模块是本次回迁解锁路径上的替换实现。
"""

import logging
from typing import Callable, Optional

from fastapi import Depends, Header

from app.routers.auth_db import get_current_user
from .community_stub import LicenseInfo
from .models import LicenseFeatures, LicenseTier, TIER_FEATURES

logger = logging.getLogger("core.licensing.unlocked_stub")


# =============================================================================
# 全量配额（ENTERPRISE 档）
# =============================================================================

UNLOCKED_TIER_FEATURES: LicenseFeatures = TIER_FEATURES[LicenseTier.ENTERPRISE]

FREE_ACCESS_FEATURES = {"portfolio_analysis", "trade_review"}

# Pro 版 app/core/permissions.py 的 PRO_FEATURES（v3.0.3 原样）
PRO_FEATURES: list[str] = [
    "advanced_courses",
    "email_notification",
    "watchlist_groups",
    "scheduled_analysis",
    "batch_analysis",
    "export_reports",
    "trading_plan_check",
    "workflow",
    "workflow_tools",
    "workflow_agents",
    "prompt_templates",
]


def _unlocked_license_info(email: str = "") -> LicenseInfo:
    """构造全量解锁的授权信息：ENTERPRISE 档、有效、无网络验证"""
    return LicenseInfo(
        email=email,
        plan="enterprise",
        is_valid=True,
        features=list(PRO_FEATURES),
        error_message=None,
    )


# =============================================================================
# 授权服务（无认证实现）
# =============================================================================

class UnlockedLicenseService:
    """全量解锁的授权服务：所有用户一律视为 ENTERPRISE，无任何验证"""

    FREE_ACCESS_FEATURES = FREE_ACCESS_FEATURES

    def get_available_servers(self) -> list[dict[str, str]]:
        return []

    def resolve_auth_server(self, auth_server: Optional[str] = None) -> str:
        return ""

    def get_base_url(self, auth_server: Optional[str] = None) -> str:
        return ""

    async def verify_app_token(self, token: str, auth_server: Optional[str] = None) -> LicenseInfo:
        """不验证 token：一律发放在效的 ENTERPRISE 授权"""
        logger.debug("解锁模式：跳过 App Token 验证，直接发放 ENTERPRISE 授权")
        return _unlocked_license_info()

    def is_pro(self, license_info: LicenseInfo) -> bool:
        """一律视为 PRO/ENTERPRISE 授权（去除认证）"""
        return True

    def has_feature(self, license_info: LicenseInfo, feature: str) -> bool:
        """一律放行（去除认证）"""
        return True

    def clear_cache(self, token: Optional[str] = None, auth_server: Optional[str] = None) -> None:
        pass


_license_service: Optional[UnlockedLicenseService] = None


def get_license_service() -> UnlockedLicenseService:
    """获取全量解锁授权服务实例（单例）"""
    global _license_service
    if _license_service is None:
        _license_service = UnlockedLicenseService()
    return _license_service


# =============================================================================
# FastAPI 路由依赖（同 app/core/permissions.py 入口签名）
# =============================================================================

async def get_app_token(
    x_app_token: Optional[str] = Header(None, alias="X-App-Token")
) -> Optional[str]:
    return x_app_token


async def get_license_info(
    app_token: Optional[str] = Depends(get_app_token),
    user: dict = Depends(get_current_user),
) -> LicenseInfo:
    """获取用户的授权信息（无认证：恒为 ENTERPRISE 全量授权）"""
    email = user.get("email", "") if isinstance(user, dict) else ""
    return _unlocked_license_info(email)


async def require_pro(
    license_info: LicenseInfo = Depends(get_license_info),
) -> LicenseInfo:
    """要求 PRO 权限的依赖（无认证：恒放行）"""
    return license_info


def require_feature(feature: str) -> Callable:
    """要求特定功能的依赖工厂（无认证：恒放行）"""

    async def _check_feature(
        license_info: LicenseInfo = Depends(get_license_info),
    ) -> LicenseInfo:
        return license_info

    return _check_feature


# =============================================================================
# 引擎侧许可证管理器（同 core/licensing/manager.py 的 LicenseManager 签名）
# =============================================================================

class UnlockedLicenseManager:
    """全量解锁的许可证管理器（单例）：恒为 ENTERPRISE 档 + 全量配额"""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @property
    def tier(self) -> LicenseTier:
        return LicenseTier.ENTERPRISE

    @property
    def is_valid(self) -> bool:
        return True

    @property
    def features(self) -> LicenseFeatures:
        return UNLOCKED_TIER_FEATURES

    def can_use_feature(self, feature_name: str) -> bool:
        return True

    def check_limit(self, limit_name: str, current_value: int) -> bool:
        return True

    def get_remaining(self, limit_name: str, current_value: int) -> int:
        return 999999

    def activate(self, license_key: str, prefer_online: bool = True) -> tuple[bool, Optional[str]]:
        return True, None

    def deactivate(self) -> None:
        pass


LicenseManager = UnlockedLicenseManager
