"""
配置管理API路由
"""

import logging
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel, Field

from app.routers.auth_db import get_current_user
from app.models.user import User
from app.models.config import (
    SystemConfigResponse, LLMConfigRequest, DataSourceConfigRequest,
    DatabaseConfigRequest, ConfigTestRequest, ConfigTestResponse,
    LLMConfig, DataSourceConfig, DatabaseConfig,
    LLMProvider, LLMProviderRequest, LLMProviderResponse,
    MarketCategory, MarketCategoryRequest, DataSourceGrouping,
    DataSourceGroupingRequest, DataSourceOrderRequest,
    ModelCatalog, ModelInfo
)
from app.services.config_service import config_service
from datetime import datetime
from app.utils.timezone import now_tz

from app.services.operation_log_service import log_operation
from app.models.operation_log import ActionType
from app.services.config_provider import provider as config_provider
from app.core.response import ok, fail
from app.utils.error_formatter import ErrorFormatter



router = APIRouter(prefix="/config", tags=["配置管理"])
logger = logging.getLogger("webapi")


def _reload_runtime_bridge(reason: str) -> None:
    """在配置更新后立即刷新桥接环境变量，避免运行时继续使用旧值。"""
    try:
        from app.core.config_bridge import reload_bridged_config

        reload_bridged_config()
        logger.info(f"🔄 已刷新运行时配置桥接: {reason}")
    except Exception as e:
        logger.warning(f"⚠️ 刷新运行时配置桥接失败（忽略）: {reason}, error={e}")


def _check_jdyun_mode_protected():
    """京东云模式下禁用大模型和数据源的增删改操作"""
    from app.core.jdyun import is_jdyun_mode
    if is_jdyun_mode():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="京东云合作版不支持修改大模型和数据源配置，请通过环境变量配置"
        )


# ===== 京东云合作版状态端点 =====

@router.get("/jdyun/status", summary="获取京东云配置状态")
async def get_jdyun_status(
    current_user: User = Depends(get_current_user)
):
    """获取京东云合作版的配置状态（不含敏感信息）"""
    from app.core.jdyun import get_jdyun_status as _get_status
    return _get_status()


# ===== Gateway 平台配置端点 =====

class GatewayConfigRequest(BaseModel):
    """Gateway 平台配置请求（通用字段 + 平台专属可选字段）"""
    app_id: Optional[str] = Field(None, description="平台 AppID（QQ / 飞书）")
    app_secret: Optional[str] = Field(None, description="平台 AppSecret")
    bot_secret: Optional[str] = Field(None, description="Webhook 签名密钥（QQ Bot 的 bot_secret）")
    connection_mode: str = Field(default="websocket", description="连接模式: webhook 或 websocket")
    enabled: bool = Field(default=True, description="是否启用")
    # 飞书专属
    verification_token: Optional[str] = Field(None, description="飞书事件订阅验证 Token")
    encrypt_key: Optional[str] = Field(None, description="飞书事件加密密钥")
    # 钉钉专属
    app_key: Optional[str] = Field(None, description="钉钉 AppKey")
    robot_code: Optional[str] = Field(None, description="钉钉机器人编码")


@router.get("/gateway/{platform}", summary="获取 Gateway 平台配置")
async def get_gateway_config(
    platform: str,
    current_user: dict = Depends(get_current_user)
):
    """获取指定 IM 平台的 Gateway 配置（如 QQ Bot 的 AppID / AppSecret）"""
    try:
        from app.core.database import get_mongo_db
        db = get_mongo_db()
        doc = await db.system_configs.find_one({"config_key": f"gateway_{platform}"})

        if platform == "feishu":
            empty = {"platform": platform, "app_id": "", "app_secret": "",
                     "verification_token": "", "encrypt_key": "",
                     "enabled": False, "configured": False}
        elif platform == "dingtalk":
            empty = {"platform": platform, "app_key": "", "app_secret": "",
                     "robot_code": "", "enabled": False, "configured": False}
        else:
            empty = {"platform": platform, "app_id": "", "app_secret": "",
                     "bot_secret": "", "connection_mode": "websocket",
                     "enabled": False, "configured": False}

        if not doc or not doc.get("config_value"):
            return ok(data=empty)

        cfg = doc["config_value"]
        result = {**empty, **{k: cfg[k] for k in cfg if k in empty}, "configured": True}
        result["enabled"] = cfg.get("enabled", True)
        return ok(data=result)
    except Exception as e:
        logger.error(f"❌ 获取 Gateway {platform} 配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/gateway/{platform}", summary="更新 Gateway 平台配置")
async def update_gateway_config(
    platform: str,
    req: GatewayConfigRequest,
    current_user: dict = Depends(get_current_user)
):
    """更新指定 IM 平台的 Gateway 配置，并热重载适配器"""
    try:
        from app.core.database import get_mongo_db
        db = get_mongo_db()

        if platform == "feishu":
            config_value = {
                "app_id": req.app_id or "",
                "app_secret": req.app_secret or "",
                "verification_token": req.verification_token or "",
                "encrypt_key": req.encrypt_key or "",
                "enabled": req.enabled,
            }
        elif platform == "dingtalk":
            config_value = {
                "app_key": req.app_key or "",
                "app_secret": req.app_secret or "",
                "robot_code": req.robot_code or "",
                "enabled": req.enabled,
            }
        else:
            config_value = {
                "app_id": req.app_id or "",
                "app_secret": req.app_secret or "",
                "bot_secret": req.bot_secret or "",
                "connection_mode": req.connection_mode,
                "enabled": req.enabled,
            }

        await db.system_configs.update_one(
            {"config_key": f"gateway_{platform}"},
            {"$set": {
                "config_key": f"gateway_{platform}",
                "config_value": config_value,
                "updated_at": now_tz(),
                "updated_by": str(current_user.get("user_id", "")),
            }},
            upsert=True,
        )

        has_credentials = req.enabled and req.app_secret
        if platform == "qq":
            has_credentials = has_credentials and req.app_id
        elif platform == "feishu":
            has_credentials = has_credentials and req.app_id
        elif platform == "dingtalk":
            has_credentials = has_credentials and req.app_key

        if has_credentials:
            try:
                from core.gateway.router import gateway_router
                if platform == "qq":
                    from core.gateway.adapters.qq import QQAdapter
                    adapter = QQAdapter(config=config_value)
                    gateway_router.register_adapter(adapter)
                    logger.info(f"✅ Gateway {platform} 适配器已热重载")
                    if req.connection_mode == "websocket":
                        await gateway_router.start_ws_client(config_value, db)
                        logger.info(f"✅ Gateway {platform} WebSocket 客户端已启动")
                    else:
                        await gateway_router.stop_ws_client()
                        logger.info(f"✅ Gateway {platform} 切换为 Webhook 模式")
                elif platform == "feishu":
                    from core.gateway.adapters.feishu import FeishuAdapter
                    adapter = FeishuAdapter(config=config_value)
                    gateway_router.register_adapter(adapter)
                    logger.info(f"✅ Gateway feishu 适配器已热重载")
                elif platform == "dingtalk":
                    from core.gateway.adapters.dingtalk import DingTalkAdapter
                    adapter = DingTalkAdapter(config=config_value)
                    gateway_router.register_adapter(adapter)
                    logger.info(f"✅ Gateway dingtalk 适配器已热重载")
            except Exception as reload_err:
                logger.warning(f"⚠️ Gateway {platform} 适配器热重载失败: {reload_err}")
        else:
            try:
                from core.gateway.router import gateway_router
                if platform == "qq":
                    await gateway_router.stop_ws_client()
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")

        await log_operation(
            user_id=str(current_user.get("user_id", current_user.get("id", ""))),
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action=f"更新 Gateway {platform} 配置",
            details={"platform": platform, "enabled": req.enabled},
        )

        return ok(message=f"Gateway {platform} 配置已保存")
    except Exception as e:
        logger.error(f"❌ 更新 Gateway {platform} 配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/gateway/{platform}/test", summary="测试 Gateway 平台连接")
async def test_gateway_connection(
    platform: str,
    current_user: dict = Depends(get_current_user)
):
    """使用已保存的凭证测试与 IM 平台的连接（获取 AccessToken 验证凭证有效性）"""
    try:
        from app.core.database import get_mongo_db
        db = get_mongo_db()
        doc = await db.system_configs.find_one({"config_key": f"gateway_{platform}"})
        if not doc:
            return fail(message=f"Gateway {platform} 尚未配置，请先保存配置")

        cfg = doc["config_value"]
        import httpx

        if platform == "qq":
            app_id = cfg.get("app_id", "")
            app_secret = cfg.get("app_secret", "")
            if not app_id or not app_secret:
                return fail(message="AppID 或 AppSecret 为空，请先完善配置")
            QQ_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(QQ_TOKEN_URL, json={
                    "appId": app_id,
                    "clientSecret": app_secret,
                })
            if resp.status_code == 200:
                data = resp.json()
                if "access_token" in data:
                    expires_in = data.get("expires_in", "unknown")
                    logger.info(f"✅ Gateway {platform} 连接测试成功，Token 有效期 {expires_in}s")
                    return ok(
                        data={"expires_in": expires_in},
                        message=f"连接成功！AccessToken 有效期 {expires_in} 秒",
                    )
                else:
                    err_msg = data.get("message", data.get("msg", str(data)))
                    return fail(message=f"凭证无效：{err_msg}")
            else:
                try:
                    err_data = resp.json()
                    err_msg = err_data.get("message", err_data.get("msg", resp.text))
                except Exception:
                    err_msg = resp.text
                return fail(message=f"QQ 平台返回 {resp.status_code}：{err_msg}")

        elif platform == "feishu":
            app_id = cfg.get("app_id", "")
            app_secret = cfg.get("app_secret", "")
            if not app_id or not app_secret:
                return fail(message="App ID 或 App Secret 为空，请先完善配置")
            FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(FEISHU_TOKEN_URL, json={
                    "app_id": app_id,
                    "app_secret": app_secret,
                })
            data = resp.json()
            if data.get("code") == 0 and data.get("tenant_access_token"):
                expire = data.get("expire", 7200)
                logger.info(f"✅ Gateway feishu 连接测试成功，Token 有效期 {expire}s")
                return ok(
                    data={"expires_in": expire},
                    message=f"飞书连接成功！Tenant Access Token 有效期 {expire} 秒",
                )
            else:
                err_msg = data.get("msg", str(data))
                return fail(message=f"飞书凭证无效：{err_msg}")

        elif platform == "dingtalk":
            app_key = cfg.get("app_key", "")
            app_secret = cfg.get("app_secret", "")
            if not app_key or not app_secret:
                return fail(message="AppKey 或 AppSecret 为空，请先完善配置")
            DINGTALK_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(DINGTALK_TOKEN_URL, json={
                    "appKey": app_key,
                    "appSecret": app_secret,
                })
            data = resp.json()
            if data.get("accessToken"):
                expire_in = data.get("expireIn", 7200)
                logger.info(f"✅ Gateway dingtalk 连接测试成功，Token 有效期 {expire_in}s")
                return ok(
                    data={"expires_in": expire_in},
                    message=f"钉钉连接成功！Access Token 有效期 {expire_in} 秒",
                )
            else:
                err_msg = data.get("message", data.get("msg", str(data)))
                return fail(message=f"钉钉凭证无效：{err_msg}")

        else:
            return fail(message=f"暂不支持测试 {platform} 平台连接")

    except httpx.TimeoutException:
        return fail(message="连接超时，请检查网络环境")
    except Exception as e:
        logger.error(f"❌ Gateway {platform} 连接测试失败: {e}")
        return fail(message=f"测试失败：{str(e)}")


# ===== 配置重载端点 =====

@router.post("/reload", summary="重新加载配置")
async def reload_config(current_user: dict = Depends(get_current_user)):
    """
    重新加载配置并桥接到环境变量

    用于配置更新后立即生效，无需重启服务
    """
    try:
        from app.core.config_bridge import reload_bridged_config

        success = reload_bridged_config()

        if success:
            await log_operation(
                user_id=str(current_user.get("user_id", "")),
                username=current_user.get("username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="重载配置",
                details={"action": "reload_config"},
                ip_address="",
                user_agent=""
            )

            return {
                "success": True,
                "message": "配置重载成功",
                "data": {
                    "reloaded_at": now_tz().isoformat()
                }
            }
        else:
            return {
                "success": False,
                "message": "配置重载失败，请查看日志"
            }
    except Exception as e:
        logger.error(f"配置重载失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"配置重载失败: {str(e)}"
        )


# ===== 方案A：敏感字段响应脱敏 & 请求清洗 =====
from copy import deepcopy

def _sanitize_llm_configs(items, providers_dict=None):
    """
    脱敏 LLM 配置，返回缩略的 API Key

    逻辑（与 has_valid_api_key 一致）：
    1. 如果模型配置中有有效的 API Key，返回缩略版本
    2. 如果模型配置中没有，尝试从厂家配置读取并返回缩略版本
    3. 如果厂家配置中也没有，尝试从环境变量读取并返回缩略版本
    4. 如果都没有，返回 None

    Args:
        items: LLM 配置列表
        providers_dict: 厂家配置字典 {provider_name: LLMProvider}，可选
    """
    try:
        from app.utils.api_key_utils import (
            is_valid_api_key,
            truncate_api_key,
            get_env_api_key_for_provider
        )

        result = []
        for item in items:
            try:
                data = item.model_dump()
                provider_name = data.get("provider", "")

                # 处理 API Key（按优先级检查）
                # 1. 检查模型配置中的 API Key
                model_key = data.get("api_key")
                if is_valid_api_key(model_key):
                    data["api_key"] = truncate_api_key(model_key)
                else:
                    # 2. 检查厂家配置中的 API Key
                    provider_key = None
                    if providers_dict and provider_name in providers_dict:
                        provider = providers_dict[provider_name]
                        provider_key = provider.api_key

                    if is_valid_api_key(provider_key):
                        data["api_key"] = truncate_api_key(provider_key)
                    else:
                        # 3. 检查环境变量中的 API Key
                        env_key = get_env_api_key_for_provider(provider_name)
                        if env_key:
                            data["api_key"] = truncate_api_key(env_key)
                        else:
                            data["api_key"] = None

                result.append(LLMConfig(**data))
            except Exception as e:
                # 🔥 容错处理：如果某个配置处理失败（比如模型目录中已删除），跳过该配置
                logger.warning(f"⚠️ 处理LLM配置失败，跳过: {item.model_dump() if hasattr(item, 'model_dump') else item}, 错误: {e}")
                continue

        return result
    except Exception as e:
        logger.error(f"❌ 脱敏 LLM 配置失败: {e}")
        return items

def _sanitize_datasource_configs(items):
    """
    脱敏数据源配置，返回缩略的 API Key

    逻辑：
    1. 如果数据库中有有效的 API Key，返回缩略版本
    2. 如果数据库中没有，尝试从环境变量读取并返回缩略版本
    3. 如果都没有，返回 None
    """
    try:
        from app.utils.api_key_utils import (
            is_valid_api_key,
            truncate_api_key,
            get_env_api_key_for_datasource
        )

        result = []
        for item in items:
            data = item.model_dump()

            # 处理 API Key
            db_key = data.get("api_key")
            if is_valid_api_key(db_key):
                # 数据库中有有效的 API Key，返回缩略版本
                data["api_key"] = truncate_api_key(db_key)
            else:
                # 数据库中没有有效的 API Key，尝试从环境变量读取
                ds_type = data.get("type")
                if isinstance(ds_type, str):
                    env_key = get_env_api_key_for_datasource(ds_type)
                    if env_key:
                        # 环境变量中有有效的 API Key，返回缩略版本
                        data["api_key"] = truncate_api_key(env_key)
                    else:
                        data["api_key"] = None
                else:
                    data["api_key"] = None

            # 处理 API Secret（同样的逻辑）
            db_secret = data.get("api_secret")
            if is_valid_api_key(db_secret):
                data["api_secret"] = truncate_api_key(db_secret)
            else:
                data["api_secret"] = None

            result.append(DataSourceConfig(**data))

        return result
    except Exception as e:
        print(f"⚠️ 脱敏数据源配置失败: {e}")
        return items

def _sanitize_database_configs(items):
    try:
        return [DatabaseConfig(**{**i.model_dump(), "password": None}) for i in items]
    except Exception:
        return items

def _sanitize_kv(d: Dict[str, Any]) -> Dict[str, Any]:
    """对字典中的可能敏感键进行脱敏（仅用于响应）。"""
    try:
        if not isinstance(d, dict):
            return d
        sens_patterns = ("key", "secret", "password", "token", "client_secret")
        redacted = {}
        for k, v in d.items():
            if isinstance(k, str) and any(p in k.lower() for p in sens_patterns):
                redacted[k] = None
            else:
                redacted[k] = v
        return redacted
    except Exception:
        return d




class SetDefaultRequest(BaseModel):
    """设置默认配置请求"""
    name: str


class FetchProviderModelsRequest(BaseModel):
    """获取厂家模型列表请求"""
    filters: Optional[Dict[str, Any]] = Field(default=None, description="可选的模型筛选参数")
    api_key: Optional[str] = Field(default=None, description="直接指定 API Key（向导测试连接用，无需先保存厂家）")
    base_url: Optional[str] = Field(default=None, description="直接指定 API 基础地址（同上）")


@router.get("/system", response_model=SystemConfigResponse)
async def get_system_config(
    current_user: User = Depends(get_current_user)
):
    """获取系统配置"""
    try:
        config = await config_service.get_system_config()
        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="系统配置不存在"
            )

        # 获取厂家配置，用于脱敏 API Key
        providers = await config_service.get_llm_providers()
        providers_dict = {p.name: p for p in providers}

        return SystemConfigResponse(
            config_name=config.config_name,
            config_type=config.config_type,
            llm_configs=_sanitize_llm_configs(config.llm_configs, providers_dict),
            default_llm=config.default_llm,
            data_source_configs=_sanitize_datasource_configs(config.data_source_configs),
            database_configs=_sanitize_database_configs(config.database_configs),
            system_settings=_sanitize_kv(config.system_settings),
            created_at=config.created_at,
            updated_at=config.updated_at,
            version=config.version,
            is_active=config.is_active
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取系统配置失败: {str(e)}"
        )


# ========== 大模型厂家管理 ==========

@router.get("/llm/providers", response_model=List[LLMProviderResponse])
async def get_llm_providers(
    current_user: User = Depends(get_current_user)
):
    """获取所有大模型厂家"""
    try:
        from app.utils.api_key_utils import (
            is_valid_api_key,
            truncate_api_key,
            get_env_api_key_for_provider
        )

        providers = await config_service.get_llm_providers()
        result = []

        for provider in providers:
            # 处理 API Key：优先使用数据库配置，如果数据库没有则检查环境变量
            db_key_valid = is_valid_api_key(provider.api_key)
            if db_key_valid:
                # 数据库中有有效的 API Key，返回缩略版本
                api_key_display = truncate_api_key(provider.api_key)
            else:
                # 数据库中没有有效的 API Key，尝试从环境变量读取
                env_key = get_env_api_key_for_provider(provider.name)
                if env_key:
                    # 环境变量中有有效的 API Key，返回缩略版本
                    api_key_display = truncate_api_key(env_key)
                else:
                    api_key_display = None

            # 处理 API Secret（同样的逻辑）
            db_secret_valid = is_valid_api_key(provider.api_secret)
            if db_secret_valid:
                api_secret_display = truncate_api_key(provider.api_secret)
            else:
                # 注意：API Secret 通常不在环境变量中，所以这里只检查数据库
                api_secret_display = None

            result.append(
                LLMProviderResponse(
                    id=str(provider.id),
                    name=provider.name,
                    display_name=provider.display_name,
                    description=provider.description,
                    website=provider.website,
                    api_doc_url=provider.api_doc_url,
                    logo_url=provider.logo_url,
                    is_active=provider.is_active,
                    supported_features=provider.supported_features,
                    default_base_url=provider.default_base_url,
                    embedding_model=provider.embedding_model,  # 🔥 新增：返回 embedding_model
                    test_model=provider.test_model,  # 🔥 新增：返回 test_model
                    # 返回缩略的 API Key（前6位 + "..." + 后6位）
                    api_key=api_key_display,
                    api_secret=api_secret_display,
                    extra_config={
                        **provider.extra_config,
                        "has_api_key": bool(api_key_display),
                        "has_api_secret": bool(api_secret_display)
                    },
                    created_at=provider.created_at,
                    updated_at=provider.updated_at
                )
            )

        return result
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取厂家列表失败: {str(e)}"
        )


@router.post("/llm/providers", response_model=dict)
async def add_llm_provider(
    request: LLMProviderRequest,
    current_user: User = Depends(get_current_user)
):
    """添加大模型厂家"""
    _check_jdyun_mode_protected()
    try:
        from app.utils.api_key_utils import should_skip_api_key_update

        provider_data = request.model_dump()

        # 🔥 修改：处理 API Key 的添加逻辑（与更新逻辑保持一致）
        # 1. 如果 API Key 是空字符串，表示用户想不设置密钥 → 保存空字符串
        # 2. 如果 API Key 是占位符或截断的密钥（如 "sk-99054..."），则删除该字段（不设置）
        # 3. 如果 API Key 是有效的完整密钥，则保存
        if 'api_key' in provider_data:
            api_key = provider_data.get('api_key', '')
            # 如果应该跳过（占位符或截断的密钥），则删除该字段（不设置）
            if should_skip_api_key_update(api_key):
                del provider_data['api_key']
            # 如果是空字符串，保留（表示不设置密钥）
            # 如果是有效的完整密钥，保留（表示设置密钥）

        # 处理 API Secret（同样的逻辑）
        if 'api_secret' in provider_data:
            api_secret = provider_data.get('api_secret', '')
            if should_skip_api_key_update(api_secret):
                del provider_data['api_secret']

        provider = LLMProvider(**provider_data)
        provider_id = await config_service.add_llm_provider(provider)

        # 审计日志（忽略异常）
        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="add_llm_provider",
                details={"provider_id": str(provider_id), "name": request.name},
                success=True,
            )
        except Exception as e:
            logger.warning(f"[config] 操作失败: {e}")

        _reload_runtime_bridge(f"add_llm_provider:{request.name}")

        return {
            "success": True,
            "message": "厂家添加成功",
            "data": {"id": str(provider_id)}
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加厂家失败: {str(e)}"
        )


@router.put("/llm/providers/{provider_id}", response_model=dict)
async def update_llm_provider(
    provider_id: str,
    request: LLMProviderRequest,
    current_user: User = Depends(get_current_user)
):
    _check_jdyun_mode_protected()
    """更新大模型厂家"""
    try:
        from app.utils.api_key_utils import should_skip_api_key_update

        update_data = request.model_dump(exclude_unset=True)

        # 🔥 修改：处理 API Key 的更新逻辑
        # 1. 如果 API Key 是空字符串，表示用户想清空密钥 → 保存空字符串
        # 2. 如果 API Key 是占位符或截断的密钥（如 "sk-99054..."），则删除该字段（不更新）
        # 3. 如果 API Key 是有效的完整密钥，则更新
        if 'api_key' in update_data:
            api_key = update_data.get('api_key', '')
            # 如果应该跳过更新（占位符或截断的密钥），则删除该字段
            if should_skip_api_key_update(api_key):
                del update_data['api_key']
            # 如果是空字符串，保留（表示清空）
            # 如果是有效的完整密钥，保留（表示更新）

        if 'api_secret' in update_data:
            api_secret = update_data.get('api_secret', '')
            # 同样的逻辑处理 API Secret
            if should_skip_api_key_update(api_secret):
                del update_data['api_secret']

        success = await config_service.update_llm_provider(provider_id, update_data)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="update_llm_provider",
                    details={"provider_id": provider_id, "changed_keys": list(request.model_dump().keys())},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")

            _reload_runtime_bridge(f"update_llm_provider:{provider_id}")

            return {
                "success": True,
                "message": "厂家更新成功",
                "data": {}
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="厂家不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新厂家失败: {str(e)}"
        )


@router.delete("/llm/providers/{provider_id}", response_model=dict)
async def delete_llm_provider(
    provider_id: str,
    current_user: User = Depends(get_current_user)
):
    """删除大模型厂家"""
    _check_jdyun_mode_protected()
    try:
        success = await config_service.delete_llm_provider(provider_id)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="delete_llm_provider",
                    details={"provider_id": provider_id},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {
                "success": True,
                "message": "厂家删除成功",
                "data": {}
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="厂家不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除厂家失败: {str(e)}"
        )


@router.patch("/llm/providers/{provider_id}/toggle", response_model=dict)
async def toggle_llm_provider(
    provider_id: str,
    request: dict,
    current_user: User = Depends(get_current_user)
):
    """切换大模型厂家状态"""
    try:
        is_active = request.get("is_active", True)
        success = await config_service.toggle_llm_provider(provider_id, is_active)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="toggle_llm_provider",
                    details={"provider_id": provider_id, "is_active": bool(is_active)},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {
                "success": True,
                "message": f"厂家已{'启用' if is_active else '禁用'}",
                "data": {}
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="厂家不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"切换厂家状态失败: {str(e)}"
        )


@router.post("/llm/providers/{provider_id}/fetch-models", response_model=dict)
async def fetch_provider_models(
    provider_id: str,
    request: Optional[FetchProviderModelsRequest] = None,
    current_user: User = Depends(get_current_user)
):
    """从厂家 API 获取模型列表

    请求体可带 api_key / base_url：向导「测试连接」场景下厂家尚未落库，
    直接直连用户刚填的 Key 与地址，无需先保存厂家配置。
    """
    try:
        filters = request.model_dump(exclude_none=True) if request else None
        api_key_override = filters.pop("api_key", None) if filters else None
        base_url_override = filters.pop("base_url", None) if filters else None
        filters = filters or None
        result = await config_service.fetch_provider_models(
            provider_id,
            filters,
            api_key_override=api_key_override,
            base_url_override=base_url_override,
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"获取模型列表失败: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取模型列表失败: {str(e)}"
        )


@router.post("/llm/providers/migrate-env", response_model=dict)
async def migrate_env_to_providers(
    current_user: User = Depends(get_current_user)
):
    """将环境变量配置迁移到厂家管理"""
    try:
        result = await config_service.migrate_env_to_providers()
        # 审计日志（忽略异常）
        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="migrate_env_to_providers",
                details={
                    "migrated_count": result.get("migrated_count", 0),
                    "skipped_count": result.get("skipped_count", 0)
                },
                success=bool(result.get("success", False)),
            )
        except Exception as e:
            logger.warning(f"[config] 操作失败: {e}")

        return {
            "success": result["success"],
            "message": result["message"],
            "data": {
                "migrated_count": result.get("migrated_count", 0),
                "skipped_count": result.get("skipped_count", 0)
            }
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"环境变量迁移失败: {str(e)}"
        )


@router.post("/llm/providers/init-aggregators", response_model=dict)
async def init_aggregator_providers(
    current_user: User = Depends(get_current_user)
):
    """初始化聚合渠道厂家配置（302.AI、OpenRouter等）"""
    try:
        result = await config_service.init_aggregator_providers()

        # 审计日志（忽略异常）
        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="init_aggregator_providers",
                details={
                    "added_count": result.get("added", 0),
                    "skipped_count": result.get("skipped", 0)
                },
                success=bool(result.get("success", False)),
            )
        except Exception as e:
            logger.warning(f"[config] 操作失败: {e}")

        return {
            "success": result["success"],
            "message": result["message"],
            "data": {
                "added_count": result.get("added", 0),
                "skipped_count": result.get("skipped", 0)
            }
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"初始化聚合渠道失败: {str(e)}"
        )


@router.get("/llm/providers/embedding", response_model=List[dict])
async def get_embedding_providers(
    current_user: User = Depends(get_current_user)
):
    """获取所有支持 embedding 的厂家和模型列表"""
    try:
        result = await config_service.get_embedding_providers()
        return result
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取 Embedding 厂家列表失败: {str(e)}"
        )


@router.post("/llm/providers/{provider_id}/test", response_model=dict)
async def test_provider_api(
    provider_id: str,
    payload: Optional[dict] = None,
    current_user: User = Depends(get_current_user)
):
    """测试厂家API密钥（payload 可携带表单未保存的凭据/测试模型）"""
    try:
        logger.info(f"🧪 收到API测试请求 - provider_id: {provider_id}")
        overrides = None
        if payload:
            overrides = {
                key: str(payload.get(key)).strip()
                for key in ("api_key", "base_url", "test_model", "display_name")
                if payload.get(key)
            }
        result = await config_service.test_provider_api(provider_id, overrides=overrides)
        logger.info(f"🧪 API测试结果: {result}")
        return result
    except Exception as e:
        logger.error(f"测试厂家API失败: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"测试厂家API失败: {str(e)}"
        )


# ========== 大模型配置管理 ==========

@router.post("/llm", response_model=dict)
async def add_llm_config(
    request: LLMConfigRequest,
    current_user: User = Depends(get_current_user)
):
    """添加或更新大模型配置"""
    _check_jdyun_mode_protected()
    try:
        logger.info(f"🔧 添加/更新大模型配置开始")
        logger.info(f"📊 请求数据: {request.model_dump()}")
        logger.info(f"🏷️ 厂家: {request.provider}, 模型: {request.model_name}")

        # 创建LLM配置
        llm_config_data = request.model_dump()
        logger.info(f"📋 原始配置数据: {llm_config_data}")

        # 🔥 方案1：不要自动从厂家配置复制 API Key 到模型配置
        # 原因：
        # 1. 模型配置中的 API Key 会成为"快照"，不会随厂家配置更新而更新
        # 2. 优先级：模型配置 > 厂家配置 > 环境变量，导致旧值一直被使用
        # 3. 前端不提供 API Key 输入框，用户无法通过界面更新模型配置中的 API Key
        #
        # 新逻辑：
        # - 模型配置中的 api_key 字段始终保持为空字符串或 None
        # - 系统运行时会自动从厂家配置或环境变量获取 API Key
        # - 这样更新厂家配置的 API Key 后，所有使用该厂家的模型都会立即生效

        # 清空 API Key（无论前端是否传入）
        llm_config_data['api_key'] = ""
        logger.info(f"🔑 模型配置的 api_key 已设置为空（将从厂家配置或环境变量获取）")


        # 尝试创建LLMConfig对象
        try:
            llm_config = LLMConfig(**llm_config_data)
            logger.info(f"✅ LLMConfig对象创建成功")
        except Exception as e:
            logger.error(f"❌ LLMConfig对象创建失败: {e}")
            logger.error(f"📋 失败的数据: {llm_config_data}")
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"配置数据验证失败: {str(e)}"
            )

        # 保存配置
        success = await config_service.update_llm_config(llm_config)

        if success:
            logger.info(f"✅ 大模型配置更新成功: {llm_config.provider}/{llm_config.model_name}")

            # 同步定价配置到 tradingagents
            try:
                from app.core.config_bridge import sync_pricing_config_now
                sync_pricing_config_now()
                logger.info(f"✅ 定价配置已同步到 tradingagents")
            except Exception as e:
                logger.warning(f"⚠️  同步定价配置失败: {e}")

            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="update_llm_config",
                    details={"provider": llm_config.provider, "model_name": llm_config.model_name},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "大模型配置更新成功", "model_name": llm_config.model_name}
        else:
            logger.error(f"❌ 大模型配置保存失败")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="大模型配置更新失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 添加大模型配置异常: {e}")
        import traceback
        logger.error(f"📋 异常堆栈: {traceback.format_exc()}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加大模型配置失败: {str(e)}"
        )


@router.post("/datasource", response_model=dict)
async def add_data_source_config(
    request: DataSourceConfigRequest,
    current_user: User = Depends(get_current_user)
):
    """添加数据源配置"""
    _check_jdyun_mode_protected()
    try:
        # 开源版本：所有用户都可以修改配置

        # 获取当前配置
        config = await config_service.get_system_config()
        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="系统配置不存在"
            )

        # 添加新的数据源配置
        # 🔥 修改：支持保存 API Key（与大模型厂家管理逻辑一致）
        from app.utils.api_key_utils import should_skip_api_key_update, is_valid_api_key

        _req = request.model_dump()

        # 处理 API Key
        if 'api_key' in _req:
            api_key = _req.get('api_key', '')
            # 如果是占位符或截断的密钥，清空该字段
            if should_skip_api_key_update(api_key):
                _req['api_key'] = ""
            # 如果是空字符串，保留（表示使用环境变量）
            elif api_key == '':
                _req['api_key'] = ''
            # 如果是新输入的密钥，必须验证有效性
            elif not is_valid_api_key(api_key):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="API Key 无效：长度必须至少 5 个字符，且不能是占位符"
                )
            # 有效的完整密钥，保留

        # 处理 API Secret
        if 'api_secret' in _req:
            api_secret = _req.get('api_secret', '')
            if should_skip_api_key_update(api_secret):
                _req['api_secret'] = ""
            # 如果是空字符串，保留
            elif api_secret == '':
                _req['api_secret'] = ''
            # 如果是新输入的密钥，必须验证有效性
            elif not is_valid_api_key(api_secret):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="API Secret 无效：长度必须至少 5 个字符，且不能是占位符"
                )

        ds_config = DataSourceConfig(**_req)
        config.data_source_configs.append(ds_config)

        success = await config_service.save_system_config(config)
        if success:
            # 🆕 自动创建数据源分组关系
            market_categories = _req.get('market_categories', [])
            if market_categories:
                for category_id in market_categories:
                    try:
                        grouping = DataSourceGrouping(
                            data_source_name=ds_config.name,
                            market_category_id=category_id,
                            priority=ds_config.priority,
                            enabled=ds_config.enabled
                        )
                        await config_service.add_datasource_to_category(grouping)
                    except Exception as e:
                        # 如果分组已存在或其他错误，记录但不影响主流程
                        logger.warning(f"自动创建数据源分组失败: {str(e)}")

            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="add_data_source_config",
                    details={"name": ds_config.name, "market_categories": market_categories},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "数据源配置添加成功", "name": ds_config.name}
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="数据源配置添加失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加数据源配置失败: {str(e)}"
        )


@router.post("/database", response_model=dict)
async def add_database_config(
    request: DatabaseConfigRequest,
    current_user: User = Depends(get_current_user)
):
    """添加数据库配置"""
    try:
        # 开源版本：所有用户都可以修改配置

        # 获取当前配置
        config = await config_service.get_system_config()
        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="系统配置不存在"
            )

        # 添加新的数据库配置（方案A：清洗敏感字段）
        _req = request.model_dump()
        _req['password'] = ""
        db_config = DatabaseConfig(**_req)
        config.database_configs.append(db_config)

        success = await config_service.save_system_config(config)
        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="add_database_config",
                    details={"name": db_config.name},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "数据库配置添加成功", "name": db_config.name}
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="数据库配置添加失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加数据库配置失败: {str(e)}"
        )


@router.post("/test", response_model=ConfigTestResponse)
async def test_config(
    request: ConfigTestRequest,
    current_user: User = Depends(get_current_user)
):
    """测试配置连接"""
    try:
        if request.config_type == "llm":
            llm_config = LLMConfig(**request.config_data)
            result = await config_service.test_llm_config(llm_config)
        elif request.config_type == "datasource":
            ds_config = DataSourceConfig(**request.config_data)
            result = await config_service.test_data_source_config(ds_config)
        elif request.config_type == "database":
            db_config = DatabaseConfig(**request.config_data)
            result = await config_service.test_database_config(db_config)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="不支持的配置类型"
            )

        return ConfigTestResponse(**result)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"测试配置失败：{ErrorFormatter.format_user_message(str(e))}"
        )


class ProxyTestRequest(BaseModel):
    """代理测试请求"""
    http_proxy: str = ""
    https_proxy: str = ""


def _normalize_proxy_url(proxy: str) -> str:
    """规范化代理地址，确保有协议前缀"""
    if not proxy:
        return proxy
    proxy = proxy.strip()
    # 如果没有协议前缀，默认添加 http://
    if not proxy.startswith(('http://', 'https://', 'socks5://', 'socks4://')):
        proxy = f"http://{proxy}"
    return proxy


@router.post("/test-proxy", response_model=dict)
async def test_proxy_connection(
    request: ProxyTestRequest,
    current_user: User = Depends(get_current_user)
):
    """测试代理连接"""
    import time
    import requests

    start_time = time.time()

    try:
        # 使用 Google 作为测试目标（需要代理才能访问）
        test_url = "https://www.google.com"

        proxies = {}
        if request.http_proxy:
            proxies["http"] = _normalize_proxy_url(request.http_proxy)
        if request.https_proxy:
            proxies["https"] = _normalize_proxy_url(request.https_proxy)

        if not proxies:
            return fail(message="请至少配置一个代理地址", data={"response_time": time.time() - start_time})

        logger.info(f"🔍 测试代理连接: {proxies}")

        response = requests.get(
            test_url,
            proxies=proxies,
            timeout=10,
            allow_redirects=True
        )

        response_time = time.time() - start_time

        if response.status_code == 200:
            logger.info(f"✅ 代理连接测试成功 (耗时: {response_time:.2f}s)")
            return ok(data={"response_time": response_time}, message="代理连接正常")
        else:
            logger.warning(f"⚠️ 代理连接返回非200状态: {response.status_code}")
            return fail(message=f"代理连接返回状态码: {response.status_code}", data={"response_time": response_time})

    except requests.exceptions.ProxyError as e:
        logger.error(f"❌ 代理连接错误: {e}")
        return fail(message="代理连接失败: 无法连接到代理服务器", data={"response_time": time.time() - start_time})
    except requests.exceptions.ConnectTimeout:
        logger.error("❌ 代理连接超时")
        return fail(message="代理连接超时", data={"response_time": time.time() - start_time})
    except requests.exceptions.ConnectionError as e:
        logger.error(f"❌ 连接错误: {e}")
        return fail(message="连接失败: 请检查代理地址是否正确", data={"response_time": time.time() - start_time})
    except Exception as e:
        logger.error(f"❌ 代理测试失败: {e}")
        return fail(message=f"测试失败: {str(e)}", data={"response_time": time.time() - start_time})


@router.post("/database/{db_name}/test", response_model=ConfigTestResponse)
async def test_saved_database_config(
    db_name: str,
    current_user: dict = Depends(get_current_user)
):
    """测试已保存的数据库配置（从数据库中获取完整配置包括密码）"""
    try:
        logger.info(f"🧪 测试已保存的数据库配置: {db_name}")

        # 从数据库获取完整的系统配置
        config = await config_service.get_system_config()
        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="系统配置不存在"
            )

        # 查找指定的数据库配置
        db_config = None
        for db in config.database_configs:
            if db.name == db_name:
                db_config = db
                break

        if not db_config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"数据库配置 '{db_name}' 不存在"
            )

        logger.info(f"✅ 找到数据库配置: {db_config.name} ({db_config.type})")
        logger.info(f"📍 连接信息: {db_config.host}:{db_config.port}")
        logger.info(f"🔐 用户名: {db_config.username or '(无)'}")
        logger.info(f"🔐 密码: {'***' if db_config.password else '(无)'}")

        # 使用完整配置进行测试
        result = await config_service.test_database_config(db_config)

        return ConfigTestResponse(**result)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 测试数据库配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"测试数据库配置失败: {str(e)}"
        )


@router.get("/llm", response_model=List[LLMConfig])
async def get_llm_configs(
    current_user: User = Depends(get_current_user)
):
    """获取所有大模型配置（只返回有有效 API Key 的模型）"""
    try:
        from app.utils.api_key_utils import has_valid_api_key

        logger.info("开始获取大模型配置...")
        config = await config_service.get_system_config()

        if not config:
            logger.warning("系统配置为空，返回空列表")
            return []

        logger.info(f"系统配置存在，大模型配置数量: {len(config.llm_configs)}")

        # 如果没有大模型配置，创建一些示例配置
        if not config.llm_configs:
            logger.info("没有大模型配置，创建示例配置...")
            # 这里可以根据已有的厂家创建示例配置
            # 暂时返回空列表，让前端显示"暂无配置"

        # 获取所有供应商信息，用于过滤被禁用供应商的模型
        providers = await config_service.get_llm_providers()
        active_provider_names = {p.name for p in providers if p.is_active}

        # 构建厂家字典，用于检查 API Key
        providers_dict = {p.name: p for p in providers}

        # 过滤条件：
        # 1. 模型必须启用（enabled=True）
        # 2. 供应商必须启用（is_active=True）
        # 3. 必须有有效的 API Key（模型配置、厂家配置或环境变量中至少有一个）
        filtered_configs = [
            llm_config for llm_config in config.llm_configs
            if llm_config.enabled
            and llm_config.provider in active_provider_names
            and has_valid_api_key(llm_config, providers_dict)
        ]

        logger.info(f"过滤后的大模型配置数量: {len(filtered_configs)} (原始: {len(config.llm_configs)})")
        logger.info(f"   - 过滤掉的模型数量: {len(config.llm_configs) - len(filtered_configs)}")

        return _sanitize_llm_configs(filtered_configs, providers_dict)
    except Exception as e:
        logger.error(f"获取大模型配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取大模型配置失败: {str(e)}"
        )


@router.delete("/llm/{provider}/{model_name}")
async def delete_llm_config(
    provider: str,
    model_name: str,
    current_user: User = Depends(get_current_user)
):
    """删除大模型配置"""
    _check_jdyun_mode_protected()
    try:
        logger.info(f"🗑️ 删除大模型配置请求 - provider: {provider}, model_name: {model_name}")
        success = await config_service.delete_llm_config(provider, model_name)

        if success:
            logger.info(f"✅ 大模型配置删除成功 - {provider}/{model_name}")

            # 同步定价配置到 tradingagents
            try:
                from app.core.config_bridge import sync_pricing_config_now
                sync_pricing_config_now()
                logger.info(f"✅ 定价配置已同步到 tradingagents")
            except Exception as e:
                logger.warning(f"⚠️  同步定价配置失败: {e}")

            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="delete_llm_config",
                    details={"provider": provider, "model_name": model_name},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "大模型配置删除成功"}
        else:
            logger.warning(f"⚠️ 未找到大模型配置 - {provider}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="大模型配置不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 删除大模型配置异常 - {provider}/{model_name}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除大模型配置失败: {str(e)}"
        )


@router.post("/llm/set-default")
async def set_default_llm(
    request: SetDefaultRequest,
    current_user: User = Depends(get_current_user)
):
    """设置默认大模型"""
    try:
        success = await config_service.set_default_llm(request.name)
        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="set_default_llm",
                    details={"name": request.name},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "默认大模型设置成功", "default_llm": request.name}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="指定的大模型不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"设置默认大模型失败: {str(e)}"
        )


class BatchImportRequest(BaseModel):
    providers: List[str] = Field(default=[], description="要导入的厂家列表，为空则导入所有已配置API密钥的厂家")


class LLMOnboardingRequest(BaseModel):
    """一键接入请求（issue #785）

    把「厂家管理 → 模型目录 → 大模型配置 → 系统设置」四步合并成一次请求。
    """
    name: str = Field(..., description="厂家唯一标识，仅小写字母/数字/_/-")
    display_name: Optional[str] = Field(None, description="显示名称，缺省用 name")
    api_key: Optional[str] = Field(None, description="API Key。留空则沿用该厂家已保存的密钥（新建厂家时必须填写）")
    base_url: str = Field(..., description="OpenAI 兼容 API 基础地址，如 https://api.example.com/v1")
    description: Optional[str] = Field("", description="厂家说明")
    embedding_model: Optional[str] = Field(None, description="Embedding 模型名（可选）")
    test_model: Optional[str] = Field(None, description="连接测试用的模型名（可选）")
    api_secret: Optional[str] = Field(None, description="部分厂家需要（可选）")
    is_aggregator: bool = Field(False, description="是否为聚合渠道（可选）")
    supported_features: List[str] = Field(default_factory=lambda: ["chat"], description="支持的功能标签")
    currency: str = Field("CNY", description="定价货币单位")
    models: Optional[List[str]] = Field(None, description="要导入的模型名列表，为空则导入拉取到的全部")
    quick_analysis_model: Optional[str] = Field(None, description="设为默认快速分析模型（可选）")
    deep_analysis_model: Optional[str] = Field(None, description="设为默认深度分析模型（可选）")


@router.post("/llm/onboarding", response_model=dict)
async def onboard_llm_provider(
    request: LLMOnboardingRequest,
    current_user: User = Depends(get_current_user),
):
    """一键接入大模型服务：保存厂家 → 拉取模型 → 勾选导入 → 设置默认（issue #785）"""
    try:
        result = await config_service.onboard_llm_provider(request.model_dump())

        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="onboard_llm_provider",
                details={
                    "provider": request.name,
                    "imported": result.get("imported"),
                    "skipped": result.get("skipped"),
                    "success": result.get("success"),
                },
                success=bool(result.get("success")),
            )
        except Exception:
            pass

        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"一键接入大模型服务失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"一键接入失败: {str(e)}"
        )


@router.post("/llm/batch-import", response_model=dict)
async def batch_import_llm_configs(
    request: BatchImportRequest = BatchImportRequest(),
    current_user: User = Depends(get_current_user)
):
    """一键导入：从模型目录和厂家配置批量创建大模型配置（按厂家）"""
    try:
        result = await config_service.batch_import_llm_configs(request.providers)

        # 审计日志
        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="batch_import_llm_configs",
                details=result,
                success=True,
            )
        except Exception:
            pass

        return result
    except Exception as e:
        logger.error(f"批量导入大模型配置失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"批量导入失败: {str(e)}"
        )


@router.get("/datasource", response_model=List[DataSourceConfig])
async def get_data_source_configs(
    current_user: User = Depends(get_current_user)
):
    """获取所有数据源配置"""
    try:
        config = await config_service.get_system_config()
        if not config:
            return []
        return _sanitize_datasource_configs(config.data_source_configs)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取数据源配置失败: {str(e)}"
        )


@router.put("/datasource/{name}", response_model=dict)
async def update_data_source_config(
    name: str,
    request: DataSourceConfigRequest,
    current_user: User = Depends(get_current_user)
):
    """更新数据源配置"""
    _check_jdyun_mode_protected()
    try:
        # 获取当前配置
        config = await config_service.get_system_config()
        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="系统配置不存在"
            )

        # 查找并更新数据源配置
        from app.utils.api_key_utils import should_skip_api_key_update, is_valid_api_key

        def _truncate_api_key(api_key: str, prefix_len: int = 6, suffix_len: int = 6) -> str:
            """截断 API Key 用于显示"""
            if not api_key or len(api_key) <= prefix_len + suffix_len:
                return api_key
            return f"{api_key[:prefix_len]}...{api_key[-suffix_len:]}"

        for i, ds_config in enumerate(config.data_source_configs):
            if ds_config.name == name:
                # 更新配置
                # 🔥 修改：处理 API Key 的更新逻辑（与大模型厂家管理逻辑一致）
                _req = request.model_dump()

                # 处理 API Key
                if 'api_key' in _req:
                    api_key = _req.get('api_key')
                    logger.info(f"🔍 [API Key 验证] 收到的 API Key: {repr(api_key)} (类型: {type(api_key).__name__}, 长度: {len(api_key) if api_key else 0})")

                    # 如果是 None 或空字符串，保留原值（不更新）
                    if api_key is None or api_key == '':
                        logger.info(f"⏭️  [API Key 验证] None 或空字符串，保留原值")
                        _req['api_key'] = ds_config.api_key or ""
                    # 🔥 如果包含 "..."（截断标记），需要验证是否是未修改的原值
                    elif api_key and "..." in api_key:
                        logger.info(f"🔍 [API Key 验证] 检测到截断标记，验证是否与数据库原值匹配")

                        # 对数据库中的完整 API Key 进行相同的截断处理
                        if ds_config.api_key:
                            truncated_db_key = _truncate_api_key(ds_config.api_key)
                            logger.info(f"🔍 [API Key 验证] 数据库原值截断后: {truncated_db_key}")
                            logger.info(f"🔍 [API Key 验证] 收到的值: {api_key}")

                            # 比较截断后的值
                            if api_key == truncated_db_key:
                                # 相同，说明用户没有修改，保留数据库中的完整值
                                logger.info(f"✅ [API Key 验证] 截断值匹配，保留数据库原值")
                                _req['api_key'] = ds_config.api_key
                            else:
                                # 不同，说明用户修改了但修改得不完整
                                logger.error(f"❌ [API Key 验证] 截断值不匹配，用户可能修改了不完整的密钥")
                                raise HTTPException(
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    detail=f"API Key 格式错误：检测到截断标记但与数据库中的值不匹配，请输入完整的 API Key"
                                )
                        else:
                            # 数据库中没有原值，但前端发送了截断值，这是不合理的
                            logger.error(f"❌ [API Key 验证] 数据库中没有原值，但收到了截断值")
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"API Key 格式错误：请输入完整的 API Key"
                            )
                    # 如果是占位符，则不更新（保留原值）
                    elif should_skip_api_key_update(api_key):
                        logger.info(f"⏭️  [API Key 验证] 跳过更新（占位符），保留原值")
                        _req['api_key'] = ds_config.api_key or ""
                    # 如果是新输入的密钥，必须验证有效性
                    elif not is_valid_api_key(api_key):
                        logger.error(f"❌ [API Key 验证] 验证失败: '{api_key}' (长度: {len(api_key)})")
                        logger.error(f"   - 长度检查: {len(api_key)} >= 5? {len(api_key) >= 5}")
                        logger.error(f"   - 占位符前缀检查: startswith('your_')? {api_key.startswith('your_')}, startswith('your-')? {api_key.startswith('your-')}")
                        logger.error(f"   - 占位符后缀检查: endswith('_here')? {api_key.endswith('_here')}, endswith('-here')? {api_key.endswith('-here')}")
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"API Key 无效：长度必须至少 5 个字符，且不能是占位符（当前长度: {len(api_key)}）"
                        )
                    else:
                        logger.info(f"✅ [API Key 验证] 验证通过，将更新密钥 (长度: {len(api_key)})")
                    # 有效的完整密钥，保留（表示更新）

                # 处理 API Secret
                if 'api_secret' in _req:
                    api_secret = _req.get('api_secret')
                    logger.info(f"🔍 [API Secret 验证] 收到的 API Secret: {repr(api_secret)} (类型: {type(api_secret).__name__}, 长度: {len(api_secret) if api_secret else 0})")

                    # 如果是 None 或空字符串，保留原值（不更新）
                    if api_secret is None or api_secret == '':
                        logger.info(f"⏭️  [API Secret 验证] None 或空字符串，保留原值")
                        _req['api_secret'] = ds_config.api_secret or ""
                    # 🔥 如果包含 "..."（截断标记），需要验证是否是未修改的原值
                    elif api_secret and "..." in api_secret:
                        logger.info(f"🔍 [API Secret 验证] 检测到截断标记，验证是否与数据库原值匹配")

                        # 对数据库中的完整 API Secret 进行相同的截断处理
                        if ds_config.api_secret:
                            truncated_db_secret = _truncate_api_key(ds_config.api_secret)
                            logger.info(f"🔍 [API Secret 验证] 数据库原值截断后: {truncated_db_secret}")
                            logger.info(f"🔍 [API Secret 验证] 收到的值: {api_secret}")

                            # 比较截断后的值
                            if api_secret == truncated_db_secret:
                                # 相同，说明用户没有修改，保留数据库中的完整值
                                logger.info(f"✅ [API Secret 验证] 截断值匹配，保留数据库原值")
                                _req['api_secret'] = ds_config.api_secret
                            else:
                                # 不同，说明用户修改了但修改得不完整
                                logger.error(f"❌ [API Secret 验证] 截断值不匹配，用户可能修改了不完整的密钥")
                                raise HTTPException(
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    detail=f"API Secret 格式错误：检测到截断标记但与数据库中的值不匹配，请输入完整的 API Secret"
                                )
                        else:
                            # 数据库中没有原值，但前端发送了截断值，这是不合理的
                            logger.error(f"❌ [API Secret 验证] 数据库中没有原值，但收到了截断值")
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"API Secret 格式错误：请输入完整的 API Secret"
                            )
                    # 如果是占位符，则不更新（保留原值）
                    elif should_skip_api_key_update(api_secret):
                        logger.info(f"⏭️  [API Secret 验证] 跳过更新（占位符），保留原值")
                        _req['api_secret'] = ds_config.api_secret or ""
                    # 如果是新输入的密钥，必须验证有效性
                    elif not is_valid_api_key(api_secret):
                        logger.error(f"❌ [API Secret 验证] 验证失败: '{api_secret}' (长度: {len(api_secret)})")
                        logger.error(f"   - 长度检查: {len(api_secret)} >= 5? {len(api_secret) >= 5}")
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"API Secret 无效：长度必须至少 5 个字符，且不能是占位符（当前长度: {len(api_secret)}）"
                        )
                    else:
                        logger.info(f"✅ [API Secret 验证] 验证通过，将更新密钥 (长度: {len(api_secret)})")

                updated_config = DataSourceConfig(**_req)
                config.data_source_configs[i] = updated_config

                success = await config_service.save_system_config(config)
                if success:
                    # 🆕 同步市场分类关系
                    new_categories = set(_req.get('market_categories', []))

                    # 获取当前的分组关系
                    current_groupings = await config_service.get_datasource_groupings()
                    current_categories = set(
                        g.market_category_id
                        for g in current_groupings
                        if g.data_source_name == name
                    )

                    # 需要添加的分类
                    to_add = new_categories - current_categories
                    for category_id in to_add:
                        try:
                            grouping = DataSourceGrouping(
                                data_source_name=name,
                                market_category_id=category_id,
                                priority=updated_config.priority,
                                enabled=updated_config.enabled
                            )
                            await config_service.add_datasource_to_category(grouping)
                        except Exception as e:
                            logger.warning(f"添加数据源分组失败: {str(e)}")

                    # 需要删除的分类
                    to_remove = current_categories - new_categories
                    for category_id in to_remove:
                        try:
                            await config_service.remove_datasource_from_category(name, category_id)
                        except Exception as e:
                            logger.warning(f"删除数据源分组失败: {str(e)}")

                    # 审计日志（忽略异常）
                    try:
                        await log_operation(
                            user_id=str(getattr(current_user, "id", "")),
                            username=getattr(current_user, "username", "unknown"),
                            action_type=ActionType.CONFIG_MANAGEMENT,
                            action="update_data_source_config",
                            details={"name": name, "market_categories": list(new_categories)},
                            success=True,
                        )
                    except Exception:
                        pass
                    return {"message": "数据源配置更新成功"}
                else:
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail="数据源配置更新失败"
                    )

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="数据源配置不存在"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新数据源配置失败: {str(e)}"
        )


@router.delete("/datasource/{name}", response_model=dict)
async def delete_data_source_config(
    name: str,
    current_user: User = Depends(get_current_user)
):
    """删除数据源配置"""
    _check_jdyun_mode_protected()
    try:
        # 获取当前配置
        config = await config_service.get_system_config()
        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="系统配置不存在"
            )

        # 查找并删除数据源配置
        for i, ds_config in enumerate(config.data_source_configs):
            if ds_config.name == name:
                config.data_source_configs.pop(i)

                success = await config_service.save_system_config(config)
                if success:
                    # 审计日志（忽略异常）
                    try:
                        await log_operation(
                            user_id=str(getattr(current_user, "id", "")),
                            username=getattr(current_user, "username", "unknown"),
                            action_type=ActionType.CONFIG_MANAGEMENT,
                            action="delete_data_source_config",
                            details={"name": name},
                            success=True,
                        )
                    except Exception:
                        pass
                    return {"message": "数据源配置删除成功"}
                else:
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail="数据源配置删除失败"
                    )

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="数据源配置不存在"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除数据源配置失败: {str(e)}"
        )


@router.get("/datasource-quality", response_model=dict)
async def get_data_source_quality(
    current_user: User = Depends(get_current_user)
):
    """获取数据源质量统计（QMT 等）"""
    result = {}
    try:
        from app.services.data_sources.qmt_adapter import QMTAdapter
        adapter = QMTAdapter()
        result["qmt"] = adapter.get_quality_stats()
    except Exception as e:
        result["qmt"] = {"error": str(e)}

    return result


@router.get("/qmt-diagnosis", response_model=dict)
async def qmt_diagnosis(
    current_user: User = Depends(get_current_user)
):
    """QMT 连接诊断，返回详细的连接状态和常见问题提示"""
    diagnosis = {
        "available": False,
        "connection": "unknown",
        "checks": [],
        "suggestions": [],
    }

    # 1. 检查 QMT 是否启用
    try:
        from app.core.config import settings as app_settings
        if not app_settings.QMT_UNIFIED_ENABLED:
            diagnosis["checks"].append({"item": "QMT 配置开关", "status": "disabled", "detail": "QMT_UNIFIED_ENABLED=False"})
            diagnosis["suggestions"].append("在 .env 中设置 QMT_UNIFIED_ENABLED=True 启用 QMT")
            return diagnosis
        diagnosis["checks"].append({"item": "QMT 配置开关", "status": "ok", "detail": "QMT_UNIFIED_ENABLED=True"})
    except Exception as e:
        diagnosis["checks"].append({"item": "QMT 配置开关", "status": "error", "detail": str(e)})

    # 2. 检查 xtquant 是否可导入
    try:
        from app.services.data_sources.qmt_adapter import _get_xtdata
        xt = _get_xtdata()
        if xt is None:
            diagnosis["checks"].append({"item": "xtquant 导入", "status": "failed", "detail": "xtquant 模块未找到"})
            diagnosis["suggestions"].append("确认 QMT 已安装，且 QMT_DATA_DIR 环境变量指向正确路径")
            diagnosis["suggestions"].append("常见路径: D:\\gjzq\\bin.x64 或 C:\\gjzq\\bin.x64")
        else:
            diagnosis["checks"].append({"item": "xtquant 导入", "status": "ok", "detail": "xtdata 模块已加载"})
    except Exception as e:
        diagnosis["checks"].append({"item": "xtquant 导入", "status": "error", "detail": str(e)})
        diagnosis["suggestions"].append("xtquant 导入失败，请确认 QMT 客户端已安装")

    # 3. 检查 QMT 连接
    try:
        from app.services.data_sources.qmt_adapter import QMTAdapter
        adapter = QMTAdapter()
        available = adapter.is_available()
        diagnosis["available"] = available
        if available:
            diagnosis["connection"] = "connected"
            diagnosis["checks"].append({"item": "QMT 连接", "status": "ok", "detail": "QMT 已连接"})
 
             # 4. 测试数据获取
            try:
                items = adapter.get_kline("000001.SH", period="day", limit=5)
                if items and len(items) > 0:
                    diagnosis["checks"].append({"item": "数据获取测试", "status": "ok", "detail": f"上证指数返回 {len(items)} 条K线"})
                else:
                    diagnosis["checks"].append({"item": "数据获取测试", "status": "warning", "detail": "上证指数返回空数据"})
                    diagnosis["suggestions"].append("QMT 已连接但数据为空，可能需要等待数据同步")
            except Exception as e:
                diagnosis["checks"].append({"item": "数据获取测试", "status": "failed", "detail": str(e)[:200]})
        else:
            diagnosis["connection"] = "disconnected"
            diagnosis["checks"].append({"item": "QMT 连接", "status": "failed", "detail": "未检测到 QMT 连接"})
            diagnosis["suggestions"].append("请确认 QMT 客户端已启动并登录")
            diagnosis["suggestions"].append("QMT 需要在本机运行，不支持远程连接")
    except Exception as e:
        diagnosis["checks"].append({"item": "QMT 连接", "status": "error", "detail": str(e)[:200]})
        diagnosis["suggestions"].append(f"连接检查异常: {str(e)[:100]}")

    # 5. 检查 QMT_DATA_DIR 环境变量
    import os
    qmt_dir = os.getenv("QMT_DATA_DIR", "")
    if qmt_dir:
        from pathlib import Path
        if Path(qmt_dir).exists():
            diagnosis["checks"].append({"item": "QMT_DATA_DIR", "status": "ok", "detail": f"路径存在: {qmt_dir}"})
        else:
            diagnosis["checks"].append({"item": "QMT_DATA_DIR", "status": "warning", "detail": f"路径不存在: {qmt_dir}"})
            diagnosis["suggestions"].append(f"QMT_DATA_DIR={qmt_dir} 路径不存在，请检查配置")
    else:
        diagnosis["checks"].append({"item": "QMT_DATA_DIR", "status": "info", "detail": "未设置，使用默认路径搜索"})

    return diagnosis


# ==================== 市场分类管理 ====================

@router.get("/market-categories", response_model=List[MarketCategory])
async def get_market_categories(
    current_user: User = Depends(get_current_user)
):
    """获取所有市场分类"""
    try:
        categories = await config_service.get_market_categories()
        return categories
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取市场分类失败: {str(e)}"
        )


@router.post("/market-categories", response_model=dict)
async def add_market_category(
    request: MarketCategoryRequest,
    current_user: User = Depends(get_current_user)
):
    """添加市场分类"""
    try:
        category = MarketCategory(**request.model_dump())
        success = await config_service.add_market_category(category)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="add_market_category",
                    details={"id": str(getattr(category, 'id', ''))},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "市场分类添加成功", "id": category.id}
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="市场分类ID已存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加市场分类失败: {str(e)}"
        )


@router.put("/market-categories/{category_id}", response_model=dict)
async def update_market_category(
    category_id: str,
    request: Dict[str, Any],
    current_user: User = Depends(get_current_user)
):
    """更新市场分类"""
    try:
        success = await config_service.update_market_category(category_id, request)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="update_market_category",
                    details={"category_id": category_id, "changed_keys": list(request.keys())},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "市场分类更新成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="市场分类不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新市场分类失败: {str(e)}"
        )


@router.delete("/market-categories/{category_id}", response_model=dict)
async def delete_market_category(
    category_id: str,
    current_user: User = Depends(get_current_user)
):
    """删除市场分类"""
    try:
        success = await config_service.delete_market_category(category_id)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="delete_market_category",
                    details={"category_id": category_id},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "市场分类删除成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无法删除分类，可能还有数据源使用此分类"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除市场分类失败: {str(e)}"
        )


# ==================== 数据源分组管理 ====================

@router.get("/datasource-groupings", response_model=List[DataSourceGrouping])
async def get_datasource_groupings(
    current_user: User = Depends(get_current_user)
):
    """获取所有数据源分组关系"""
    try:
        groupings = await config_service.get_datasource_groupings()
        return groupings
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取数据源分组关系失败: {str(e)}"
        )


@router.post("/datasource-groupings", response_model=dict)
async def add_datasource_to_category(
    request: DataSourceGroupingRequest,
    current_user: User = Depends(get_current_user)
):
    """将数据源添加到分类"""
    try:
        grouping = DataSourceGrouping(**request.model_dump())
        success = await config_service.add_datasource_to_category(grouping)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="add_datasource_to_category",
                    details={"data_source_name": request.data_source_name, "category_id": request.category_id},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "数据源添加到分类成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="数据源已在该分类中"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加数据源到分类失败: {str(e)}"
        )


@router.delete("/datasource-groupings/{data_source_name}/{category_id}", response_model=dict)
async def remove_datasource_from_category(
    data_source_name: str,
    category_id: str,
    current_user: User = Depends(get_current_user)
):
    """从分类中移除数据源"""
    try:
        success = await config_service.remove_datasource_from_category(data_source_name, category_id)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="remove_datasource_from_category",
                    details={"data_source_name": data_source_name, "category_id": category_id},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "数据源从分类中移除成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="数据源分组关系不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"从分类中移除数据源失败: {str(e)}"
        )


@router.put("/datasource-groupings/{data_source_name}/{category_id}", response_model=dict)
async def update_datasource_grouping(
    data_source_name: str,
    category_id: str,
    request: Dict[str, Any],
    current_user: User = Depends(get_current_user)
):
    """更新数据源分组关系"""
    try:
        success = await config_service.update_datasource_grouping(data_source_name, category_id, request)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="update_datasource_grouping",
                    details={"data_source_name": data_source_name, "category_id": category_id, "changed_keys": list(request.keys())},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "数据源分组关系更新成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="数据源分组关系不存在"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新数据源分组关系失败: {str(e)}"
        )


@router.put("/market-categories/{category_id}/datasource-order", response_model=dict)
async def update_category_datasource_order(
    category_id: str,
    request: DataSourceOrderRequest,
    current_user: User = Depends(get_current_user)
):
    """更新分类中数据源的排序"""
    try:
        success = await config_service.update_category_datasource_order(category_id, request.data_sources)

        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="update_category_datasource_order",
                    details={"category_id": category_id, "data_sources": request.data_sources},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "数据源排序更新成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="数据源排序更新失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新数据源排序失败: {str(e)}"
        )


@router.get("/settings", response_model=Dict[str, Any])
async def get_system_settings(
    current_user: User = Depends(get_current_user)
):
    """获取系统设置"""
    try:
        effective = await config_provider.get_effective_system_settings()
        return _sanitize_kv(effective)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取系统设置失败: {str(e)}"
        )


@router.get("/settings/meta", response_model=dict)
async def get_system_settings_meta(
    current_user: User = Depends(get_current_user)
):
    """获取系统设置的元数据（敏感性、可编辑性、来源、是否有值）。
    返回结构：{success, data: {items: [{key,sensitive,editable,source,has_value}]}, message}
    """
    try:
        meta_map = await config_provider.get_system_settings_meta()
        items = [
            {"key": k, **v} for k, v in meta_map.items()
        ]
        return {"success": True, "data": {"items": items}, "message": ""}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取系统设置元数据失败: {str(e)}"
        )


@router.put("/settings", response_model=dict)
async def update_system_settings(
    settings: Dict[str, Any],
    current_user: User = Depends(get_current_user)
):
    """更新系统设置"""
    try:
        # 打印接收到的设置（用于调试）
        logger.info(f"📝 接收到的系统设置更新请求，包含 {len(settings)} 项")
        if 'quick_analysis_model' in settings:
            logger.info(f"  ✓ quick_analysis_model: {settings['quick_analysis_model']}")
        else:
            logger.warning(f"  ⚠️  未包含 quick_analysis_model")
        if 'deep_analysis_model' in settings:
            logger.info(f"  ✓ deep_analysis_model: {settings['deep_analysis_model']}")
        else:
            logger.warning(f"  ⚠️  未包含 deep_analysis_model")

        success = await config_service.update_system_settings(settings)
        if success:
            # 审计日志（忽略日志异常，不影响主流程）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="update_system_settings",
                    details={"changed_keys": list(settings.keys())},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            # 失效缓存
            try:
                config_provider.invalidate()
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            # 若更新包含运行时关键键，立即重载桥接的环境变量以生效
            try:
                reload_keys = {
                    'http_proxy',
                    'https_proxy',
                    'no_proxy',
                    'default_provider',
                    'quick_analysis_model',
                    'quick_analysis_model_config_id',
                    'deep_analysis_model',
                    'deep_analysis_model_config_id',
                    'deep_reasoning_model',
                    'deep_reasoning_model_config_id',
                    'coding_model',
                    'coding_model_config_id',
                }
                changed_reload_keys = sorted(k for k in settings.keys() if k in reload_keys)
                if changed_reload_keys:
                    _reload_runtime_bridge(f"update_system_settings:{','.join(changed_reload_keys)}")
            except Exception as e:
                logger.warning(f"⚠️  更新系统设置后触发重载失败（忽略）：{e}")
            return ok(message="系统设置更新成功")
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="系统设置更新失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        # 审计失败记录（忽略日志异常）
        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.CONFIG_MANAGEMENT,
                action="update_system_settings",
                details={"changed_keys": list(settings.keys())},
                success=False,
                error_message=str(e),
            )
        except Exception as e:
            logger.warning(f"[config] 操作失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新系统设置失败: {str(e)}"
        )


@router.post("/export", response_model=dict)
async def export_config(
    current_user: User = Depends(get_current_user)
):
    """导出配置"""
    try:
        config_data = await config_service.export_config()
        # 审计日志（忽略异常）
        try:
            await log_operation(
                user_id=str(getattr(current_user, "id", "")),
                username=getattr(current_user, "username", "unknown"),
                action_type=ActionType.DATA_EXPORT,
                action="export_config",
                details={"size": len(str(config_data))},
                success=True,
            )
        except Exception as e:
            logger.warning(f"[config] 操作失败: {e}")
        return {
            "message": "配置导出成功",
            "data": config_data,
            "exported_at": now_tz().isoformat()
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导出配置失败: {str(e)}"
        )


@router.post("/import", response_model=dict)
async def import_config(
    config_data: Dict[str, Any],
    current_user: User = Depends(get_current_user)
):
    """导入配置"""
    try:
        success = await config_service.import_config(config_data)
        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.DATA_IMPORT,
                    action="import_config",
                    details={"keys": list(config_data.keys())[:10]},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "配置导入成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="配置导入失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导入配置失败: {str(e)}"
        )


@router.post("/migrate-legacy", response_model=dict)
async def migrate_legacy_config(
    current_user: User = Depends(get_current_user)
):
    """迁移传统配置"""
    try:
        success = await config_service.migrate_legacy_config()
        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="migrate_legacy_config",
                    details={},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": "传统配置迁移成功"}
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="传统配置迁移失败"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"迁移传统配置失败: {str(e)}"
        )


@router.post("/default/llm", response_model=dict)
async def set_default_llm(
    request: SetDefaultRequest,
    current_user: User = Depends(get_current_user)
):
    """设置默认大模型"""
    try:
        # 开源版本：所有用户都可以修改配置

        success = await config_service.set_default_llm(request.name)
        if success:
            # 审计日志（忽略异常）
            try:
                await log_operation(
                    user_id=str(getattr(current_user, "id", "")),
                    username=getattr(current_user, "username", "unknown"),
                    action_type=ActionType.CONFIG_MANAGEMENT,
                    action="set_default_llm",
                    details={"name": request.name},
                    success=True,
                )
            except Exception as e:
                logger.warning(f"[config] 操作失败: {e}")
            return {"message": f"默认大模型已设置为: {request.name}"}
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="设置默认大模型失败，请检查模型名称是否正确"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"设置默认大模型失败: {str(e)}"
        )


@router.get("/models", response_model=List[Dict[str, Any]])
async def get_available_models(
    current_user: User = Depends(get_current_user)
):
    """获取可用的模型列表"""
    try:
        models = await config_service.get_available_models()
        return models
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取模型列表失败: {str(e)}"
        )


# ========== 模型目录管理 ==========

@router.get("/model-catalog", response_model=List[Dict[str, Any]])
async def get_model_catalog(
    current_user: User = Depends(get_current_user)
):
    """获取所有模型目录"""
    try:
        catalogs = await config_service.get_model_catalog()
        return [catalog.model_dump(by_alias=False) for catalog in catalogs]
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取模型目录失败: {str(e)}"
        )


@router.get("/model-catalog/{provider}", response_model=Dict[str, Any])
async def get_provider_model_catalog(
    provider: str,
    current_user: User = Depends(get_current_user)
):
    """获取指定厂家的模型目录"""
    try:
        catalog = await config_service.get_provider_models(provider)
        if not catalog:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"未找到厂家 {provider} 的模型目录"
            )
        return catalog.model_dump(by_alias=False)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取模型目录失败: {str(e)}"
        )


class ModelCatalogRequest(BaseModel):
    """模型目录请求"""
    provider: str
    provider_name: str
    models: List[Dict[str, Any]]


@router.post("/model-catalog", response_model=dict)
async def save_model_catalog(
    request: ModelCatalogRequest,
    current_user: User = Depends(get_current_user)
):
    """保存或更新模型目录"""
    try:
        logger.info(f"📝 收到保存模型目录请求: provider={request.provider}, models数量={len(request.models)}")
        logger.info(f"📝 请求数据: {request.model_dump()}")

        # 转换为 ModelInfo 列表
        models = [ModelInfo(**m) for m in request.models]
        logger.info(f"✅ 成功转换 {len(models)} 个模型")

        catalog = ModelCatalog(
            provider=request.provider,
            provider_name=request.provider_name,
            models=models
        )
        logger.info(f"✅ 创建 ModelCatalog 对象成功")

        success = await config_service.save_model_catalog(catalog)
        logger.info(f"💾 保存结果: {success}")

        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="保存模型目录失败"
            )

        # 记录操作日志
        await log_operation(
            user_id=str(current_user["id"]),
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action="update_model_catalog",
            details={"provider": request.provider, "provider_name": request.provider_name, "models_count": len(request.models)}
        )

        return {"success": True, "message": "模型目录保存成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 保存模型目录失败: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"保存模型目录失败: {str(e)}"
        )


@router.delete("/model-catalog/{provider}", response_model=dict)
async def delete_model_catalog(
    provider: str,
    current_user: User = Depends(get_current_user)
):
    """删除模型目录"""
    try:
        success = await config_service.delete_model_catalog(provider)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"未找到厂家 {provider} 的模型目录"
            )

        # 记录操作日志
        await log_operation(
            user_id=str(current_user["id"]),
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action="delete_model_catalog",
            details={"provider": provider}
        )

        return {"success": True, "message": "模型目录删除成功"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除模型目录失败: {str(e)}"
        )


@router.post("/model-catalog/init", response_model=dict)
async def init_model_catalog(
    current_user: User = Depends(get_current_user)
):
    """初始化默认模型目录"""
    try:
        success = await config_service.init_default_model_catalog()
        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="初始化模型目录失败"
            )

        return {"success": True, "message": "模型目录初始化成功"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"初始化模型目录失败: {str(e)}"
        )


@router.get("/model-catalog/export", response_model=dict)
async def export_model_catalog(
    provider: Optional[str] = Query(None, description="指定厂家，不传则导出所有"),
    current_user: User = Depends(get_current_user)
):
    """导出模型目录（供下载）"""
    try:
        if provider:
            # 导出指定厂家的模型目录
            catalog = await config_service.get_provider_models(provider)
            if not catalog:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"未找到厂家 {provider} 的模型目录"
                )
            catalogs_data = [catalog.model_dump(by_alias=False)]
        else:
            # 导出所有模型目录
            catalogs = await config_service.get_model_catalog()
            catalogs_data = [catalog.model_dump(by_alias=False) for catalog in catalogs]

        # 记录操作日志
        await log_operation(
            user_id=str(current_user["id"]),
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action="export_model_catalog",
            details={"provider": provider or "all", "catalogs_count": len(catalogs_data)}
        )

        return {
            "success": True,
            "message": "模型目录导出成功",
            "data": {
                "catalogs": catalogs_data,
                "exported_at": now_tz().isoformat(),
                "version": "1.0"
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 导出模型目录失败: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导出模型目录失败: {str(e)}"
        )


@router.get("/model-catalog/template", response_model=dict)
async def get_model_catalog_template(
    current_user: User = Depends(get_current_user)
):
    """获取预设模型目录模板（默认配置）"""
    try:
        # 获取默认模型目录数据
        default_catalogs = config_service._get_default_model_catalog()

        return {
            "success": True,
            "message": "获取预设模板成功",
            "data": {
                "catalogs": default_catalogs,
                "exported_at": now_tz().isoformat(),
                "version": "1.0",
                "description": "这是系统预设的模型目录模板，包含最新的模型信息和价格"
            }
        }
    except Exception as e:
        logger.error(f"❌ 获取预设模板失败: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取预设模板失败: {str(e)}"
        )


class ModelCatalogImportRequest(BaseModel):
    """模型目录导入请求"""
    catalogs: List[Dict[str, Any]] = Field(..., description="模型目录列表")
    merge_mode: str = Field("update", description="合并模式: update(更新现有), replace(替换全部), append(追加新模型)")


@router.post("/model-catalog/import", response_model=dict)
async def import_model_catalog(
    request: ModelCatalogImportRequest,
    current_user: User = Depends(get_current_user)
):
    """导入模型目录（从JSON文件）"""
    try:
        logger.info(f"📥 收到导入模型目录请求: 数量={len(request.catalogs)}, 模式={request.merge_mode}")

        success_count = 0
        failed_count = 0
        errors = []

        for catalog_data in request.catalogs:
            try:
                provider = catalog_data.get("provider")
                provider_name = catalog_data.get("provider_name", provider)
                models_data = catalog_data.get("models", [])

                if not provider:
                    errors.append(f"缺少 provider 字段")
                    failed_count += 1
                    continue

                # 转换为 ModelInfo 列表
                models = []
                for model_data in models_data:
                    try:
                        model = ModelInfo(**model_data)
                        models.append(model)
                    except Exception as e:
                        errors.append(f"厂家 {provider} 的模型 {model_data.get('name', 'unknown')} 格式错误: {str(e)}")
                        logger.warning(f"⚠️ 模型格式错误: {model_data} - {e}")

                if not models:
                    errors.append(f"厂家 {provider} 没有有效的模型数据")
                    failed_count += 1
                    continue

                # 根据合并模式处理
                if request.merge_mode == "replace":
                    # 替换模式：直接保存
                    catalog = ModelCatalog(
                        provider=provider,
                        provider_name=provider_name,
                        models=models
                    )
                    success = await config_service.save_model_catalog(catalog)
                    if success:
                        success_count += 1
                        logger.info(f"✅ 替换厂家 {provider} 的模型目录: {len(models)} 个模型")
                    else:
                        failed_count += 1
                        errors.append(f"厂家 {provider} 保存失败")
                elif request.merge_mode == "append":
                    # 追加模式：获取现有目录，追加新模型
                    existing_catalog = await config_service.get_provider_models(provider)
                    if existing_catalog:
                        # 合并模型列表（避免重复）
                        existing_model_names = {m.name for m in existing_catalog.models}
                        new_models = [m for m in models if m.name not in existing_model_names]
                        if new_models:
                            existing_catalog.models.extend(new_models)
                            success = await config_service.save_model_catalog(existing_catalog)
                            if success:
                                success_count += 1
                                logger.info(f"✅ 追加厂家 {provider} 的模型: {len(new_models)} 个新模型")
                            else:
                                failed_count += 1
                                errors.append(f"厂家 {provider} 保存失败")
                        else:
                            logger.info(f"⏭️ 厂家 {provider} 没有新模型需要追加")
                            success_count += 1  # 视为成功（没有需要更新的）
                    else:
                        # 不存在则创建
                        catalog = ModelCatalog(
                            provider=provider,
                            provider_name=provider_name,
                            models=models
                        )
                        success = await config_service.save_model_catalog(catalog)
                        if success:
                            success_count += 1
                            logger.info(f"✅ 创建厂家 {provider} 的模型目录: {len(models)} 个模型")
                        else:
                            failed_count += 1
                            errors.append(f"厂家 {provider} 保存失败")
                else:
                    # 更新模式（默认）：更新现有模型，添加新模型，保留原有模型中不在新数据里的模型（不删除）
                    existing_catalog = await config_service.get_provider_models(provider)
                    if existing_catalog:
                        # 创建模型名称到模型的映射（保留所有原有模型）
                        model_map = {m.name: m for m in existing_catalog.models}
                        # 更新或添加模型（只更新/添加新数据中的模型，不删除原有模型中不在新数据里的）
                        for new_model in models:
                            model_map[new_model.name] = new_model
                        # 更新目录（包含原有模型和新模型）
                        existing_catalog.models = list(model_map.values())
                        existing_catalog.provider_name = provider_name  # 更新显示名称
                        success = await config_service.save_model_catalog(existing_catalog)
                        if success:
                            # 统计更新和新增的模型数量
                            new_model_names = {m.name for m in models}
                            updated_count = len([name for name in model_map.keys() if name in new_model_names])
                            preserved_count = len(existing_catalog.models) - updated_count
                            logger.info(
                                f"✅ 更新厂家 {provider} 的模型目录: "
                                f"共 {len(existing_catalog.models)} 个模型 "
                                f"(更新/新增 {updated_count} 个, 保留原有 {preserved_count} 个)"
                            )
                        else:
                            failed_count += 1
                            errors.append(f"厂家 {provider} 保存失败")
                    else:
                        # 不存在则创建
                        catalog = ModelCatalog(
                            provider=provider,
                            provider_name=provider_name,
                            models=models
                        )
                        success = await config_service.save_model_catalog(catalog)
                        if success:
                            success_count += 1
                            logger.info(f"✅ 创建厂家 {provider} 的模型目录: {len(models)} 个模型")
                        else:
                            failed_count += 1
                            errors.append(f"厂家 {provider} 保存失败")

            except Exception as e:
                failed_count += 1
                error_msg = f"厂家 {catalog_data.get('provider', 'unknown')} 导入失败: {str(e)}"
                errors.append(error_msg)
                logger.error(f"❌ {error_msg}", exc_info=True)

        # 记录操作日志
        await log_operation(
            user_id=str(current_user["id"]),
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action="import_model_catalog",
            details={
                "merge_mode": request.merge_mode,
                "success_count": success_count,
                "failed_count": failed_count,
                "total_count": len(request.catalogs)
            },
            success=success_count > 0
        )

        return {
            "success": success_count > 0,
            "message": f"导入完成: 成功 {success_count}, 失败 {failed_count}",
            "data": {
                "success_count": success_count,
                "failed_count": failed_count,
                "total_count": len(request.catalogs),
                "errors": errors[:10] if errors else []  # 最多返回10个错误
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 导入模型目录失败: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导入模型目录失败: {str(e)}"
        )


# ===== 数据库配置管理端点 =====

@router.get("/database", response_model=List[DatabaseConfig])
async def get_database_configs(
    current_user: dict = Depends(get_current_user)
):
    """获取所有数据库配置"""
    try:
        logger.info("🔄 获取数据库配置列表...")
        configs = await config_service.get_database_configs()
        logger.info(f"✅ 获取到 {len(configs)} 个数据库配置")
        return configs
    except Exception as e:
        logger.error(f"❌ 获取数据库配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取数据库配置失败: {str(e)}"
        )


@router.get("/database/{db_name}", response_model=DatabaseConfig)
async def get_database_config(
    db_name: str,
    current_user: dict = Depends(get_current_user)
):
    """获取指定的数据库配置"""
    try:
        logger.info(f"🔄 获取数据库配置: {db_name}")
        config = await config_service.get_database_config(db_name)

        if not config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"数据库配置 '{db_name}' 不存在"
            )

        return config
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 获取数据库配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取数据库配置失败: {str(e)}"
        )


@router.post("/database", response_model=dict)
async def add_database_config(
    request: DatabaseConfigRequest,
    current_user: dict = Depends(get_current_user)
):
    """添加数据库配置"""
    try:
        logger.info(f"➕ 添加数据库配置: {request.name}")

        # 转换为 DatabaseConfig 对象
        db_config = DatabaseConfig(**request.model_dump())

        # 添加配置
        success = await config_service.add_database_config(db_config)

        if not success:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="添加数据库配置失败，可能已存在同名配置"
            )

        # 记录操作日志
        await log_operation(
            user_id=current_user["id"],
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action=f"添加数据库配置: {request.name}",
            details={"name": request.name, "type": request.type, "host": request.host, "port": request.port}
        )

        return {"success": True, "message": "数据库配置添加成功"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 添加数据库配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"添加数据库配置失败: {str(e)}"
        )


@router.put("/database/{db_name}", response_model=dict)
async def update_database_config(
    db_name: str,
    request: DatabaseConfigRequest,
    current_user: dict = Depends(get_current_user)
):
    """更新数据库配置"""
    try:
        logger.info(f"🔄 更新数据库配置: {db_name}")

        # 检查名称是否匹配
        if db_name != request.name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="URL中的名称与请求体中的名称不匹配"
            )

        # 转换为 DatabaseConfig 对象
        db_config = DatabaseConfig(**request.model_dump())

        # 更新配置
        success = await config_service.update_database_config(db_config)

        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"数据库配置 '{db_name}' 不存在"
            )

        # 记录操作日志
        await log_operation(
            user_id=current_user["id"],
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action=f"更新数据库配置: {db_name}",
            details={"name": request.name, "type": request.type, "host": request.host, "port": request.port}
        )

        return {"success": True, "message": "数据库配置更新成功"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 更新数据库配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新数据库配置失败: {str(e)}"
        )


@router.delete("/database/{db_name}", response_model=dict)
async def delete_database_config(
    db_name: str,
    current_user: dict = Depends(get_current_user)
):
    """删除数据库配置"""
    try:
        logger.info(f"🗑️ 删除数据库配置: {db_name}")

        # 删除配置
        success = await config_service.delete_database_config(db_name)

        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"数据库配置 '{db_name}' 不存在"
            )

        # 记录操作日志
        await log_operation(
            user_id=current_user["id"],
            username=current_user.get("username", "unknown"),
            action_type=ActionType.CONFIG_MANAGEMENT,
            action=f"删除数据库配置: {db_name}",
            details={"name": db_name}
        )

        return {"success": True, "message": "数据库配置删除成功"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ 删除数据库配置失败: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除数据库配置失败: {str(e)}"
        )


@router.get("/qdrant/collections")
async def get_qdrant_collections(
    current_user: User = Depends(get_current_user)
):
    """获取 Qdrant 中所有 collection 列表（主存储 + mem0），包含迁移状态标记（用于向量迁移选择）"""
    try:
        result = await config_service.get_qdrant_collections()
        return result
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取 collection 列表失败: {str(e)}"
        )


@router.get("/memory/collections", response_model=List[dict])
async def get_mem0_collections(
    current_user: User = Depends(get_current_user)
):
    """[兼容旧接口] 获取 Qdrant 中所有 mem0 collection 列表"""
    try:
        result = await config_service.get_mem0_collections()
        return result
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取 collection 列表失败: {str(e)}"
        )


@router.post("/qdrant/migrate", response_model=dict)
async def migrate_qdrant_collection(
    request: dict,
    current_user: User = Depends(get_current_user)
):
    """迁移 Qdrant collection 的向量数据
    
    Args:
        collection_name: collection 名称
        source: "main"（主存储，原地重编码）或 "mem0"（从旧 collection 迁移到当前 mem0 collection）
        dry_run: 是否只预览不执行（默认 false）
    """
    try:
        collection_name = request.get("collection_name", "")
        source = request.get("source", "main")
        dry_run = request.get("dry_run", False)

        if source == "mem0":
            result = await config_service.migrate_mem0_collection(collection_name, dry_run)
        else:
            result = await config_service.migrate_qdrant_collection(collection_name, dry_run)

        return result
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"向量迁移失败: {str(e)}"
        )


@router.post("/memory/migrate", response_model=dict)
async def migrate_mem0_collection(
    request: dict,
    current_user: User = Depends(get_current_user)
):
    """[兼容旧接口] 将旧 mem0 collection 的向量数据迁移到当前 collection"""
    try:
        source = request.get("source_collection", "")
        dry_run = request.get("dry_run", False)
        result = await config_service.migrate_mem0_collection(source, dry_run)
        return result
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"向量迁移失败: {str(e)}"
        )


@router.post("/qdrant/delete-collection", response_model=dict)
async def delete_qdrant_collection(
    request: dict,
    current_user: User = Depends(get_current_user)
):
    """删除 Qdrant collection（仅允许删除空 collection 或确认后强制删除）"""
    collection_name = request.get("collection_name", "")
    source = request.get("source", "main")
    force = request.get("force", False)

    if not collection_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="collection 名称不能为空")

    try:
        result = await config_service.delete_qdrant_collection(collection_name, source, force)
        return result
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除 collection 失败: {str(e)}"
        )
