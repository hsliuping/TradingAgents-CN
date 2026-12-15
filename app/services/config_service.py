"""
配置管理服务
"""

import os
import time
import asyncio
import logging
import uuid
from typing import List, Optional, Dict, Any
from datetime import datetime
from app.utils.timezone import now_tz
from bson import ObjectId

from app.core.database import get_mongo_db
from app.core.unified_config import unified_config
from app.models.config import (
    SystemConfig, LLMConfig, DataSourceConfig, DatabaseConfig,
    ModelProvider, DataSourceType, DatabaseType, LLMProvider,
    MarketCategory, DataSourceGrouping, ModelCatalog, ModelInfo
)

logger = logging.getLogger(__name__)


class ConfigService:
    """配置管理服务类"""

    def __init__(self, db_manager=None):
        self.db = None
        self.db_manager = db_manager

    async def _get_db(self):
        """获取数据库连接"""
        if self.db is None:
            if self.db_manager and self.db_manager.mongo_db is not None:
                # 如果有DatabaseManager实例，直接使用
                self.db = self.db_manager.mongo_db
            else:
                # 否则使用全局函数
                self.db = get_mongo_db()
        return self.db

    @staticmethod
    def _read_llm_config_field(llm_config: Any, field_name: str) -> Any:
        if isinstance(llm_config, dict):
            return llm_config.get(field_name)
        return getattr(llm_config, field_name, None)

    @staticmethod
    def _write_llm_config_field(llm_config: Any, field_name: str, value: Any) -> None:
        if isinstance(llm_config, dict):
            llm_config[field_name] = value
            return
        setattr(llm_config, field_name, value)

    def _build_deterministic_llm_config_id(self, llm_config: Any, index: int) -> str:
        provider = str(self._read_llm_config_field(llm_config, "provider") or "").strip().lower()
        model_name = str(self._read_llm_config_field(llm_config, "model_name") or "").strip()
        api_base = str(self._read_llm_config_field(llm_config, "api_base") or "").strip()
        description = str(self._read_llm_config_field(llm_config, "description") or "").strip()
        seed = f"tradingagents-llm-config|{provider}|{model_name}|{api_base}|{description}|{index}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))

    def _ensure_llm_config_ids(self, llm_configs: List[Any]) -> bool:
        changed = False
        seen_ids = set()

        for index, llm_config in enumerate(llm_configs):
            raw_config_id = self._read_llm_config_field(llm_config, "config_id")
            config_id = str(raw_config_id or "").strip()

            if not config_id or config_id in seen_ids:
                candidate = self._build_deterministic_llm_config_id(llm_config, index)
                suffix = 1
                while candidate in seen_ids:
                    suffix += 1
                    candidate = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{candidate}|{suffix}"))
                self._write_llm_config_field(llm_config, "config_id", candidate)
                config_id = candidate
                changed = True

            seen_ids.add(config_id)

        return changed

    def _select_llm_config(
        self,
        llm_configs: List[Any],
        *,
        config_id: Optional[str] = None,
        model_name: Optional[str] = None,
        preferred_provider: Optional[str] = None,
    ) -> Optional[Any]:
        normalized_config_id = str(config_id or "").strip()
        normalized_model_name = str(model_name or "").strip()
        normalized_provider = str(preferred_provider or "").strip().lower()

        if normalized_config_id:
            for llm_config in llm_configs:
                existing_config_id = str(self._read_llm_config_field(llm_config, "config_id") or "").strip()
                if existing_config_id == normalized_config_id:
                    return llm_config

        if not normalized_model_name:
            return None

        candidates = [
            llm_config
            for llm_config in llm_configs
            if str(self._read_llm_config_field(llm_config, "model_name") or "").strip() == normalized_model_name
        ]
        if not candidates:
            return None

        if normalized_provider:
            for llm_config in candidates:
                provider = str(self._read_llm_config_field(llm_config, "provider") or "").strip().lower()
                if provider == normalized_provider:
                    return llm_config

        return candidates[0]

    def _normalize_default_model_settings(
        self,
        settings: Dict[str, Any],
        existing_settings: Dict[str, Any],
        llm_configs: List[Any],
    ) -> Dict[str, Any]:
        normalized_settings = dict(settings)
        preferred_provider = str(
            normalized_settings.get("default_provider")
            or existing_settings.get("default_provider")
            or ""
        ).strip().lower()
        field_pairs = [
            ("quick_analysis_model", "quick_analysis_model_config_id"),
            ("deep_analysis_model", "deep_analysis_model_config_id"),
            ("deep_reasoning_model", "deep_reasoning_model_config_id"),
            ("coding_model", "coding_model_config_id"),
        ]

        for model_key, config_id_key in field_pairs:
            raw_config_id = normalized_settings.get(config_id_key)
            raw_model_name = normalized_settings.get(model_key)
            config_id_present = config_id_key in normalized_settings
            model_name_present = model_key in normalized_settings
            config_id = str(raw_config_id or "").strip()
            model_name = str(raw_model_name or "").strip()

            if config_id_present and not config_id:
                normalized_settings[config_id_key] = ""
                normalized_settings[model_key] = ""
                continue

            if model_name_present and not model_name and not config_id:
                normalized_settings[config_id_key] = ""
                normalized_settings[model_key] = ""
                continue

            if not config_id_present and not model_name_present:
                continue

            matched_config = self._select_llm_config(
                llm_configs,
                config_id=config_id,
                model_name=model_name,
                preferred_provider=preferred_provider,
            )
            if matched_config is None:
                if config_id_present:
                    normalized_settings[config_id_key] = ""
                if model_name_present:
                    normalized_settings[model_key] = ""
                continue

            normalized_settings[config_id_key] = str(self._read_llm_config_field(matched_config, "config_id") or "")
            normalized_settings[model_key] = str(self._read_llm_config_field(matched_config, "model_name") or "")

        return normalized_settings

    # ==================== 市场分类管理 ====================

    async def get_market_categories(self) -> List[MarketCategory]:
        """获取所有市场分类"""
        try:
            db = await self._get_db()
            categories_collection = db.market_categories

            categories_data = await categories_collection.find({}).to_list(length=None)
            categories = [MarketCategory(**data) for data in categories_data]

            # 如果没有分类，创建默认分类
            if not categories:
                categories = await self._create_default_market_categories()

            # 按排序顺序排列
            categories.sort(key=lambda x: x.sort_order)
            return categories
        except Exception as e:
            print(f"❌ 获取市场分类失败: {e}")
            return []

    async def _create_default_market_categories(self) -> List[MarketCategory]:
        """创建默认市场分类"""
        default_categories = [
            MarketCategory(
                id="a_shares",
                name="a_shares",
                display_name="A股",
                description="中国A股市场数据源",
                enabled=True,
                sort_order=1
            ),
            MarketCategory(
                id="us_stocks",
                name="us_stocks",
                display_name="美股",
                description="美国股票市场数据源",
                enabled=True,
                sort_order=2
            ),
            MarketCategory(
                id="hk_stocks",
                name="hk_stocks",
                display_name="港股",
                description="香港股票市场数据源",
                enabled=True,
                sort_order=3
            ),
            MarketCategory(
                id="crypto",
                name="crypto",
                display_name="数字货币",
                description="数字货币市场数据源",
                enabled=True,
                sort_order=4
            ),
            MarketCategory(
                id="futures",
                name="futures",
                display_name="期货",
                description="期货市场数据源",
                enabled=True,
                sort_order=5
            )
        ]

        # 保存到数据库
        db = await self._get_db()
        categories_collection = db.market_categories

        for category in default_categories:
            await categories_collection.insert_one(category.model_dump())

        return default_categories

    async def add_market_category(self, category: MarketCategory) -> bool:
        """添加市场分类"""
        try:
            db = await self._get_db()
            categories_collection = db.market_categories

            # 检查ID是否已存在
            existing = await categories_collection.find_one({"id": category.id})
            if existing:
                return False

            await categories_collection.insert_one(category.model_dump())
            return True
        except Exception as e:
            print(f"❌ 添加市场分类失败: {e}")
            return False

    async def update_market_category(self, category_id: str, updates: Dict[str, Any]) -> bool:
        """更新市场分类"""
        try:
            db = await self._get_db()
            categories_collection = db.market_categories

            updates["updated_at"] = now_tz()
            result = await categories_collection.update_one(
                {"id": category_id},
                {"$set": updates}
            )
            return result.modified_count > 0
        except Exception as e:
            print(f"❌ 更新市场分类失败: {e}")
            return False

    async def delete_market_category(self, category_id: str) -> bool:
        """删除市场分类"""
        try:
            db = await self._get_db()
            categories_collection = db.market_categories
            groupings_collection = db.datasource_groupings

            # 检查是否有数据源使用此分类
            groupings_count = await groupings_collection.count_documents(
                {"market_category_id": category_id}
            )
            if groupings_count > 0:
                return False

            result = await categories_collection.delete_one({"id": category_id})
            return result.deleted_count > 0
        except Exception as e:
            print(f"❌ 删除市场分类失败: {e}")
            return False

    # ==================== 数据源分组管理 ====================

    async def get_datasource_groupings(self) -> List[DataSourceGrouping]:
        """获取所有数据源分组关系"""
        try:
            db = await self._get_db()
            groupings_collection = db.datasource_groupings

            groupings_data = await groupings_collection.find({}).to_list(length=None)
            return [DataSourceGrouping(**data) for data in groupings_data]
        except Exception as e:
            print(f"❌ 获取数据源分组关系失败: {e}")
            return []

    async def add_datasource_to_category(self, grouping: DataSourceGrouping) -> bool:
        """将数据源添加到分类"""
        try:
            db = await self._get_db()
            groupings_collection = db.datasource_groupings

            # 检查是否已存在
            existing = await groupings_collection.find_one({
                "data_source_name": grouping.data_source_name,
                "market_category_id": grouping.market_category_id
            })
            if existing:
                return False

            await groupings_collection.insert_one(grouping.model_dump())
            return True
        except Exception as e:
            print(f"❌ 添加数据源到分类失败: {e}")
            return False

    async def remove_datasource_from_category(self, data_source_name: str, category_id: str) -> bool:
        """从分类中移除数据源"""
        try:
            db = await self._get_db()
            groupings_collection = db.datasource_groupings

            result = await groupings_collection.delete_one({
                "data_source_name": data_source_name,
                "market_category_id": category_id
            })
            return result.deleted_count > 0
        except Exception as e:
            print(f"❌ 从分类中移除数据源失败: {e}")
            return False

    async def update_datasource_grouping(self, data_source_name: str, category_id: str, updates: Dict[str, Any]) -> bool:
        """更新数据源分组关系

        🔥 重要：同时更新 datasource_groupings 和 system_configs 两个集合
        - datasource_groupings: 用于前端展示和管理
        - system_configs.data_source_configs: 用于实际数据获取时的优先级判断
        """
        try:
            db = await self._get_db()
            groupings_collection = db.datasource_groupings
            config_collection = db.system_configs

            # 1. 更新 datasource_groupings 集合
            updates["updated_at"] = now_tz()
            result = await groupings_collection.update_one(
                {
                    "data_source_name": data_source_name,
                    "market_category_id": category_id
                },
                {"$set": updates}
            )

            # 2. 🔥 如果更新了优先级，同步更新 system_configs 集合
            if "priority" in updates and result.modified_count > 0:
                # 获取当前激活的配置
                config_data = await config_collection.find_one(
                    {"is_active": True},
                    sort=[("version", -1)]
                )

                if config_data:
                    data_source_configs = config_data.get("data_source_configs", [])

                    # 查找并更新对应的数据源配置
                    # 注意：data_source_name 可能是 "AKShare"，而 config 中的 name 也是 "AKShare"
                    # 但是 type 字段是小写的 "akshare"
                    updated = False
                    for ds_config in data_source_configs:
                        # 尝试匹配 name 字段（优先）或 type 字段
                        if (ds_config.get("name") == data_source_name or
                            ds_config.get("type") == data_source_name.lower()):
                            ds_config["priority"] = updates["priority"]
                            updated = True
                            logger.info(f"✅ [优先级同步] 更新 system_configs 中的数据源: {data_source_name}, 新优先级: {updates['priority']}")
                            break

                    if updated:
                        # 更新配置版本
                        version = config_data.get("version", 0)
                        await config_collection.update_one(
                            {"_id": config_data["_id"]},
                            {
                                "$set": {
                                    "data_source_configs": data_source_configs,
                                    "version": version + 1,
                                    "updated_at": now_tz()
                                }
                            }
                        )
                        logger.info(f"✅ [优先级同步] system_configs 版本更新: {version} -> {version + 1}")
                    else:
                        logger.warning(f"⚠️ [优先级同步] 未找到匹配的数据源配置: {data_source_name}")

            return result.modified_count > 0
        except Exception as e:
            logger.error(f"❌ 更新数据源分组关系失败: {e}")
            return False

    async def update_category_datasource_order(self, category_id: str, ordered_datasources: List[Dict[str, Any]]) -> bool:
        """更新分类中数据源的排序

        🔥 重要：同时更新 datasource_groupings 和 system_configs 两个集合
        - datasource_groupings: 用于前端展示和管理
        - system_configs.data_source_configs: 用于实际数据获取时的优先级判断
        """
        try:
            db = await self._get_db()
            groupings_collection = db.datasource_groupings
            config_collection = db.system_configs

            # 1. 批量更新 datasource_groupings 集合中的优先级
            for item in ordered_datasources:
                await groupings_collection.update_one(
                    {
                        "data_source_name": item["name"],
                        "market_category_id": category_id
                    },
                    {
                        "$set": {
                            "priority": item["priority"],
                            "updated_at": now_tz()
                        }
                    }
                )

            # 2. 🔥 同步更新 system_configs 集合中的 data_source_configs
            # 获取当前激活的配置
            config_data = await config_collection.find_one(
                {"is_active": True},
                sort=[("version", -1)]
            )

            if config_data:
                # 构建数据源名称到优先级的映射
                priority_map = {item["name"]: item["priority"] for item in ordered_datasources}

                # 更新 data_source_configs 中对应数据源的优先级
                data_source_configs = config_data.get("data_source_configs", [])
                updated = False

                for ds_config in data_source_configs:
                    ds_name = ds_config.get("name")
                    if ds_name in priority_map:
                        ds_config["priority"] = priority_map[ds_name]
                        updated = True
                        print(f"📊 [优先级同步] 更新数据源 {ds_name} 的优先级为 {priority_map[ds_name]}")

                # 如果有更新，保存回数据库
                if updated:
                    await config_collection.update_one(
                        {"_id": config_data["_id"]},
                        {
                            "$set": {
                                "data_source_configs": data_source_configs,
                                "updated_at": now_tz(),
                                "version": config_data.get("version", 0) + 1
                            }
                        }
                    )
                    print(f"✅ [优先级同步] 已同步更新 system_configs 集合，新版本: {config_data.get('version', 0) + 1}")
                else:
                    print(f"⚠️ [优先级同步] 没有找到需要更新的数据源配置")
            else:
                print(f"⚠️ [优先级同步] 未找到激活的系统配置")

            return True
        except Exception as e:
            print(f"❌ 更新分类数据源排序失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def get_system_config(self) -> Optional[SystemConfig]:
        """获取系统配置 - 优先从数据库获取最新数据"""
        try:
            # 直接从数据库获取最新配置，避免缓存问题
            db = await self._get_db()
            config_collection = db.system_configs

            config_data = await config_collection.find_one(
                {"is_active": True},
                sort=[("version", -1)]
            )

            if config_data:
                print(f"📊 从数据库获取配置，版本: {config_data.get('version', 0)}, LLM配置数量: {len(config_data.get('llm_configs', []))}")
                config = SystemConfig(**config_data)
                self._ensure_llm_config_ids(config.llm_configs)
                return config

            # 如果没有配置，创建默认配置
            print("⚠️ 数据库中没有配置，创建默认配置")
            return await self._create_default_config()

        except Exception as e:
            print(f"❌ 从数据库获取配置失败: {e}")

            # 作为最后的回退，尝试从统一配置管理器获取
            try:
                unified_system_config = await unified_config.get_unified_system_config()
                if unified_system_config:
                    print("🔄 回退到统一配置管理器")
                    return unified_system_config
            except Exception as e2:
                print(f"从统一配置获取也失败: {e2}")

            return None
    
    async def _create_default_config(self) -> SystemConfig:
        """创建默认系统配置"""
        default_config = SystemConfig(
            config_name="默认配置",
            config_type="system",
            llm_configs=[
                LLMConfig(
                    provider=ModelProvider.OPENAI,
                    model_name="gpt-3.5-turbo",
                    api_key="your-openai-api-key",
                    api_base="https://api.openai.com/v1",
                    max_tokens=4000,
                    temperature=0.7,
                    enabled=False,
                    description="OpenAI GPT-3.5 Turbo模型"
                ),
                LLMConfig(
                    provider=ModelProvider.ZHIPU,
                    model_name="glm-4",
                    api_key="your-zhipu-api-key",
                    api_base="https://open.bigmodel.cn/api/paas/v4",
                    max_tokens=4000,
                    temperature=0.7,
                    enabled=True,
                    description="智谱AI GLM-4模型（推荐）"
                ),
                LLMConfig(
                    provider=ModelProvider.QWEN,
                    model_name="qwen-turbo",
                    api_key="your-qwen-api-key",
                    api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    max_tokens=4000,
                    temperature=0.7,
                    enabled=False,
                    description="阿里云通义千问模型"
                )
            ],
            default_llm="glm-4",
            data_source_configs=[
                DataSourceConfig(
                    name="AKShare",
                    type=DataSourceType.AKSHARE,
                    endpoint="https://akshare.akfamily.xyz",
                    timeout=30,
                    rate_limit=100,
                    enabled=True,
                    priority=1,
                    description="AKShare开源金融数据接口"
                ),
                DataSourceConfig(
                    name="Tushare",
                    type=DataSourceType.TUSHARE,
                    api_key="your-tushare-token",
                    endpoint="http://api.tushare.pro",
                    timeout=30,
                    rate_limit=200,
                    enabled=False,
                    priority=2,
                    description="Tushare专业金融数据接口"
                ),
                DataSourceConfig(
                    name="QMT",
                    type=DataSourceType.QMT,
                    endpoint="miniqmt://local",
                    timeout=15,
                    rate_limit=600,
                    enabled=False,
                    priority=2,
                    description="QMT 本地数据接口",
                    config_params={
                        "listen_port_range": "58620-58650",
                        "init_markets": "SH,SZ,BJ",
                        "auto_download_history": True,
                        "auto_download_financial": False,
                        "auto_download_sector": True,
                    }
                )
            ],
            default_data_source="AKShare",
            database_configs=[
                DatabaseConfig(
                    name="MongoDB主库",
                    type=DatabaseType.MONGODB,
                    host="localhost",
                    port=27017,
                    database="tradingagents",
                    enabled=True,
                    description="MongoDB主数据库"
                ),
                DatabaseConfig(
                    name="Redis缓存",
                    type=DatabaseType.REDIS,
                    host="localhost",
                    port=6379,
                    database="0",
                    enabled=True,
                    description="Redis缓存数据库"
                )
            ],
            system_settings={
                "max_concurrent_tasks": 3,
                "default_analysis_timeout": 300,
                "enable_cache": True,
                "cache_ttl": 3600,
                "log_level": "INFO",
                "enable_monitoring": True,
                # Worker/Queue intervals
                "worker_heartbeat_interval_seconds": 30,
                "queue_poll_interval_seconds": 1.0,
                "queue_cleanup_interval_seconds": 60.0,
                # SSE intervals
                "sse_poll_timeout_seconds": 1.0,
                "sse_heartbeat_interval_seconds": 10,
                "sse_task_max_idle_seconds": 300,
                "sse_batch_poll_interval_seconds": 2.0,
                "sse_batch_max_idle_seconds": 600,
                # TradingAgents runtime intervals (optional; DB-managed)
                "ta_hk_min_request_interval_seconds": 2.0,
                "ta_hk_timeout_seconds": 60,
                "ta_hk_max_retries": 3,
                "ta_hk_rate_limit_wait_seconds": 60,
                "ta_hk_cache_ttl_seconds": 86400,
                # 新增：TradingAgents 数据来源策略
                # 是否优先从 app 缓存(Mongo 集合 stock_basic_info / market_quotes) 读取
                "ta_use_app_cache": False,
                "ta_china_min_api_interval_seconds": 0.5,
                "ta_us_min_api_interval_seconds": 1.0,
                "ta_google_news_sleep_min_seconds": 2.0,
                "ta_google_news_sleep_max_seconds": 6.0,
                "app_timezone": "Asia/Shanghai"
            }
        )
        
        # 保存到数据库
        await self.save_system_config(default_config)
        return default_config
    
    async def save_system_config(self, config: SystemConfig) -> bool:
        """保存系统配置到数据库"""
        try:
            print(f"💾 开始保存配置，LLM配置数量: {len(config.llm_configs)}")
            self._ensure_llm_config_ids(config.llm_configs)

            # 保存到数据库
            db = await self._get_db()
            config_collection = db.system_configs

            # 更新时间戳和版本
            config.updated_at = now_tz()
            config.version += 1

            # 将当前激活的配置设为非激活
            update_result = await config_collection.update_many(
                {"is_active": True},
                {"$set": {"is_active": False}}
            )
            print(f"📝 禁用旧配置数量: {update_result.modified_count}")

            # 插入新配置 - 移除_id字段让MongoDB自动生成新的
            config_dict = config.model_dump(by_alias=True)
            if '_id' in config_dict:
                del config_dict['_id']  # 移除旧的_id，让MongoDB生成新的

            # 打印即将保存的 system_settings
            system_settings = config_dict.get('system_settings', {})
            print(f"📝 即将保存的 system_settings 包含 {len(system_settings)} 项")
            if 'quick_analysis_model' in system_settings:
                print(f"  ✓ 包含 quick_analysis_model: {system_settings['quick_analysis_model']}")
            else:
                print(f"  ⚠️  不包含 quick_analysis_model")
            if 'deep_analysis_model' in system_settings:
                print(f"  ✓ 包含 deep_analysis_model: {system_settings['deep_analysis_model']}")
            else:
                print(f"  ⚠️  不包含 deep_analysis_model")

            insert_result = await config_collection.insert_one(config_dict)
            print(f"📝 新配置ID: {insert_result.inserted_id}")

            # 验证保存结果
            saved_config = await config_collection.find_one({"_id": insert_result.inserted_id})
            if saved_config:
                print(f"✅ 配置保存成功，验证LLM配置数量: {len(saved_config.get('llm_configs', []))}")

                # 暂时跳过统一配置同步，避免冲突
                # unified_config.sync_to_legacy_format(config)

                return True
            else:
                print("❌ 配置保存验证失败")
                return False

        except Exception as e:
            print(f"❌ 保存配置失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def delete_llm_config(self, provider: str, model_name: str) -> bool:
        """删除大模型配置"""
        try:
            print(f"🗑️ 删除大模型配置 - provider: {provider}, model_name: {model_name}")

            config = await self.get_system_config()
            if not config:
                print("❌ 系统配置为空")
                return False

            print(f"📊 当前大模型配置数量: {len(config.llm_configs)}")

            # 打印所有现有配置
            for i, llm in enumerate(config.llm_configs):
                # 🔥 修复：provider 是字符串，不是枚举
                provider_str = llm.provider if isinstance(llm.provider, str) else llm.provider.value
                print(f"   {i+1}. provider: {provider_str}, model_name: {llm.model_name}")

            # 查找并删除指定的LLM配置
            original_count = len(config.llm_configs)

            # 使用更宽松的匹配条件
            config.llm_configs = [
                llm for llm in config.llm_configs
                if not (
                    (llm.provider if isinstance(llm.provider, str) else llm.provider.value).lower() == provider.lower()
                    and llm.model_name == model_name
                )
            ]

            new_count = len(config.llm_configs)
            print(f"🔄 删除后配置数量: {new_count} (原来: {original_count})")

            if new_count == original_count:
                print(f"❌ 没有找到匹配的配置: {provider}/{model_name}")
                return False  # 没有找到要删除的配置

            # 保存更新后的配置
            save_result = await self.save_system_config(config)
            print(f"💾 保存结果: {save_result}")

            return save_result

        except Exception as e:
            print(f"❌ 删除LLM配置失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def set_default_llm(self, model_name: str) -> bool:
        """设置默认大模型"""
        try:
            config = await self.get_system_config()
            if not config:
                return False

            # 检查指定的模型是否存在
            model_exists = any(
                llm.model_name == model_name for llm in config.llm_configs
            )

            if not model_exists:
                return False

            config.default_llm = model_name
            return await self.save_system_config(config)

        except Exception as e:
            print(f"设置默认LLM失败: {e}")
            return False

    async def set_default_data_source(self, data_source_name: str) -> bool:
        """设置默认数据源"""
        try:
            config = await self.get_system_config()
            if not config:
                return False

            # 检查指定的数据源是否存在
            source_exists = any(
                ds.name == data_source_name for ds in config.data_source_configs
            )

            if not source_exists:
                return False

            config.default_data_source = data_source_name
            return await self.save_system_config(config)

        except Exception as e:
            print(f"设置默认数据源失败: {e}")
            return False

    async def update_system_settings(self, settings: Dict[str, Any]) -> bool:
        """更新系统设置"""
        try:
            config = await self.get_system_config()
            if not config:
                return False

            self._ensure_llm_config_ids(config.llm_configs)
            settings = self._normalize_default_model_settings(
                settings,
                config.system_settings,
                config.llm_configs,
            )

            # 打印更新前的系统设置
            print(f"📝 更新前 system_settings 包含 {len(config.system_settings)} 项")
            if 'quick_analysis_model' in config.system_settings:
                print(f"  ✓ 更新前包含 quick_analysis_model: {config.system_settings['quick_analysis_model']}")
            else:
                print(f"  ⚠️  更新前不包含 quick_analysis_model")

            # 更新系统设置
            config.system_settings.update(settings)

            # 打印更新后的系统设置
            print(f"📝 更新后 system_settings 包含 {len(config.system_settings)} 项")
            if 'quick_analysis_model' in config.system_settings:
                print(f"  ✓ 更新后包含 quick_analysis_model: {config.system_settings['quick_analysis_model']}")
            else:
                print(f"  ⚠️  更新后不包含 quick_analysis_model")
            if 'deep_analysis_model' in config.system_settings:
                print(f"  ✓ 更新后包含 deep_analysis_model: {config.system_settings['deep_analysis_model']}")
            else:
                print(f"  ⚠️  更新后不包含 deep_analysis_model")

            result = await self.save_system_config(config)

            # 同步到文件系统（供 unified_config 使用）
            if result:
                try:
                    from app.core.unified_config import unified_config
                    unified_config.sync_to_legacy_format(config)
                    print(f"✅ 系统设置已同步到文件系统")
                except Exception as e:
                    print(f"⚠️  同步系统设置到文件系统失败: {e}")

                # 同步代理配置到环境变量（需要重启才完全生效，但先设置环境变量）
                import os
                proxy_keys = ['http_proxy', 'https_proxy', 'no_proxy']
                for key in proxy_keys:
                    if key in settings:
                        env_key = key.upper()
                        value = settings[key] or ""
                        if value:
                            os.environ[env_key] = value
                            print(f"✅ 已设置环境变量 {env_key}")
                        elif env_key in os.environ:
                            del os.environ[env_key]
                            print(f"✅ 已删除环境变量 {env_key}")

            return result

        except Exception as e:
            print(f"更新系统设置失败: {e}")
            return False

    async def get_system_settings(self) -> Dict[str, Any]:
        """获取系统设置"""
        try:
            config = await self.get_system_config()
            if not config:
                return {}
            return config.system_settings
        except Exception as e:
            print(f"获取系统设置失败: {e}")
            return {}

    async def export_config(self) -> Dict[str, Any]:
        """导出配置"""
        try:
            config = await self.get_system_config()
            if not config:
                return {}

            # 转换为可序列化的字典格式
            # 方案A：导出时对敏感字段脱敏/清空
            def _llm_sanitize(x: LLMConfig):
                d = x.model_dump()
                d["api_key"] = ""
                # 确保必填字段有默认值（防止导出 None 或空字符串）
                # 注意：max_tokens 在 system_configs 中已经有正确的值，直接使用
                if not d.get("max_tokens") or d.get("max_tokens") == "":
                    d["max_tokens"] = 4000
                if not d.get("temperature") and d.get("temperature") != 0:
                    d["temperature"] = 0.7
                if not d.get("timeout") or d.get("timeout") == "":
                    d["timeout"] = 180
                if not d.get("retry_times") or d.get("retry_times") == "":
                    d["retry_times"] = 3
                return d
            def _ds_sanitize(x: DataSourceConfig):
                d = x.model_dump()
                d["api_key"] = ""
                d["api_secret"] = ""
                return d
            def _db_sanitize(x: DatabaseConfig):
                d = x.model_dump()
                d["password"] = ""
                return d
            export_data = {
                "config_name": config.config_name,
                "config_type": config.config_type,
                "llm_configs": [_llm_sanitize(llm) for llm in config.llm_configs],
                "default_llm": config.default_llm,
                "data_source_configs": [_ds_sanitize(ds) for ds in config.data_source_configs],
                "default_data_source": config.default_data_source,
                "database_configs": [_db_sanitize(db) for db in config.database_configs],
                # 方案A：导出时对 system_settings 中的敏感键做脱敏
                "system_settings": {k: (None if any(p in k.lower() for p in ("key","secret","password","token","client_secret")) else v) for k, v in (config.system_settings or {}).items()},
                "exported_at": now_tz().isoformat(),
                "version": config.version
            }

            return export_data

        except Exception as e:
            print(f"导出配置失败: {e}")
            return {}

    async def import_config(self, config_data: Dict[str, Any]) -> bool:
        """导入配置"""
        try:
            # 验证配置数据格式
            if not self._validate_config_data(config_data):
                return False

            # 创建新的系统配置（方案A：导入时忽略敏感字段）
            def _llm_sanitize_in(llm: Dict[str, Any]):
                d = dict(llm or {})
                d.pop("api_key", None)
                d["api_key"] = ""
                # 清理空字符串，让 Pydantic 使用默认值
                if d.get("max_tokens") == "" or d.get("max_tokens") is None:
                    d.pop("max_tokens", None)
                if d.get("temperature") == "" or d.get("temperature") is None:
                    d.pop("temperature", None)
                if d.get("timeout") == "" or d.get("timeout") is None:
                    d.pop("timeout", None)
                if d.get("retry_times") == "" or d.get("retry_times") is None:
                    d.pop("retry_times", None)
                return LLMConfig(**d)
            def _ds_sanitize_in(ds: Dict[str, Any]):
                d = dict(ds or {})
                d.pop("api_key", None)
                d.pop("api_secret", None)
                d["api_key"] = ""
                d["api_secret"] = ""
                return DataSourceConfig(**d)
            def _db_sanitize_in(db: Dict[str, Any]):
                d = dict(db or {})
                d.pop("password", None)
                d["password"] = ""
                return DatabaseConfig(**d)
            new_config = SystemConfig(
                config_name=config_data.get("config_name", "导入的配置"),
                config_type="imported",
                llm_configs=[_llm_sanitize_in(llm) for llm in config_data.get("llm_configs", [])],
                default_llm=config_data.get("default_llm"),
                data_source_configs=[_ds_sanitize_in(ds) for ds in config_data.get("data_source_configs", [])],
                default_data_source=config_data.get("default_data_source"),
                database_configs=[_db_sanitize_in(db) for db in config_data.get("database_configs", [])],
                system_settings=config_data.get("system_settings", {})
            )

            return await self.save_system_config(new_config)

        except Exception as e:
            print(f"导入配置失败: {e}")
            return False

    def _validate_config_data(self, config_data: Dict[str, Any]) -> bool:
        """验证配置数据格式"""
        try:
            required_fields = ["llm_configs", "data_source_configs", "database_configs", "system_settings"]
            for field in required_fields:
                if field not in config_data:
                    print(f"配置数据缺少必需字段: {field}")
                    return False

            return True

        except Exception as e:
            print(f"验证配置数据失败: {e}")
            return False

    async def migrate_legacy_config(self) -> bool:
        """迁移传统配置"""
        try:
            # 这里可以调用迁移脚本的逻辑
            # 或者直接在这里实现迁移逻辑
            from scripts.migrate_config_to_webapi import ConfigMigrator

            migrator = ConfigMigrator()
            return await migrator.migrate_all_configs()

        except Exception as e:
            print(f"迁移传统配置失败: {e}")
            return False
    
    async def update_llm_config(self, llm_config: LLMConfig) -> bool:
        """更新大模型配置"""
        try:
            config = await self.get_system_config()
            if not config:
                return False

            self._ensure_llm_config_ids(config.llm_configs)
            if not llm_config.config_id:
                matched_config = self._select_llm_config(
                    config.llm_configs,
                    model_name=llm_config.model_name,
                    preferred_provider=llm_config.provider,
                )
                if matched_config is not None:
                    llm_config.config_id = self._read_llm_config_field(matched_config, "config_id")

            if not llm_config.config_id:
                llm_config.config_id = self._build_deterministic_llm_config_id(llm_config, len(config.llm_configs))

            # 直接保存到统一配置管理器
            success = unified_config.save_llm_config(llm_config)
            if not success:
                return False

            # 查找并更新对应的LLM配置
            for i, existing_config in enumerate(config.llm_configs):
                same_config_id = bool(llm_config.config_id) and existing_config.config_id == llm_config.config_id
                same_provider_model = (
                    existing_config.provider == llm_config.provider
                    and existing_config.model_name == llm_config.model_name
                )
                if same_config_id or same_provider_model:
                    if not llm_config.config_id:
                        llm_config.config_id = existing_config.config_id
                    config.llm_configs[i] = llm_config
                    break
            else:
                # 如果不存在，添加新配置
                config.llm_configs.append(llm_config)

            return await self.save_system_config(config)
        except Exception as e:
            print(f"更新LLM配置失败: {e}")
            return False

    async def batch_import_llm_configs(self, selected_providers: Optional[List[str]] = None, selected_models: Optional[List[str]] = None) -> Dict[str, Any]:
        """一键导入：从模型目录 + 厂家配置批量创建大模型配置

        Args:
            selected_providers: 指定导入的厂家列表，为空则导入所有已配置API密钥的厂家
            selected_models: 指定导入的模型名称列表（裸 model.name），为空则导入目录下所有模型
        """
        from app.constants.model_capabilities import DEFAULT_MODEL_CAPABILITIES

        try:
            # 1. 获取已启用的厂家（按 selected_providers 过滤）
            providers = await self.get_llm_providers()
            active_providers = {
                p.name: p for p in providers
                if p.is_active
                and (not selected_providers or p.name in selected_providers)
                and (
                    p.name.lower() in ("ollama", "localai")
                    or (p.api_key and p.api_key.strip())
                    or p.extra_config.get("has_api_key", False)
                )
            }
            logger.info(f"📦 [batch_import] 活跃厂家: {list(active_providers.keys())}")

            if not active_providers:
                return {
                    "success": False,
                    "message": "没有已配置API密钥的厂家，请先在厂家管理中配置API密钥",
                    "imported": 0,
                    "skipped": 0,
                    "errors": [],
                }

            # 2. 获取模型目录
            catalogs = await self.get_model_catalog()
            catalog_map = {c.provider: c for c in catalogs}

            # 3. 获取现有大模型配置（用于去重）
            config = await self.get_system_config()
            existing_keys = set()
            if config:
                for llm in config.llm_configs:
                    existing_keys.add(f"{llm.provider}/{llm.model_name}")

            # 4. 批量创建
            imported = 0
            skipped = 0
            errors = []
            new_configs = []

            for provider_name, provider in active_providers.items():
                catalog = catalog_map.get(provider_name)
                if not catalog:
                    continue

                for model in catalog.models:
                    if model.is_deprecated:
                        continue

                    # 按勾选的模型名筛选（裸 model.name，精确匹配）
                    if selected_models and model.name not in selected_models:
                        continue

                    config_key = f"{provider_name}/{model.name}"
                    if config_key in existing_keys:
                        skipped += 1
                        continue

                    try:
                        # 从能力目录获取元数据
                        cap = DEFAULT_MODEL_CAPABILITIES.get(model.name, {})

                        llm_config = LLMConfig(
                            provider=provider_name,
                            model_name=model.name,
                            model_display_name=model.display_name,
                            api_key="",  # 留空，运行时从厂家配置获取
                            api_base=provider.default_base_url or "",
                            max_tokens=model.max_tokens or 8000,
                            temperature=0.2,
                            timeout=180,
                            retry_times=3,
                            enabled=True,
                            description=cap.get("description", model.description or ""),
                            model_category=None,
                            enable_memory=False,
                            enable_debug=False,
                            priority=0,
                            input_price_per_1k=model.input_price_per_1k,
                            output_price_per_1k=model.output_price_per_1k,
                            currency=model.currency or "CNY",
                            # 未收录进 DEFAULT_MODEL_CAPABILITIES 的模型，按"标准"能力给默认值。
                            # 历史实现给 capability_level=5（旗舰），会让未识别模型被误推为旗舰，
                            # 甚至被推荐到深度决策位——此处与 ModelCapabilityService 的兜底值对齐。
                            capability_level=cap.get("capability_level", 2),
                            suitable_roles=[r.value if hasattr(r, "value") else str(r) for r in cap.get("suitable_roles", ["both"])] or ["both"],
                            features=[f.value if hasattr(f, "value") else str(f) for f in cap.get("features", ["tool_calling", "long_context", "reasoning"])] or ["tool_calling", "long_context", "reasoning"],
                            # 本分支（v3.x）为五档体系（快速/基础/标准/深度/全面），回退值须覆盖五档；
                            # 仅作展示口径，不参与模型选择过滤
                            recommended_depths=cap.get("recommended_depths", ["快速", "基础", "标准", "深度", "全面"]) or ["快速", "基础", "标准", "深度", "全面"],
                            performance_metrics=cap.get("performance_metrics"),
                        )

                        # 保存
                        success = await self.update_llm_config(llm_config)
                        if success:
                            new_configs.append(llm_config)
                            existing_keys.add(config_key)
                            imported += 1
                            logger.info(f"✅ [batch_import] 导入: {config_key}")
                        else:
                            errors.append(f"{config_key}: 保存失败")
                    except Exception as e:
                        errors.append(f"{config_key}: {str(e)}")
                        logger.warning(f"⚠️ [batch_import] 导入失败 {config_key}: {e}")

            # 同步定价
            if imported > 0:
                try:
                    from app.core.config_bridge import sync_pricing_config_now
                    sync_pricing_config_now()
                except Exception:
                    pass

            message = f"成功导入 {imported} 个模型配置"
            if skipped > 0:
                message += f"，跳过 {skipped} 个已存在的配置"
            if errors:
                message += f"，{len(errors)} 个失败"

            return {
                "success": True,
                "message": message,
                "imported": imported,
                "skipped": skipped,
                "errors": errors,
            }
        except Exception as e:
            logger.error(f"❌ [batch_import] 批量导入失败: {e}", exc_info=True)
            return {
                "success": False,
                "message": f"批量导入失败: {str(e)}",
                "imported": 0,
                "skipped": 0,
                "errors": [str(e)],
            }

    async def onboard_llm_provider(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """一键接入：填 Key → 拉模型 → 勾选导入 → 设为默认（issue #785）

        把原本分散在「厂家管理」「模型目录」「大模型配置」「系统设置」四个页面的
        操作合并成一次请求。步骤：
          1. upsert 厂家（保存 Key + base_url）
          2. 调用厂家 API 拉取模型列表
          3. 写入模型目录
          4. 按勾选结果批量创建大模型配置
          5. 设置默认快速 / 深度分析模型

        Args:
            payload: {
                name, display_name, description, api_key, base_url,
                embedding_model, test_model, api_secret, is_aggregator,
                models: [裸模型名列表]（为空则拉取后全部导入）,
                quick_analysis_model: 默认快速分析模型名（可选）,
                deep_analysis_model: 默认深度分析模型名（可选）,
            }

        Returns:
            每步的结果明细 + 最终可用的模型配置列表，供前端渲染成功页
        """
        from app.models.config import LLMProvider, ModelCatalog, ModelInfo
        from app.utils.api_key_utils import is_valid_api_key
        import re

        name = (payload.get("name") or "").strip()
        display_name = (payload.get("display_name") or "").strip() or name
        requested_key = (payload.get("api_key") or "").strip()
        base_url = (payload.get("base_url") or "").strip().rstrip("/")
        selected_models = payload.get("models") or None

        steps = []

        if not name or not re.fullmatch(r"[a-z0-9_-]+", name):
            return {"success": False, "message": f"厂家标识不合法：{name or '(空)'}", "steps": steps}

        db = await self._get_db()
        existing = await db.llm_providers.find_one({"name": name})

        # API Key 解析：优先用本次提交的；本次没给则复用已保存的真实密钥。
        # 这里直接从数据库取，拿到的是真值——后端 GET 接口对 api_key 脱敏，
        # 前端也正因为如此而不会回读预填，避免把脱敏串当新 Key 提交。
        api_key = requested_key or (existing or {}).get("api_key") or ""
        reused_key = not requested_key and bool(api_key)

        if not api_key or not is_valid_api_key(api_key):
            msg = "API Key 无效" if api_key else (
                "缺少 API Key" if not reused_key else "该厂家尚未保存可用 API Key"
            )
            return {"success": False, "message": msg, "steps": steps}
        if not base_url:
            return {"success": False, "message": "缺少 API 基础地址 (base_url)", "steps": steps}

        provider = LLMProvider(
            name=name,
            display_name=display_name,
            description=payload.get("description") or "",
            default_base_url=base_url,
            api_key=api_key,
            api_secret=payload.get("api_secret") or None,
            embedding_model=payload.get("embedding_model") or None,
            test_model=payload.get("test_model") or None,
            is_active=True,
            supported_features=payload.get("supported_features") or ["chat"],
            is_aggregator=bool(payload.get("is_aggregator", False)),
            extra_config={"has_api_key": True, "source": "onboarding"},
        )

        # ---------- 步骤 1：保存厂家 ----------
        try:
            if existing:
                upd = provider.model_dump(by_alias=True, exclude={"_id", "id", "created_at"})
                ok = await self.update_llm_provider(str(existing["_id"]), upd)
                steps.append({
                    "step": "provider", "status": "updated" if ok else "failed",
                    "message": f"已更新厂家「{display_name}」" if ok else "厂家更新失败",
                    "id": str(existing["_id"]),
                })
            else:
                pid = await self.add_llm_provider(provider)
                steps.append({
                    "step": "provider", "status": "created",
                    "message": f"已创建厂家「{display_name}」", "id": pid,
                })
            if steps[-1]["status"] == "failed":
                return {"success": False, "message": "厂家保存失败", "steps": steps}
        except Exception as e:
            steps.append({"step": "provider", "status": "failed", "message": f"厂家保存失败：{e}"})
            logger.error("❌ [onboarding] 厂家保存失败", exc_info=True)
            return {"success": False, "message": f"厂家保存失败：{e}", "steps": steps}

        # ---------- 步骤 2：拉取模型列表 ----------
        fetch = await self.fetch_provider_models(
            name, None, api_key_override=api_key, base_url_override=base_url
        )
        if not fetch.get("success"):
            steps.append({
                "step": "fetch", "status": "failed",
                "message": fetch.get("message", "拉取模型列表失败"),
            })
            return {
                "success": False,
                "message": f"拉取模型列表失败：{fetch.get('message')}",
                "steps": steps,
            }

        models = fetch.get("models") or []
        model_names = [m.get("name") or m.get("id") for m in models if m.get("name") or m.get("id")]
        if not model_names:
            steps.append({"step": "fetch", "status": "failed", "message": "厂家 API 返回 0 个模型"})
            return {"success": False, "message": "厂家 API 未返回任何模型", "steps": steps}

        # 只导入勾选的模型（前端勾选结果）
        if selected_models:
            picked = [n for n in model_names if n in selected_models]
        else:
            picked = list(model_names)
        if not picked:
            return {
                "success": False,
                "message": "未选择任何模型",
                "steps": steps + [{"step": "fetch", "status": "done", "message": f"共拉取 {len(model_names)} 个模型"}],
            }

        steps.append({
            "step": "fetch", "status": "done",
            "message": f"拉取到 {len(model_names)} 个模型，已勾选 {len(picked)} 个",
            "models": [
                {"name": m.get("name"), "display_name": m.get("name"), "id": m.get("id")}
                for m in models if (m.get("name") or m.get("id")) in picked
            ],
        })

        # ---------- 步骤 3：写入模型目录 ----------
        cat_models = []
        for m in models:
            mid = m.get("id", "")
            if not mid or mid not in picked:
                continue
            cat_models.append(ModelInfo(
                name=mid,
                display_name=m.get("name") or mid,
                description=m.get("description") or "",
                context_length=m.get("context_length"),
                input_price_per_1k=m.get("input_price_per_1k"),
                output_price_per_1k=m.get("output_price_per_1k"),
                currency=payload.get("currency") or "CNY",
            ))
        if cat_models:
            cat_ok = await self.save_model_catalog(ModelCatalog(
                provider=name, provider_name=display_name, models=cat_models,
            ))
            steps.append({
                "step": "catalog", "status": "saved" if cat_ok else "failed",
                "message": f"已保存 {len(cat_models)} 个模型到模型目录" if cat_ok else "模型目录保存失败",
            })
        else:
            steps.append({"step": "catalog", "status": "skipped", "message": "无模型可写入目录"})

        # ---------- 步骤 4：批量创建大模型配置 ----------
        try:
            imp = await self.batch_import_llm_configs(
                selected_providers=[name], selected_models=picked,
            )
            steps.append({
                "step": "import", "status": "done" if imp.get("success") else "failed",
                "message": imp.get("message", "批量导入完成"),
                "imported": imp.get("imported", 0),
                "skipped": imp.get("skipped", 0),
                "errors": imp.get("errors", []),
            })
        except Exception as e:
            steps.append({"step": "import", "status": "failed", "message": f"批量导入失败：{e}"})
            logger.error("❌ [onboarding] 批量导入失败", exc_info=True)

        # ---------- 步骤 5：设置默认模型 ----------
        settings: Dict[str, Any] = {}
        quick = payload.get("quick_analysis_model")
        deep = payload.get("deep_analysis_model")
        if quick and quick in picked:
            settings["quick_analysis_model"] = quick
        if deep and deep in picked:
            settings["deep_analysis_model"] = deep
        if settings:
            try:
                ok = await self.update_system_settings(settings)
                steps.append({
                    "step": "defaults", "status": "saved" if ok else "failed",
                    "message": "默认模型已更新：" + "、".join(f"{k}={v}" for k, v in settings.items()),
                })
            except Exception as e:
                steps.append({"step": "defaults", "status": "failed", "message": f"默认模型保存失败：{e}"})

        # ---------- 汇总 ----------
        config = await self.get_system_config()
        enabled = [c for c in (config.llm_configs if config else []) if c.enabled and c.provider == name]

        imported = next((s for s in steps if s["step"] == "import"), {})
        hard_failed = any(s["status"] == "failed" for s in steps if s["step"] in ("provider", "fetch"))
        # 「已存在」不算失败：重跑向导（或配置已部分就绪）时，模型目录和配置可能都在，
        # 只要本次成功落库或目标模型已就绪，都视为成功。
        imported_n = imported.get("imported", 0)
        skipped_n = imported.get("skipped", 0)
        success = (not hard_failed) and (imported_n > 0 or skipped_n > 0)

        message = f"接入完成：{display_name} 新增 {imported_n} 个模型"
        if skipped_n:
            message += f"，{skipped_n} 个已存在"

        return {
            "success": success,
            "message": message,
            "steps": steps,
            "provider": {"name": name, "display_name": display_name},
            "imported": imported.get("imported", 0),
            "skipped": imported.get("skipped", 0),
            "model_count": len(enabled),
            "models": [c.model_dump() for c in enabled],
        }

    async def test_llm_config(self, llm_config: LLMConfig) -> Dict[str, Any]:
        """测试大模型配置 - 真实调用API进行验证"""
        start_time = time.time()
        try:
            import requests

            # 获取 provider 字符串值（兼容枚举和字符串）
            provider_str = llm_config.provider.value if hasattr(llm_config.provider, 'value') else str(llm_config.provider)

            logger.info(f"🧪 测试大模型配置: {provider_str} - {llm_config.model_name}")
            logger.info(f"📍 API基础URL (模型配置): {llm_config.api_base}")

            # 获取厂家配置（用于获取 API Key 和 default_base_url）
            db = await self._get_db()
            providers_collection = db.llm_providers
            provider_data = await providers_collection.find_one({"name": provider_str})

            # 1. 确定 API 基础 URL
            api_base = llm_config.api_base
            if not api_base:
                # 如果模型配置没有 api_base，从厂家配置获取 default_base_url
                if provider_data and provider_data.get("default_base_url"):
                    api_base = provider_data["default_base_url"]
                    logger.info(f"✅ 从厂家配置获取 API 基础 URL: {api_base}")
                else:
                    return {
                        "success": False,
                        "message": f"模型配置和厂家配置都未设置 API 基础 URL",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            # 🔥 本地模型列表（不需要 API Key）
            local_models = ["ollama", "localai"]
            is_local_model = provider_str.lower() in local_models

            # 2. 验证 API Key（优先级：厂家配置 > 模型配置 > 环境变量）
            # 🔥 本地模型不需要 API Key，跳过检查
            api_key = None
            api_key_source = None

            if is_local_model:
                # 本地模型不需要 API Key，使用占位符
                api_key = "ollama"  # 占位符，实际不会使用
                api_key_source = "本地模型（不需要 API Key）"
                logger.info(f"✅ 本地模型 {provider_str} 不需要 API Key")
            else:
                # 云端模型需要 API Key
                # 优先从厂家配置获取 API Key
                if provider_data and provider_data.get("api_key") and self._is_valid_api_key(provider_data.get("api_key")):
                    api_key = provider_data["api_key"]
                    api_key_source = "厂家配置（数据库）"
                    logger.info(f"✅ 从厂家配置获取到API密钥")
                # 其次从模型配置获取
                elif llm_config.api_key and self._is_valid_api_key(llm_config.api_key):
                    api_key = llm_config.api_key
                    api_key_source = "模型配置"
                    logger.info(f"✅ 从模型配置获取到API密钥")
                # 最后尝试从环境变量获取
                else:
                    api_key = self._get_env_api_key(provider_str)
                    if api_key:
                        api_key_source = "环境变量"
                        logger.info(f"✅ 从环境变量获取到API密钥")

                # 云端模型必须配置有效的 API Key
                if not api_key or not self._is_valid_api_key(api_key):
                    return {
                        "success": False,
                        "message": f"{provider_str} 未配置有效的API密钥（已检查：厂家配置、模型配置、环境变量）",
                        "response_time": time.time() - start_time,
                        "details": {
                            "provider": provider_str,
                            "checked_sources": ["厂家配置（数据库）", "模型配置", "环境变量"],
                            "has_provider_data": provider_data is not None,
                            "has_model_api_key": bool(llm_config.api_key)
                        }
                    }

            logger.info(f"🔑 使用API密钥来源: {api_key_source}")

            # 3. 根据厂家类型选择测试方法
            if provider_str == "google":
                # Google AI 使用专门的测试方法
                logger.info(f"🔍 使用 Google AI 专用测试方法")
                result = self._test_google_api(api_key, f"{provider_str} {llm_config.model_name}", api_base, llm_config.model_name)
                result["response_time"] = time.time() - start_time
                return result
            elif provider_str == "deepseek":
                # DeepSeek 使用专门的测试方法
                logger.info(f"🔍 使用 DeepSeek 专用测试方法")
                result = self._test_deepseek_api(
                    api_key,
                    f"{provider_str} {llm_config.model_name}",
                    llm_config.model_name,
                    llm_config.temperature,
                    llm_config.max_tokens,
                    llm_config.timeout,
                )
                result["response_time"] = time.time() - start_time
                return result
            elif provider_str == "dashscope":
                # DashScope 使用专门的测试方法
                logger.info(f"🔍 使用 DashScope 专用测试方法")
                result = self._test_dashscope_api(api_key, f"{provider_str} {llm_config.model_name}", llm_config.model_name)
                result["response_time"] = time.time() - start_time
                return result
            else:
                # 其他厂家使用 OpenAI 兼容的测试方法
                logger.info(f"🔍 使用 OpenAI 兼容测试方法")

                # 构建测试请求
                api_base_normalized = api_base.rstrip("/")

                # 🔥 Ollama 特殊处理：Ollama 的 OpenAI 兼容端点需要 /v1 前缀
                # 如果 base_url 是 http://localhost:11434，需要添加 /v1
                # 如果 base_url 已经是 http://localhost:11434/v1，则保持不变
                if is_local_model and provider_str.lower() == "ollama":
                    # Ollama 的 OpenAI 兼容模式需要 /v1 前缀
                    if not api_base_normalized.endswith("/v1"):
                        api_base_normalized = api_base_normalized + "/v1"
                        logger.info(f"   Ollama: 添加 /v1 版本号: {api_base_normalized}")
                    else:
                        logger.info(f"   Ollama: 检测到已有版本号，保持原样: {api_base_normalized}")
                else:
                    # 🔧 智能版本号处理：只有在没有版本号的情况下才添加 /v1
                    # 避免对已有版本号的URL（如智谱AI的 /v4）重复添加 /v1
                    import re
                    if not re.search(r'/v\d+$', api_base_normalized):
                        # URL末尾没有版本号，添加 /v1（OpenAI标准）
                        api_base_normalized = api_base_normalized + "/v1"
                        logger.info(f"   添加 /v1 版本号: {api_base_normalized}")
                    else:
                        # URL已包含版本号（如 /v4），不添加
                        logger.info(f"   检测到已有版本号，保持原样: {api_base_normalized}")

                url = f"{api_base_normalized}/chat/completions"

                # 🔥 本地模型可以不设置 Authorization header，或者使用占位符
                headers = {
                    "Content-Type": "application/json",
                }
                # 只有非本地模型才添加 Authorization header
                if not is_local_model:
                    headers["Authorization"] = f"Bearer {api_key}"
                else:
                    # 某些本地服务（如 Ollama）可能需要 Authorization header，但可以使用任意值
                    headers["Authorization"] = f"Bearer {api_key}"

                # 🔥 Ollama 模型名称格式转换：横线转冒号
                # Ollama 中模型名称使用冒号（如 qwen2.5:7b），但配置中可能使用横线（qwen2.5-7b）
                model_name_for_request = (llm_config.model_name or "").strip()
                if is_local_model and provider_str.lower() == "ollama":
                    # 将横线转换为冒号（Ollama 格式）
                    if "-" in model_name_for_request and ":" not in model_name_for_request:
                        model_name_for_request = model_name_for_request.replace("-", ":", 1)
                        logger.info(f"   Ollama: 模型名称格式转换: {llm_config.model_name} -> {model_name_for_request}")
                
                data = {
                    "model": model_name_for_request,
                    "messages": [
                        {"role": "user", "content": "Hello, please respond with 'OK' if you can read this."}
                    ],
                    "max_tokens": llm_config.max_tokens,
                    "temperature": llm_config.temperature
                }

                logger.info(f"🌐 发送测试请求到: {url}")
                logger.info(f"📦 使用模型: {llm_config.model_name}")
                logger.info(
                    f"📦 使用测试参数: max_tokens={llm_config.max_tokens}, "
                    f"temperature={llm_config.temperature}, timeout={llm_config.timeout}"
                )
                logger.info(f"📦 请求数据: {data}")

                # 发送测试请求
                response = requests.post(url, json=data, headers=headers, timeout=llm_config.timeout)
                response_time = time.time() - start_time

                logger.info(f"📡 收到响应: HTTP {response.status_code}")

                # 处理响应（仅用于 OpenAI 兼容的厂家）
                if response.status_code == 200:
                    try:
                        result = response.json()
                        logger.info(f"📦 响应JSON: {result}")

                        if "choices" in result and len(result["choices"]) > 0:
                            content = result["choices"][0]["message"]["content"]
                            logger.info(f"📝 响应内容: {content}")

                            if content and len(content.strip()) > 0:
                                logger.info(f"✅ 测试成功: {content[:50]}")
                                return {
                                    "success": True,
                                    "message": f"成功连接到 {provider_str} {llm_config.model_name}",
                                    "response_time": response_time,
                                    "details": {
                                        "provider": provider_str,
                                        "model": llm_config.model_name,
                                        "api_base": api_base,
                                        "response_preview": content[:100]
                                    }
                                }
                            else:
                                logger.warning(f"⚠️ API响应内容为空")
                                return {
                                    "success": False,
                                    "message": "API响应内容为空",
                                    "response_time": response_time,
                                    "details": None
                                }
                        else:
                            logger.warning(f"⚠️ API响应格式异常，缺少 choices 字段")
                            logger.warning(f"   响应内容: {result}")
                            return {
                                "success": False,
                                "message": "API响应格式异常",
                                "response_time": response_time,
                                "details": None
                            }
                    except Exception as e:
                        logger.error(f"❌ 解析响应失败: {e}")
                        logger.error(f"   响应文本: {response.text[:500]}")
                        return {
                            "success": False,
                            "message": f"解析响应失败: {str(e)}",
                            "response_time": response_time,
                            "details": None
                        }
                elif response.status_code == 401:
                    return {
                        "success": False,
                        "message": "API密钥无效或已过期",
                        "message": "账号认证失败，请检查 API Key、账号状态和模型访问权限",
                        "response_time": response_time,
                        "details": None
                    }
                elif response.status_code == 402:
                    return {
                        "success": False,
                        "message": "账号额度不足，请检查余额、套餐配额或模型付费权限",
                        "response_time": response_time,
                        "details": None
                    }
                elif response.status_code == 403:
                    return {
                        "success": False,
                        "message": "账号权限不足，或当前模型配额已用完，请检查套餐和模型授权",
                        "response_time": response_time,
                        "details": None
                    }
                elif response.status_code == 404:
                    # 🔥 本地模型（Ollama）404 错误的特殊提示
                    if is_local_model:
                        error_msg = (
                            f"Ollama 服务返回 404，可能的原因：\n"
                            f"1. Ollama 服务未启动（请运行 `ollama serve` 或启动 Ollama 应用）\n"
                            f"2. 模型 '{llm_config.model_name}' 未下载（请运行 `ollama pull {llm_config.model_name}`）\n"
                            f"3. API 端点不正确（当前: {url}）\n"
                            f"4. Ollama 版本过低，不支持 OpenAI 兼容模式（需要 Ollama 0.1.0+）"
                        )
                    else:
                        error_msg = f"API端点不存在，请检查API基础URL是否正确: {url}"
                    
                    return {
                        "success": False,
                        "message": error_msg,
                        "response_time": response_time,
                        "details": {
                            "url": url,
                            "is_local_model": is_local_model,
                            "provider": provider_str,
                            "model": llm_config.model_name
                        }
                    }
                else:
                    try:
                        error_detail = response.json()
                        error_msg = error_detail.get("error", {}).get("message", f"HTTP {response.status_code}")
                        return {
                            "success": False,
                            "message": f"API测试失败: {error_msg}",
                            "response_time": response_time,
                            "details": None
                        }
                    except:
                        return {
                        "success": False,
                        "message": f"API测试失败: HTTP {response.status_code}",
                        "response_time": response_time,
                        "details": None
                    }

        except requests.exceptions.Timeout:
            response_time = time.time() - start_time
            return {
                "success": False,
                "message": "连接超时，请检查API基础URL是否正确或网络是否可达",
                "response_time": response_time,
                "details": None
            }
        except requests.exceptions.ConnectionError as e:
            response_time = time.time() - start_time
            return {
                "success": False,
                "message": f"连接失败，请检查API基础URL是否正确: {str(e)}",
                "response_time": response_time,
                "details": None
            }
        except Exception as e:
            response_time = time.time() - start_time
            logger.error(f"❌ 测试大模型配置失败: {e}")
            return {
                "success": False,
                "message": f"连接失败: {str(e)}",
                "response_time": response_time,
                "details": None
            }
    
    def _truncate_api_key(self, api_key: str, prefix_len: int = 6, suffix_len: int = 6) -> str:
        """
        截断 API Key 用于显示

        Args:
            api_key: 完整的 API Key
            prefix_len: 保留前缀长度
            suffix_len: 保留后缀长度

        Returns:
            截断后的 API Key，例如：0f229a...c550ec
        """
        if not api_key or len(api_key) <= prefix_len + suffix_len:
            return api_key

        return f"{api_key[:prefix_len]}...{api_key[-suffix_len:]}"

    async def test_data_source_config(self, ds_config: DataSourceConfig) -> Dict[str, Any]:
        """测试数据源配置 - 真实调用API进行验证"""
        start_time = time.time()
        try:
            import requests
            import os

            ds_type = ds_config.type.value if hasattr(ds_config.type, 'value') else str(ds_config.type)

            logger.info(f"🧪 [TEST] Testing data source config: {ds_config.name} ({ds_type})")

            # 🔥 优先使用配置中的 API Key，如果没有或被截断，则从数据库获取
            api_key = ds_config.api_key
            used_db_credentials = False
            used_env_credentials = False

            logger.info(f"🔍 [TEST] Received API Key from config: {repr(api_key)} (type: {type(api_key).__name__}, length: {len(api_key) if api_key else 0})")

            # 根据不同的数据源类型进行测试
            if ds_type == "tushare":
                # 🔥 如果配置中的 API Key 包含 "..."（截断标记），需要验证是否是未修改的原值
                if api_key and "..." in api_key:
                    logger.info(f"🔍 [TEST] API Key contains '...' (truncated), checking if it matches database value")

                    # 从数据库中获取完整的 API Key
                    system_config = await self.get_system_config()
                    db_config = None
                    if system_config:
                        for ds in system_config.data_source_configs:
                            if ds.name == ds_config.name:
                                db_config = ds
                                break

                    if db_config and db_config.api_key:
                        # 对数据库中的完整 API Key 进行相同的截断处理
                        truncated_db_key = self._truncate_api_key(db_config.api_key)
                        logger.info(f"🔍 [TEST] Database API Key truncated: {truncated_db_key}")
                        logger.info(f"🔍 [TEST] Received API Key: {api_key}")

                        # 比较截断后的值
                        if api_key == truncated_db_key:
                            # 相同，说明用户没有修改，使用数据库中的完整值
                            api_key = db_config.api_key
                            used_db_credentials = True
                            logger.info(f"✅ [TEST] Truncated values match, using complete API Key from database (length: {len(api_key)})")
                        else:
                            # 不同，说明用户修改了但修改得不完整
                            logger.error(f"❌ [TEST] Truncated API Key doesn't match database value, user may have modified it incorrectly")
                            return {
                                "success": False,
                                "message": "API Key 格式错误：检测到截断标记但与数据库中的值不匹配，请输入完整的 API Key",
                                "response_time": time.time() - start_time,
                                "details": {
                                    "error": "truncated_key_mismatch",
                                    "received": api_key,
                                    "expected": truncated_db_key
                                }
                            }
                    else:
                        # 数据库中没有有效的 API Key，尝试从环境变量获取
                        logger.info(f"⚠️  [TEST] No valid API Key in database, trying environment variable")
                        env_token = os.getenv('TUSHARE_TOKEN')
                        if env_token:
                            api_key = env_token.strip().strip('"').strip("'")
                            used_env_credentials = True
                            logger.info(f"🔑 [TEST] Using TUSHARE_TOKEN from environment (length: {len(api_key)})")
                        else:
                            logger.error(f"❌ [TEST] No valid API Key in database or environment")
                            return {
                                "success": False,
                                "message": "API Key 无效：数据库和环境变量中均未配置有效的 Token",
                                "response_time": time.time() - start_time,
                                "details": None
                            }

                # 如果 API Key 为空，尝试从数据库或环境变量获取
                elif not api_key:
                    logger.info(f"⚠️  [TEST] API Key is empty, trying to get from database")

                    # 从数据库中获取完整的 API Key
                    system_config = await self.get_system_config()
                    db_config = None
                    if system_config:
                        for ds in system_config.data_source_configs:
                            if ds.name == ds_config.name:
                                db_config = ds
                                break

                    if db_config and db_config.api_key and "..." not in db_config.api_key:
                        api_key = db_config.api_key
                        used_db_credentials = True
                        logger.info(f"🔑 [TEST] Using API Key from database (length: {len(api_key)})")
                    else:
                        # 如果数据库中也没有，尝试从环境变量获取
                        logger.info(f"⚠️  [TEST] No valid API Key in database, trying environment variable")
                        env_token = os.getenv('TUSHARE_TOKEN')
                        if env_token:
                            api_key = env_token.strip().strip('"').strip("'")
                            used_env_credentials = True
                            logger.info(f"🔑 [TEST] Using TUSHARE_TOKEN from environment (length: {len(api_key)})")
                        else:
                            logger.error(f"❌ [TEST] No valid API Key in config, database, or environment")
                            return {
                                "success": False,
                                "message": "API Key 无效：配置、数据库和环境变量中均未配置有效的 Token",
                                "response_time": time.time() - start_time,
                                "details": None
                            }
                else:
                    # API Key 是完整的，直接使用
                    logger.info(f"✅ [TEST] Using complete API Key from config (length: {len(api_key)})")

                # 测试 Tushare API
                try:
                    logger.info(f"🔌 [TEST] Calling Tushare API with token (length: {len(api_key)})")
                    import tushare as ts
                    import os

                    # 🔧 临时禁用代理（Tushare 是国内数据源，不需要代理）
                    # 保存原始代理设置
                    original_http_proxy = os.environ.get('HTTP_PROXY')
                    original_https_proxy = os.environ.get('HTTPS_PROXY')
                    original_http_proxy_lower = os.environ.get('http_proxy')
                    original_https_proxy_lower = os.environ.get('https_proxy')

                    try:
                        # 临时清除代理
                        if 'HTTP_PROXY' in os.environ:
                            del os.environ['HTTP_PROXY']
                        if 'HTTPS_PROXY' in os.environ:
                            del os.environ['HTTPS_PROXY']
                        if 'http_proxy' in os.environ:
                            del os.environ['http_proxy']
                        if 'https_proxy' in os.environ:
                            del os.environ['https_proxy']

                        logger.info(f"🌐 [TEST] Proxy disabled for Tushare API call (domestic data source)")

                        # 直接传入 token 给 pro_api，不调用 set_token 避免写 tk.csv 文件
                        pro = ts.pro_api(api_key)

                        #修复TuShare支持自定义api
                        if ds_config.endpoint and "..." not in ds_config.endpoint:
                            pro._DataApi__http_url = ds_config.endpoint
                        else:
                            # 从数据库中获取完整的 API Key
                            system_config = await self.get_system_config()
                            db_config = None
                            if system_config:
                                for ds in system_config.data_source_configs:
                                    if ds.name == ds_config.name:
                                        db_config = ds
                                        break
                            if db_config and db_config.endpoint:
                                pro._DataApi__http_url = db_config.endpoint

                        # 获取交易日历（轻量级测试）
                        df = pro.trade_cal(exchange='SSE', start_date='20240101', end_date='20240101')
                    finally:
                        # 恢复原始代理设置
                        if original_http_proxy is not None:
                            os.environ['HTTP_PROXY'] = original_http_proxy
                        if original_https_proxy is not None:
                            os.environ['HTTPS_PROXY'] = original_https_proxy
                        if original_http_proxy_lower is not None:
                            os.environ['http_proxy'] = original_http_proxy_lower
                        if original_https_proxy_lower is not None:
                            os.environ['https_proxy'] = original_https_proxy_lower

                    if df is not None and len(df) > 0:
                        response_time = time.time() - start_time
                        logger.info(f"✅ [TEST] Tushare API call successful (response time: {response_time:.2f}s)")

                        # 构建消息，说明使用了哪个来源的凭证
                        credential_source = "配置"
                        if used_db_credentials:
                            credential_source = "数据库"
                        elif used_env_credentials:
                            credential_source = "环境变量"

                        return {
                            "success": True,
                            "message": f"成功连接到 Tushare 数据源（使用{credential_source}中的凭证）",
                            "response_time": response_time,
                            "details": {
                                "type": ds_type,
                                "test_result": "获取交易日历成功",
                                "credential_source": credential_source,
                                "used_db_credentials": used_db_credentials,
                                "used_env_credentials": used_env_credentials
                            }
                        }
                    else:
                        logger.error(f"❌ [TEST] Tushare API returned empty data")
                        return {
                            "success": False,
                            "message": "Tushare API 返回数据为空",
                            "response_time": time.time() - start_time,
                            "details": None
                        }
                except ImportError:
                    logger.error(f"❌ [TEST] Tushare library not installed")
                    return {
                        "success": False,
                        "message": "Tushare 库未安装，请运行: pip install tushare",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    logger.error(f"❌ [TEST] Tushare API call failed: {e}")
                    return {
                        "success": False,
                        "message": f"Tushare API 调用失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif ds_type == "akshare":
                # AKShare 不需要 API Key，直接测试
                try:
                    import akshare as ak
                    # 使用更轻量级的接口测试 - 获取交易日历
                    # 这个接口数据量小，响应快，更适合测试连接
                    df = ak.tool_trade_date_hist_sina()

                    if df is not None and len(df) > 0:
                        response_time = time.time() - start_time
                        return {
                            "success": True,
                            "message": f"成功连接到 AKShare 数据源",
                            "response_time": response_time,
                            "details": {
                                "type": ds_type,
                                "test_result": f"获取交易日历成功（{len(df)} 条记录）"
                            }
                        }
                    else:
                        return {
                            "success": False,
                            "message": "AKShare API 返回数据为空",
                            "response_time": time.time() - start_time,
                            "details": None
                        }
                except ImportError:
                    return {
                        "success": False,
                        "message": "AKShare 库未安装，请运行: pip install akshare",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"AKShare API 调用失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif ds_type == "qmt":
                original_env: Dict[str, Optional[str]] = {}
                temp_env = {
                    "QMT_TOKEN": ds_config.api_key or "",
                }
                qmt_param_map = {
                    "data_dir": "QMT_DATA_DIR",
                    "listen_port": "QMT_LISTEN_PORT",
                    "listen_port_range": "QMT_LISTEN_PORT_RANGE",
                    "init_markets": "QMT_INIT_MARKETS",
                    "kline_mirror_markets": "QMT_KLINE_MIRROR_MARKETS",
                    "allow_optimize_addresses": "QMT_ALLOW_OPTIMIZE_ADDRESSES",
                    "history_start_time": "QMT_HISTORY_START_TIME",
                    "start_local_service": "QMT_START_LOCAL_SERVICE",
                    "kline_mirror_enabled": "QMT_KLINE_MIRROR_ENABLED",
                    "auto_download_history": "QMT_AUTO_DOWNLOAD_HISTORY",
                    "auto_download_financial": "QMT_AUTO_DOWNLOAD_FINANCIAL",
                    "auto_download_sector": "QMT_AUTO_DOWNLOAD_SECTOR",
                }

                for key, env_key in qmt_param_map.items():
                    value = (ds_config.config_params or {}).get(key)
                    if value is None:
                        continue
                    if isinstance(value, list):
                        temp_env[env_key] = ",".join(str(item) for item in value)
                    elif isinstance(value, bool):
                        temp_env[env_key] = str(value).lower()
                    else:
                        temp_env[env_key] = str(value)

                try:
                    for env_key, env_value in temp_env.items():
                        original_env[env_key] = os.getenv(env_key)
                        if env_value:
                            os.environ[env_key] = env_value

                    from app.services.data_sources.qmt_adapter import QMTAdapter

                    logger.info(
                        "QMT 测试连接开始: data_dir=%s, init_markets=%s, start_local_service=%s",
                        temp_env.get("QMT_DATA_DIR", ""),
                        temp_env.get("QMT_INIT_MARKETS", ""),
                        temp_env.get("QMT_START_LOCAL_SERVICE", ""),
                    )

                    adapter = QMTAdapter()
                    available = await asyncio.wait_for(
                        asyncio.to_thread(adapter.is_available),
                        timeout=15.0,
                    )
                    if not available:
                        logger.warning("QMT 测试连接失败: adapter.is_available() returned False")
                        return {
                            "success": False,
                            "message": "QMT 不可用：请确认 xtquant 已安装、QMT 已启动，且本地行情连接参数正确",
                            "response_time": time.time() - start_time,
                            "details": {
                                "type": ds_type,
                                "tested_params": sorted(list((ds_config.config_params or {}).keys())),
                            }
                        }

                    return {
                        "success": True,
                        "message": "成功连接到 QMT 数据源",
                        "response_time": time.time() - start_time,
                        "details": {
                            "type": ds_type,
                            "test_result": "QMT 可用，本地 QMT 连接检测通过",
                        }
                    }
                except asyncio.TimeoutError:
                    logger.error("QMT 测试连接超时: adapter.is_available() exceeded 15 seconds")
                    return {
                        "success": False,
                        "message": "QMT 测试超时：本地连接检测超过 15 秒，请检查 QMT 当前状态后重试",
                        "response_time": time.time() - start_time,
                        "details": {
                            "type": ds_type,
                            "tested_params": sorted(list((ds_config.config_params or {}).keys())),
                        }
                    }
                except ImportError:
                    return {
                        "success": False,
                        "message": "xtquant 库未安装，请先安装并确认运行环境支持 QMT",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"QMT 测试失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                finally:
                    for env_key, env_value in original_env.items():
                        if env_value is None:
                            os.environ.pop(env_key, None)
                        else:
                            os.environ[env_key] = env_value

            elif ds_type == "local":
                # 本地数据源 - 直接连接数据库检查是否有本地数据
                try:
                    from app.core.database import get_mongo_db
                    db = get_mongo_db()

                    # 检查是否有本地数据（data_source = "local"）
                    # 检查多个集合
                    collections_to_check = [
                        ("stock_basic_info", "source"),  # 股票基本信息
                        ("market_quotes", "data_source"),  # 实时行情
                        ("stock_financial_data", "data_source"),  # 财务数据
                        ("stock_news", "data_source")  # 新闻数据
                    ]

                    total_count = 0
                    collection_stats = []

                    for collection_name, field_name in collections_to_check:
                        collection = db[collection_name]
                        count = await collection.count_documents({field_name: "local"})
                        total_count += count
                        if count > 0:
                            collection_stats.append(f"{collection_name}: {count}条")

                    response_time = time.time() - start_time

                    if total_count > 0:
                        stats_msg = "、".join(collection_stats)
                        return {
                            "success": True,
                            "message": f"成功连接到本地数据源，共找到 {total_count} 条本地数据",
                            "response_time": response_time,
                            "details": {
                                "type": ds_type,
                                "test_result": f"数据库连接成功，{stats_msg}",
                                "total_records": total_count
                            }
                        }
                    else:
                        return {
                            "success": True,
                            "message": "成功连接到本地数据源，但暂无本地数据（可通过批量导入 API 接口导入数据）",
                            "response_time": response_time,
                            "details": {
                                "type": ds_type,
                                "test_result": "数据库连接成功，暂无本地数据",
                                "total_records": 0
                            }
                        }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"本地数据源连接失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif ds_type == "baostock":
                # BaoStock 不需要 API Key，直接测试登录
                try:
                    import baostock as bs
                    # 测试登录
                    lg = bs.login()

                    if lg.error_code == '0':
                        # 登录成功，测试获取数据
                        try:
                            # 获取交易日历（轻量级测试）
                            rs = bs.query_trade_dates(start_date="2024-01-01", end_date="2024-01-01")

                            if rs.error_code == '0':
                                response_time = time.time() - start_time
                                bs.logout()
                                return {
                                    "success": True,
                                    "message": f"成功连接到 BaoStock 数据源",
                                    "response_time": response_time,
                                    "details": {
                                        "type": ds_type,
                                        "test_result": "登录成功，获取交易日历成功"
                                    }
                                }
                            else:
                                bs.logout()
                                return {
                                    "success": False,
                                    "message": f"BaoStock 数据获取失败: {rs.error_msg}",
                                    "response_time": time.time() - start_time,
                                    "details": None
                                }
                        except Exception as e:
                            bs.logout()
                            return {
                                "success": False,
                                "message": f"BaoStock 数据获取异常: {str(e)}",
                                "response_time": time.time() - start_time,
                                "details": None
                            }
                    else:
                        return {
                            "success": False,
                            "message": f"BaoStock 登录失败: {lg.error_msg}",
                            "response_time": time.time() - start_time,
                            "details": None
                        }
                except ImportError:
                    return {
                        "success": False,
                        "message": "BaoStock 库未安装，请运行: pip install baostock",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"BaoStock API 调用失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif ds_type == "yahoo_finance":
                # Yahoo Finance 测试 - 需要代理访问
                if not ds_config.endpoint:
                    ds_config.endpoint = "https://query1.finance.yahoo.com"

                try:
                    # 规范化代理地址，确保有协议前缀
                    def normalize_proxy(proxy: str) -> str:
                        if not proxy:
                            return proxy
                        proxy = proxy.strip()
                        if not proxy.startswith(('http://', 'https://', 'socks5://', 'socks4://')):
                            proxy = f"http://{proxy}"
                        return proxy

                    # 获取代理配置
                    system_config = await self.get_system_config()
                    proxies = {}
                    proxy_used = False
                    if system_config and system_config.system_settings:
                        http_proxy = system_config.system_settings.get('http_proxy', '')
                        https_proxy = system_config.system_settings.get('https_proxy', '')
                        if http_proxy:
                            proxies['http'] = normalize_proxy(http_proxy)
                            proxy_used = True
                        if https_proxy:
                            proxies['https'] = normalize_proxy(https_proxy)
                            proxy_used = True

                    # 也检查环境变量
                    if not proxies:
                        env_http = os.environ.get('HTTP_PROXY', '')
                        env_https = os.environ.get('HTTPS_PROXY', '')
                        if env_http:
                            proxies['http'] = normalize_proxy(env_http)
                            proxy_used = True
                        if env_https:
                            proxies['https'] = normalize_proxy(env_https)
                            proxy_used = True

                    if not proxy_used:
                        logger.warning("⚠️ [TEST] Yahoo Finance 测试未配置代理，可能无法访问")
                    else:
                        logger.info(f"🔍 [TEST] Yahoo Finance 使用代理: {proxies}")

                    url = f"{ds_config.endpoint}/v8/finance/chart/AAPL"
                    params = {"interval": "1d", "range": "1d"}

                    # 添加浏览器 User-Agent，避免被 Yahoo Finance 拒绝
                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.5",
                    }

                    response = requests.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=15,
                        proxies=proxies if proxies else None
                    )

                    # 记录响应状态和头信息用于调试
                    logger.info(f"🔍 [TEST] Yahoo Finance 响应: status={response.status_code}, headers={dict(response.headers)}")

                    if response.status_code == 200:
                        data = response.json()
                        if "chart" in data and "result" in data["chart"]:
                            response_time = time.time() - start_time
                            proxy_msg = "（使用代理）" if proxy_used else "（直连）"
                            return {
                                "success": True,
                                "message": f"成功连接到 Yahoo Finance 数据源{proxy_msg}",
                                "response_time": response_time,
                                "details": {
                                    "type": ds_type,
                                    "endpoint": ds_config.endpoint,
                                    "test_result": "获取 AAPL 数据成功",
                                    "proxy_used": proxy_used
                                }
                            }
                        elif "chart" in data and "error" in data["chart"]:
                            error_info = data["chart"]["error"]
                            return {
                                "success": False,
                                "message": f"Yahoo Finance API 错误: {error_info.get('description', str(error_info))}",
                                "response_time": time.time() - start_time,
                                "details": None
                            }
                        else:
                            logger.warning(f"⚠️ [TEST] Yahoo Finance 返回未知格式: {data}")
                            return {
                                "success": False,
                                "message": "Yahoo Finance API 返回未知格式",
                                "response_time": time.time() - start_time,
                                "details": {"raw_response": str(data)[:500]}
                            }
                    elif response.status_code == 429:
                        # HTTP 429 说明代理连接成功，只是请求频率被限制
                        proxy_msg = "（使用代理）" if proxy_used else "（直连）"
                        return {
                            "success": True,
                            "message": f"代理连接正常{proxy_msg}，但 Yahoo Finance 请求频率受限（HTTP 429），请稍后再试",
                            "response_time": time.time() - start_time,
                            "details": {
                                "type": ds_type,
                                "endpoint": ds_config.endpoint,
                                "test_result": "代理连接成功，API 频率限制",
                                "proxy_used": proxy_used,
                                "note": "HTTP 429 表示请求过于频繁，稍后会自动恢复"
                            }
                        }
                    else:
                        # 记录响应体用于调试
                        try:
                            response_body = response.text[:500]
                        except Exception:
                            response_body = "无法读取响应体"
                        logger.warning(f"⚠️ [TEST] Yahoo Finance 错误响应: status={response.status_code}, body={response_body}")
                        return {
                            "success": False,
                            "message": f"Yahoo Finance API 返回错误: HTTP {response.status_code}",
                            "response_time": time.time() - start_time,
                            "details": {
                                "status_code": response.status_code,
                                "response_body": response_body,
                                "proxy_used": proxy_used
                            }
                        }
                except requests.exceptions.ProxyError as e:
                    return {
                        "success": False,
                        "message": "代理连接失败，请检查代理配置",
                        "response_time": time.time() - start_time,
                        "details": {"error": str(e)}
                    }
                except requests.exceptions.ConnectTimeout:
                    return {
                        "success": False,
                        "message": "连接超时，请检查网络或代理配置",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    error_msg = str(e)
                    if "ProxyError" in error_msg or "proxy" in error_msg.lower():
                        return {
                            "success": False,
                            "message": f"代理连接失败: {error_msg}",
                            "response_time": time.time() - start_time,
                            "details": None
                        }
                    return {
                        "success": False,
                        "message": f"Yahoo Finance API 调用失败: {error_msg}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif ds_type == "alpha_vantage":
                # 🔥 如果配置中的 API Key 包含 "..."（截断标记），需要验证是否是未修改的原值
                if api_key and "..." in api_key:
                    logger.info(f"🔍 [TEST] API Key contains '...' (truncated), checking if it matches database value")

                    # 从数据库中获取完整的 API Key
                    system_config = await self.get_system_config()
                    db_config = None
                    if system_config:
                        for ds in system_config.data_source_configs:
                            if ds.name == ds_config.name:
                                db_config = ds
                                break

                    if db_config and db_config.api_key:
                        # 对数据库中的完整 API Key 进行相同的截断处理
                        truncated_db_key = self._truncate_api_key(db_config.api_key)
                        logger.info(f"🔍 [TEST] Database API Key truncated: {truncated_db_key}")
                        logger.info(f"🔍 [TEST] Received API Key: {api_key}")

                        # 比较截断后的值
                        if api_key == truncated_db_key:
                            # 相同，说明用户没有修改，使用数据库中的完整值
                            api_key = db_config.api_key
                            used_db_credentials = True
                            logger.info(f"✅ [TEST] Truncated values match, using complete API Key from database (length: {len(api_key)})")
                        else:
                            # 不同，说明用户修改了但修改得不完整
                            logger.error(f"❌ [TEST] Truncated API Key doesn't match database value")
                            return {
                                "success": False,
                                "message": "API Key 格式错误：检测到截断标记但与数据库中的值不匹配，请输入完整的 API Key",
                                "response_time": time.time() - start_time,
                                "details": {
                                    "error": "truncated_key_mismatch",
                                    "received": api_key,
                                    "expected": truncated_db_key
                                }
                            }
                    else:
                        # 数据库中没有有效的 API Key，尝试从环境变量获取
                        logger.info(f"⚠️  [TEST] No valid API Key in database, trying environment variable")
                        env_key = os.getenv('ALPHA_VANTAGE_API_KEY')
                        if env_key:
                            api_key = env_key.strip().strip('"').strip("'")
                            used_env_credentials = True
                            logger.info(f"🔑 [TEST] Using ALPHA_VANTAGE_API_KEY from environment (length: {len(api_key)})")
                        else:
                            logger.error(f"❌ [TEST] No valid API Key in database or environment")
                            return {
                                "success": False,
                                "message": "API Key 无效：数据库和环境变量中均未配置有效的 API Key",
                                "response_time": time.time() - start_time,
                                "details": None
                            }

                # 如果 API Key 为空，尝试从数据库或环境变量获取
                elif not api_key:
                    logger.info(f"⚠️  [TEST] API Key is empty, trying to get from database")

                    # 从数据库中获取完整的 API Key
                    system_config = await self.get_system_config()
                    db_config = None
                    if system_config:
                        for ds in system_config.data_source_configs:
                            if ds.name == ds_config.name:
                                db_config = ds
                                break

                    if db_config and db_config.api_key and "..." not in db_config.api_key:
                        api_key = db_config.api_key
                        used_db_credentials = True
                        logger.info(f"🔑 [TEST] Using API Key from database (length: {len(api_key)})")
                    else:
                        # 如果数据库中也没有，尝试从环境变量获取
                        logger.info(f"⚠️  [TEST] No valid API Key in database, trying environment variable")
                        env_key = os.getenv('ALPHA_VANTAGE_API_KEY')
                        if env_key:
                            api_key = env_key.strip().strip('"').strip("'")
                            used_env_credentials = True
                            logger.info(f"🔑 [TEST] Using ALPHA_VANTAGE_API_KEY from environment (length: {len(api_key)})")
                        else:
                            logger.error(f"❌ [TEST] No valid API Key in config, database, or environment")
                            return {
                                "success": False,
                                "message": "API Key 无效：配置、数据库和环境变量中均未配置有效的 API Key",
                                "response_time": time.time() - start_time,
                                "details": None
                            }
                else:
                    # API Key 是完整的，直接使用
                    logger.info(f"✅ [TEST] Using complete API Key from config (length: {len(api_key)})")

                # 测试 Alpha Vantage API
                endpoint = ds_config.endpoint or "https://www.alphavantage.co"
                url = f"{endpoint}/query"
                params = {
                    "function": "TIME_SERIES_INTRADAY",
                    "symbol": "IBM",
                    "interval": "5min",
                    "apikey": api_key
                }

                try:
                    logger.info(f"🔌 [TEST] Calling Alpha Vantage API with key (length: {len(api_key)})")
                    response = requests.get(url, params=params, timeout=10)

                    if response.status_code == 200:
                        data = response.json()
                        logger.info(f"🔍 [TEST] Alpha Vantage API response keys: {list(data.keys()) if isinstance(data, dict) else 'not a dict'}")

                        if "Time Series (5min)" in data or "Meta Data" in data:
                            response_time = time.time() - start_time
                            logger.info(f"✅ [TEST] Alpha Vantage API call successful (response time: {response_time:.2f}s)")

                            # 构建消息，说明使用了哪个来源的凭证
                            credential_source = "配置"
                            if used_db_credentials:
                                credential_source = "数据库"
                            elif used_env_credentials:
                                credential_source = "环境变量"

                            return {
                                "success": True,
                                "message": f"成功连接到 Alpha Vantage 数据源（使用{credential_source}中的凭证）",
                                "response_time": response_time,
                                "details": {
                                    "type": ds_type,
                                    "endpoint": endpoint,
                                    "test_result": "API 密钥有效",
                                    "credential_source": credential_source,
                                    "used_db_credentials": used_db_credentials,
                                    "used_env_credentials": used_env_credentials
                                }
                            }
                        elif "Error Message" in data:
                            return {
                                "success": False,
                                "message": f"Alpha Vantage API 错误: {data['Error Message']}",
                                "response_time": time.time() - start_time,
                                "details": None
                            }
                        elif "Note" in data:
                            return {
                                "success": False,
                                "message": f"API 调用频率超限: {data['Note']}",
                                "response_time": time.time() - start_time,
                                "details": None
                            }
                        elif "Information" in data:
                            # Alpha Vantage 返回的 Information 字段通常包含 API 限制信息
                            info_msg = data["Information"]
                            if "premium" in info_msg.lower() or "limit" in info_msg.lower() or "call frequency" in info_msg.lower():
                                return {
                                    "success": False,
                                    "message": f"API 调用频率超限: {info_msg}",
                                    "response_time": time.time() - start_time,
                                    "details": None
                                }
                            else:
                                return {
                                    "success": False,
                                    "message": f"Alpha Vantage API 信息: {info_msg}",
                                    "response_time": time.time() - start_time,
                                    "details": None
                                }
                        else:
                            # 未知响应格式，记录详情
                            logger.warning(f"⚠️ [TEST] Alpha Vantage 返回未知格式: {data}")
                            return {
                                "success": False,
                                "message": f"Alpha Vantage API 返回未知格式: {list(data.keys()) if isinstance(data, dict) else str(data)[:100]}",
                                "response_time": time.time() - start_time,
                                "details": {"raw_response": str(data)[:500]}
                            }
                    else:
                        return {
                            "success": False,
                            "message": f"Alpha Vantage API 返回错误: HTTP {response.status_code}",
                            "response_time": time.time() - start_time,
                            "details": None
                        }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"Alpha Vantage API 调用失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            else:
                # 其他数据源类型 - 尝试从环境变量获取 API Key（如果需要）
                # 支持的环境变量映射
                env_key_map = {
                    "finnhub": "FINNHUB_API_KEY",
                    "polygon": "POLYGON_API_KEY",
                    "iex": "IEX_API_KEY",
                    "quandl": "QUANDL_API_KEY",
                }

                # 如果配置中没有 API Key，尝试从环境变量获取
                if ds_type in env_key_map and (not api_key or "..." in api_key):
                    env_var_name = env_key_map[ds_type]
                    env_key = os.getenv(env_var_name)
                    if env_key:
                        api_key = env_key.strip()
                        used_env_credentials = True
                        logger.info(f"🔑 使用环境变量中的 {ds_type.upper()} API Key ({env_var_name})")

                # 基本的端点测试
                if ds_config.endpoint:
                    try:
                        # 如果有 API Key，添加到请求中
                        headers = {}
                        params = {}

                        if api_key:
                            # 根据不同数据源的认证方式添加 API Key
                            if ds_type == "finnhub":
                                params["token"] = api_key
                            elif ds_type in ["polygon", "alpha_vantage"]:
                                params["apiKey"] = api_key
                            elif ds_type == "iex":
                                params["token"] = api_key
                            else:
                                # 默认使用 header 认证
                                headers["Authorization"] = f"Bearer {api_key}"

                        response = requests.get(ds_config.endpoint, params=params, headers=headers, timeout=10)
                        response_time = time.time() - start_time

                        if response.status_code < 500:
                            return {
                                "success": True,
                                "message": f"成功连接到数据源 {ds_config.name}",
                                "response_time": response_time,
                                "details": {
                                    "type": ds_type,
                                    "endpoint": ds_config.endpoint,
                                    "status_code": response.status_code,
                                    "used_env_credentials": used_env_credentials
                                }
                            }
                        else:
                            return {
                                "success": False,
                                "message": f"数据源返回服务器错误: HTTP {response.status_code}",
                                "response_time": response_time,
                                "details": None
                            }
                    except Exception as e:
                        return {
                            "success": False,
                            "message": f"连接失败: {str(e)}",
                            "response_time": time.time() - start_time,
                            "details": None
                        }
                else:
                    return {
                        "success": False,
                        "message": f"不支持的数据源类型: {ds_type}，且未配置端点",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

        except Exception as e:
            response_time = time.time() - start_time
            logger.error(f"❌ 测试数据源配置失败: {e}")
            return {
                "success": False,
                "message": f"连接失败: {str(e)}",
                "response_time": response_time,
                "details": None
            }
    
    async def test_database_config(self, db_config: DatabaseConfig) -> Dict[str, Any]:
        """测试数据库配置 - 真实连接测试"""
        start_time = time.time()
        try:
            db_type = db_config.type.value if hasattr(db_config.type, 'value') else str(db_config.type)

            logger.info(f"🧪 测试数据库配置: {db_config.name} ({db_type})")
            logger.info(f"📍 连接地址: {db_config.host}:{db_config.port}")

            # 根据不同的数据库类型进行测试
            if db_type == "mongodb":
                try:
                    from motor.motor_asyncio import AsyncIOMotorClient
                    import os

                    # 🔥 优先使用环境变量中的完整连接信息（包括host、用户名、密码）
                    host = db_config.host
                    port = db_config.port
                    username = db_config.username
                    password = db_config.password
                    database = db_config.database
                    auth_source = None
                    used_env_config = False

                    # 检测是否在 Docker 环境中
                    is_docker = os.path.exists('/.dockerenv') or os.getenv('DOCKER_CONTAINER') == 'true'

                    # 如果配置中没有用户名密码，尝试从环境变量获取完整配置
                    if not username or not password:
                        env_host = os.getenv('MONGODB_HOST')
                        env_port = os.getenv('MONGODB_PORT')
                        env_username = os.getenv('MONGODB_USERNAME')
                        env_password = os.getenv('MONGODB_PASSWORD')
                        env_auth_source = os.getenv('MONGODB_AUTH_SOURCE', 'admin')

                        if env_username and env_password:
                            username = env_username
                            password = env_password
                            auth_source = env_auth_source
                            used_env_config = True

                            # 如果环境变量中有 host 配置，也使用它
                            if env_host:
                                host = env_host
                                # 🔥 Docker 环境下，将 localhost 替换为 mongodb
                                if is_docker and host == 'localhost':
                                    host = 'mongodb'
                                    logger.info(f"🐳 检测到 Docker 环境，将 host 从 localhost 改为 mongodb")

                            if env_port:
                                port = int(env_port)

                            logger.info(f"🔑 使用环境变量中的 MongoDB 配置 (host={host}, port={port}, authSource={auth_source})")

                    # 如果配置中没有数据库名，尝试从环境变量获取
                    if not database:
                        env_database = os.getenv('MONGODB_DATABASE')
                        if env_database:
                            database = env_database
                            logger.info(f"📦 使用环境变量中的数据库名: {database}")

                    # 从连接参数中获取 authSource（如果有）
                    if not auth_source and db_config.connection_params:
                        auth_source = db_config.connection_params.get('authSource')

                    # 构建连接字符串
                    if username and password:
                        connection_string = f"mongodb://{username}:{password}@{host}:{port}"
                    else:
                        connection_string = f"mongodb://{host}:{port}"

                    if database:
                        connection_string += f"/{database}"

                    # 添加连接参数
                    params_list = []

                    # 如果有 authSource，添加到参数中
                    if auth_source:
                        params_list.append(f"authSource={auth_source}")

                    # 添加其他连接参数
                    if db_config.connection_params:
                        for k, v in db_config.connection_params.items():
                            if k != 'authSource':  # authSource 已经添加过了
                                params_list.append(f"{k}={v}")

                    if params_list:
                        connection_string += f"?{'&'.join(params_list)}"

                    logger.info(f"🔗 连接字符串: {connection_string.replace(password or '', '***') if password else connection_string}")

                    # 创建客户端并测试连接
                    client = AsyncIOMotorClient(
                        connection_string,
                        serverSelectionTimeoutMS=5000  # 5秒超时
                    )

                    # 如果指定了数据库，测试该数据库的访问权限
                    if database:
                        # 测试指定数据库的访问（不需要管理员权限）
                        db = client[database]
                        # 尝试列出集合（如果没有权限会报错）
                        collections = await db.list_collection_names()
                        test_result = f"数据库 '{database}' 可访问，包含 {len(collections)} 个集合"
                    else:
                        # 如果没有指定数据库，只执行 ping 命令
                        await client.admin.command('ping')
                        test_result = "连接成功"

                    response_time = time.time() - start_time

                    # 关闭连接
                    client.close()

                    return {
                        "success": True,
                        "message": f"成功连接到 MongoDB 数据库",
                        "response_time": response_time,
                        "details": {
                            "type": db_type,
                            "host": host,
                            "port": port,
                            "database": database,
                            "auth_source": auth_source,
                            "test_result": test_result,
                            "used_env_config": used_env_config
                        }
                    }
                except ImportError:
                    return {
                        "success": False,
                        "message": "Motor 库未安装，请运行: pip install motor",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    error_msg = str(e)
                    logger.error(f"❌ MongoDB 连接测试失败: {error_msg}")

                    if "Authentication failed" in error_msg or "auth failed" in error_msg.lower():
                        message = "认证失败，请检查用户名和密码"
                    elif "requires authentication" in error_msg.lower():
                        message = "需要认证，请配置用户名和密码"
                    elif "not authorized" in error_msg.lower():
                        message = "权限不足，请检查用户权限配置"
                    elif "Connection refused" in error_msg:
                        message = "连接被拒绝，请检查主机地址和端口"
                    elif "timed out" in error_msg.lower():
                        message = "连接超时，请检查网络和防火墙设置"
                    elif "No servers found" in error_msg:
                        message = "找不到服务器，请检查主机地址和端口"
                    else:
                        message = f"连接失败: {error_msg}"

                    return {
                        "success": False,
                        "message": message,
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif db_type == "redis":
                try:
                    import redis.asyncio as aioredis
                    import os

                    # 🔥 优先使用环境变量中的完整 Redis 配置（包括host、密码）
                    host = db_config.host
                    port = db_config.port
                    password = db_config.password
                    database = db_config.database
                    used_env_config = False

                    # 检测是否在 Docker 环境中
                    is_docker = os.path.exists('/.dockerenv') or os.getenv('DOCKER_CONTAINER') == 'true'

                    # 如果配置中没有密码，尝试从环境变量获取完整配置
                    if not password:
                        env_host = os.getenv('REDIS_HOST')
                        env_port = os.getenv('REDIS_PORT')
                        env_password = os.getenv('REDIS_PASSWORD')

                        if env_password:
                            password = env_password
                            used_env_config = True

                            # 如果环境变量中有 host 配置，也使用它
                            if env_host:
                                host = env_host
                                # 🔥 Docker 环境下，将 localhost 替换为 redis
                                if is_docker and host == 'localhost':
                                    host = 'redis'
                                    logger.info(f"🐳 检测到 Docker 环境，将 Redis host 从 localhost 改为 redis")

                            if env_port:
                                port = int(env_port)

                            logger.info(f"🔑 使用环境变量中的 Redis 配置 (host={host}, port={port})")

                    # 如果配置中没有数据库编号，尝试从环境变量获取
                    if database is None:
                        env_db = os.getenv('REDIS_DB')
                        if env_db:
                            database = int(env_db)
                            logger.info(f"📦 使用环境变量中的 Redis 数据库编号: {database}")

                    # 构建连接参数
                    redis_params = {
                        "host": host,
                        "port": port,
                        "decode_responses": True,
                        "socket_connect_timeout": 5
                    }

                    if password:
                        redis_params["password"] = password

                    if database is not None:
                        redis_params["db"] = int(database)

                    # 创建连接并测试
                    redis_client = await aioredis.from_url(
                        f"redis://{host}:{port}",
                        **redis_params
                    )

                    # 执行 PING 命令
                    await redis_client.ping()

                    # 获取服务器信息
                    info = await redis_client.info("server")

                    response_time = time.time() - start_time

                    # 关闭连接
                    await redis_client.close()

                    return {
                        "success": True,
                        "message": f"成功连接到 Redis 数据库",
                        "response_time": response_time,
                        "details": {
                            "type": db_type,
                            "host": host,
                            "port": port,
                            "database": database,
                            "redis_version": info.get("redis_version", "unknown"),
                            "used_env_config": used_env_config
                        }
                    }
                except ImportError:
                    return {
                        "success": False,
                        "message": "Redis 库未安装，请运行: pip install redis",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    error_msg = str(e)
                    if "WRONGPASS" in error_msg or "Authentication" in error_msg:
                        message = "认证失败，请检查密码"
                    elif "Connection refused" in error_msg:
                        message = "连接被拒绝，请检查主机地址和端口"
                    elif "timed out" in error_msg.lower():
                        message = "连接超时，请检查网络和防火墙设置"
                    else:
                        message = f"连接失败: {error_msg}"

                    return {
                        "success": False,
                        "message": message,
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif db_type == "mysql":
                try:
                    import aiomysql

                    # 创建连接
                    conn = await aiomysql.connect(
                        host=db_config.host,
                        port=db_config.port,
                        user=db_config.username,
                        password=db_config.password,
                        db=db_config.database,
                        connect_timeout=5
                    )

                    # 执行测试查询
                    async with conn.cursor() as cursor:
                        await cursor.execute("SELECT VERSION()")
                        version = await cursor.fetchone()

                    response_time = time.time() - start_time

                    # 关闭连接
                    conn.close()

                    return {
                        "success": True,
                        "message": f"成功连接到 MySQL 数据库",
                        "response_time": response_time,
                        "details": {
                            "type": db_type,
                            "host": db_config.host,
                            "port": db_config.port,
                            "database": db_config.database,
                            "version": version[0] if version else "unknown"
                        }
                    }
                except ImportError:
                    return {
                        "success": False,
                        "message": "aiomysql 库未安装，请运行: pip install aiomysql",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    error_msg = str(e)
                    if "Access denied" in error_msg:
                        message = "访问被拒绝，请检查用户名和密码"
                    elif "Unknown database" in error_msg:
                        message = f"数据库 '{db_config.database}' 不存在"
                    elif "Can't connect" in error_msg:
                        message = "无法连接，请检查主机地址和端口"
                    else:
                        message = f"连接失败: {error_msg}"

                    return {
                        "success": False,
                        "message": message,
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif db_type == "postgresql":
                try:
                    import asyncpg

                    # 创建连接
                    conn = await asyncpg.connect(
                        host=db_config.host,
                        port=db_config.port,
                        user=db_config.username,
                        password=db_config.password,
                        database=db_config.database,
                        timeout=5
                    )

                    # 执行测试查询
                    version = await conn.fetchval("SELECT version()")

                    response_time = time.time() - start_time

                    # 关闭连接
                    await conn.close()

                    return {
                        "success": True,
                        "message": f"成功连接到 PostgreSQL 数据库",
                        "response_time": response_time,
                        "details": {
                            "type": db_type,
                            "host": db_config.host,
                            "port": db_config.port,
                            "database": db_config.database,
                            "version": version.split()[1] if version else "unknown"
                        }
                    }
                except ImportError:
                    return {
                        "success": False,
                        "message": "asyncpg 库未安装，请运行: pip install asyncpg",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    error_msg = str(e)
                    if "password authentication failed" in error_msg:
                        message = "密码认证失败，请检查用户名和密码"
                    elif "does not exist" in error_msg:
                        message = f"数据库 '{db_config.database}' 不存在"
                    elif "Connection refused" in error_msg:
                        message = "连接被拒绝，请检查主机地址和端口"
                    else:
                        message = f"连接失败: {error_msg}"

                    return {
                        "success": False,
                        "message": message,
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            elif db_type == "sqlite":
                try:
                    import aiosqlite

                    # SQLite 使用文件路径，不需要 host/port
                    db_path = db_config.database or db_config.host

                    # 创建连接
                    async with aiosqlite.connect(db_path, timeout=5) as conn:
                        # 执行测试查询
                        async with conn.execute("SELECT sqlite_version()") as cursor:
                            version = await cursor.fetchone()

                    response_time = time.time() - start_time

                    return {
                        "success": True,
                        "message": f"成功连接到 SQLite 数据库",
                        "response_time": response_time,
                        "details": {
                            "type": db_type,
                            "database": db_path,
                            "version": version[0] if version else "unknown"
                        }
                    }
                except ImportError:
                    return {
                        "success": False,
                        "message": "aiosqlite 库未安装，请运行: pip install aiosqlite",
                        "response_time": time.time() - start_time,
                        "details": None
                    }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"连接失败: {str(e)}",
                        "response_time": time.time() - start_time,
                        "details": None
                    }

            else:
                return {
                    "success": False,
                    "message": f"不支持的数据库类型: {db_type}",
                    "response_time": time.time() - start_time,
                    "details": None
                }

        except Exception as e:
            response_time = time.time() - start_time
            logger.error(f"❌ 测试数据库配置失败: {e}")
            return {
                "success": False,
                "message": f"连接失败: {str(e)}",
                "response_time": response_time,
                "details": None
            }

    # ========== 数据库配置管理 ==========

    async def add_database_config(self, db_config: DatabaseConfig) -> bool:
        """添加数据库配置"""
        try:
            logger.info(f"➕ 添加数据库配置: {db_config.name}")

            config = await self.get_system_config()
            if not config:
                logger.error("❌ 系统配置为空")
                return False

            # 检查是否已存在同名配置
            for existing_db in config.database_configs:
                if existing_db.name == db_config.name:
                    logger.error(f"❌ 数据库配置 '{db_config.name}' 已存在")
                    return False

            # 添加新配置
            config.database_configs.append(db_config)

            # 保存配置
            result = await self.save_system_config(config)
            if result:
                logger.info(f"✅ 数据库配置 '{db_config.name}' 添加成功")
            else:
                logger.error(f"❌ 数据库配置 '{db_config.name}' 添加失败")

            return result

        except Exception as e:
            logger.error(f"❌ 添加数据库配置失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def update_database_config(self, db_config: DatabaseConfig) -> bool:
        """更新数据库配置"""
        try:
            logger.info(f"🔄 更新数据库配置: {db_config.name}")

            config = await self.get_system_config()
            if not config:
                logger.error("❌ 系统配置为空")
                return False

            # 查找并更新配置
            found = False
            for i, existing_db in enumerate(config.database_configs):
                if existing_db.name == db_config.name:
                    config.database_configs[i] = db_config
                    found = True
                    break

            if not found:
                logger.error(f"❌ 数据库配置 '{db_config.name}' 不存在")
                return False

            # 保存配置
            result = await self.save_system_config(config)
            if result:
                logger.info(f"✅ 数据库配置 '{db_config.name}' 更新成功")
            else:
                logger.error(f"❌ 数据库配置 '{db_config.name}' 更新失败")

            return result

        except Exception as e:
            logger.error(f"❌ 更新数据库配置失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def delete_database_config(self, db_name: str) -> bool:
        """删除数据库配置"""
        try:
            logger.info(f"🗑️ 删除数据库配置: {db_name}")

            config = await self.get_system_config()
            if not config:
                logger.error("❌ 系统配置为空")
                return False

            # 记录原始数量
            original_count = len(config.database_configs)

            # 删除指定配置
            config.database_configs = [
                db for db in config.database_configs
                if db.name != db_name
            ]

            new_count = len(config.database_configs)

            if new_count == original_count:
                logger.error(f"❌ 数据库配置 '{db_name}' 不存在")
                return False

            # 保存配置
            result = await self.save_system_config(config)
            if result:
                logger.info(f"✅ 数据库配置 '{db_name}' 删除成功")
            else:
                logger.error(f"❌ 数据库配置 '{db_name}' 删除失败")

            return result

        except Exception as e:
            logger.error(f"❌ 删除数据库配置失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def get_database_config(self, db_name: str) -> Optional[DatabaseConfig]:
        """获取指定的数据库配置"""
        try:
            config = await self.get_system_config()
            if not config:
                return None

            for db in config.database_configs:
                if db.name == db_name:
                    return db

            return None

        except Exception as e:
            logger.error(f"❌ 获取数据库配置失败: {e}")
            return None

    async def get_database_configs(self) -> List[DatabaseConfig]:
        """获取所有数据库配置"""
        try:
            config = await self.get_system_config()
            if not config:
                return []

            return config.database_configs

        except Exception as e:
            logger.error(f"❌ 获取数据库配置列表失败: {e}")
            return []

    # ========== 模型目录管理 ==========

    async def get_model_catalog(self) -> List[ModelCatalog]:
        """获取所有模型目录"""
        try:
            db = await self._get_db()
            catalog_collection = db.model_catalog

            catalogs = []
            async for doc in catalog_collection.find():
                catalogs.append(ModelCatalog(**doc))

            return catalogs
        except Exception as e:
            print(f"获取模型目录失败: {e}")
            return []

    async def get_provider_models(self, provider: str) -> Optional[ModelCatalog]:
        """获取指定厂家的模型目录"""
        try:
            db = await self._get_db()
            catalog_collection = db.model_catalog

            doc = await catalog_collection.find_one({"provider": provider})
            if doc:
                return ModelCatalog(**doc)
            return None
        except Exception as e:
            print(f"获取厂家模型目录失败: {e}")
            return None

    async def save_model_catalog(self, catalog: ModelCatalog) -> bool:
        """保存或更新模型目录"""
        try:
            db = await self._get_db()
            catalog_collection = db.model_catalog

            catalog.updated_at = now_tz()

            # 更新或插入
            result = await catalog_collection.replace_one(
                {"provider": catalog.provider},
                catalog.model_dump(by_alias=True, exclude={"id"}),
                upsert=True
            )

            return result.acknowledged
        except Exception as e:
            print(f"保存模型目录失败: {e}")
            return False

    async def delete_model_catalog(self, provider: str, cleanup_configs: bool = True) -> bool:
        """删除模型目录

        Args:
            provider: 厂家名称
            cleanup_configs: 是否同时清理引用该厂家模型的大模型配置（默认True）

        Returns:
            bool: 是否删除成功
        """
        try:
            logger.info(f"🗑️ 删除模型目录: {provider}, cleanup_configs={cleanup_configs}")

            db = await self._get_db()
            catalog_collection = db.model_catalog

            # 🔥 如果需要清理配置，先删除引用该厂家的所有大模型配置
            if cleanup_configs:
                config = await self.get_system_config()
                if config:
                    original_count = len(config.llm_configs)

                    # 过滤掉该厂家的所有配置
                    config.llm_configs = [
                        llm for llm in config.llm_configs
                        if str(llm.provider.value if hasattr(llm.provider, 'value') else llm.provider).lower() != provider.lower()
                    ]

                    removed_count = original_count - len(config.llm_configs)
                    if removed_count > 0:
                        logger.info(f"🧹 清理了 {removed_count} 个引用 {provider} 的大模型配置")
                        await self.save_system_config(config)

            # 删除模型目录
            result = await catalog_collection.delete_one({"provider": provider})

            if result.deleted_count > 0:
                logger.info(f"✅ 模型目录删除成功: {provider}")
                return True
            else:
                logger.warning(f"⚠️ 未找到模型目录: {provider}")
                return False

        except Exception as e:
            logger.error(f"❌ 删除模型目录失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def init_default_model_catalog(self) -> bool:
        """初始化默认模型目录"""
        try:
            db = await self._get_db()
            catalog_collection = db.model_catalog

            # 检查是否已有数据
            count = await catalog_collection.count_documents({})
            if count > 0:
                print("模型目录已存在，跳过初始化")
                return True

            # 创建默认目录
            default_catalogs = self._get_default_model_catalog()

            for catalog_data in default_catalogs:
                catalog = ModelCatalog(**catalog_data)
                await self.save_model_catalog(catalog)

            print(f"✅ 初始化了 {len(default_catalogs)} 个厂家的模型目录")
            return True
        except Exception as e:
            print(f"初始化模型目录失败: {e}")
            return False

    def _get_default_model_catalog(self) -> List[Dict[str, Any]]:
        """获取默认模型目录数据（2026-11 按各官方渠道核实更新）"""
        return [
            {
                "provider": "modelflare",
                "provider_name": "Modelflare",
                "models": [{'name': 'gpt-5.6-sol',
                  'display_name': 'GPT-5.6 Sol',
                  'description': 'OpenAI 旗舰模型，Modelflare 实测推荐（一把 Key 多厂路由，价格见 modelflare.dev/pricing）',
                  'context_length': 128000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'claude-fable-5-2',
                  'display_name': 'Claude Fable 5.2',
                  'description': 'Anthropic Claude 对话模型（经 Modelflare 网关路由）',
                  'context_length': 200000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'claude-opus-5-5',
                  'display_name': 'Claude Opus 5.5',
                  'description': 'Anthropic Claude 高端模型（经 Modelflare 网关路由）',
                  'context_length': 200000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'glm-5.3-flash',
                  'display_name': 'GLM 5.3 Flash',
                  'description': '智谱 GLM 高速模型，需 API Key 分组开通 GLM 渠道（详见 docs.modelflare.dev 模型与分组）',
                  'context_length': 128000,
                  'currency': 'CNY',
                  'capabilities': ['chat']}]
            },
            {
                "provider": "x6",
                "provider_name": "X6.AI",
                "models": [{'name': 'zhipu/glm-5.3-flash-discount',
                  'display_name': 'GLM 5.3 Flash Discount (X6.AI)',
                  'description': '智谱 GLM 高速模型折扣版，经 X6.AI 网关路由（默认测试模型）',
                  'context_length': 128000,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'deepseek/deepseek-chat',
                  'display_name': 'DeepSeek Chat (X6.AI)',
                  'description': 'DeepSeek 对话模型，经 X6.AI 网关路由',
                  'context_length': 128000,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling']}]
            },
            {
                "provider": "dashscope",
                "provider_name": "通义千问（百炼）",
                "models": [{'name': 'qwen4-max',
                  'display_name': 'Qwen4 Max',
                  'description': '阿里最新旗舰，百万上下文（0-1M 档 ¥10/¥30）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.01,
                  'output_price_per_1k': 0.03,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-09'},
                 {'name': 'qwen3.8-max',
                  'display_name': 'Qwen3.8 Max',
                  'description': '阿里旗舰模型（¥12/¥36 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.012,
                  'output_price_per_1k': 0.036,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-08'},
                 {'name': 'qwen3.7-max',
                  'display_name': 'Qwen3.7 Max',
                  'description': '阿里上一代旗舰（¥12/¥36 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.012,
                  'output_price_per_1k': 0.036,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-06'},
                 {'name': 'qwen3.7-plus',
                  'display_name': 'Qwen3.7 Plus',
                  'description': '阿里平衡主力（0-256K 档 ¥2/¥8 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.008,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-06'},
                 {'name': 'qwen-plus',
                  'display_name': 'Qwen Plus',
                  'description': '阿里经典平衡模型（0-128K 档 ¥0.8/¥2）',
                  'context_length': 1024000,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.0008,
                  'output_price_per_1k': 0.002,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2025-01'},
                 {'name': 'qwen-flash',
                  'display_name': 'Qwen Flash',
                  'description': '阿里快速经济模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2025-07'},
                 {'name': 'qwen3.8-flash',
                  'display_name': 'Qwen3.8 Flash',
                  'description': '阿里新一代快速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-08'}]
            },
            {
                "provider": "openai",
                "provider_name": "OpenAI",
                "models": [{'name': 'gpt-6.2-astra',
                  'display_name': 'GPT-6.2 Astra',
                  'description': 'OpenAI 最新旗舰推理模型，适合复杂编程与研究（2026-11-18 发布）',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.04,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-11-18'},
                 {'name': 'gpt-6.1-terra',
                  'display_name': 'GPT-6.1 Terra',
                  'description': 'OpenAI 推理模型，编程与专业工作高性价比之选',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.001,
                  'output_price_per_1k': 0.005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-09'},
                 {'name': 'gpt-6.1-sol',
                  'display_name': 'GPT-6.1 Sol',
                  'description': 'OpenAI 日常任务主力模型，均衡性能与价格',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.01,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-04'},
                 {'name': 'gpt-6-luna',
                  'display_name': 'GPT-6 Luna',
                  'description': 'OpenAI 最高性价比模型，适合大批量轻量任务',
                  'context_length': 1050000,
                  'max_tokens': 130000,
                  'input_price_per_1k': 0.0001,
                  'output_price_per_1k': 0.0005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-05'},
                 {'name': 'gpt-5.5',
                  'display_name': 'GPT-5.5',
                  'description': 'OpenAI 上一代旗舰，广泛兼容',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.005,
                  'output_price_per_1k': 0.03,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2025-12'},
                 {'name': 'gpt-5.4-mini',
                  'display_name': 'GPT-5.4 Mini',
                  'description': 'OpenAI 轻量快速模型',
                  'context_length': 400000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.00075,
                  'output_price_per_1k': 0.0045,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2025-08'},
                 {'name': 'gpt-5.4-nano',
                  'display_name': 'GPT-5.4 Nano',
                  'description': 'OpenAI 最轻量模型，成本最低',
                  'context_length': 400000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.0002,
                  'output_price_per_1k': 0.00125,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2025-08'},
                 {'name': 'gpt-5.3-codex',
                  'display_name': 'GPT-5.3 Codex',
                  'description': 'OpenAI 代码专用模型',
                  'context_length': 400000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.00175,
                  'output_price_per_1k': 0.014,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-02'}]
            },
            {
                "provider": "anthropic",
                "provider_name": "Anthropic",
                "models": [{'name': 'claude-fable-5-2',
                  'display_name': 'Claude Fable 5.2',
                  'description': 'Anthropic 最新最强模型，深度推理与代理任务',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.04,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-11'},
                 {'name': 'claude-opus-5-5',
                  'display_name': 'Claude Opus 5.5',
                  'description': 'Anthropic 高端模型，复杂任务首选',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.004,
                  'output_price_per_1k': 0.02,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-06'},
                 {'name': 'claude-sonnet-5-5',
                  'display_name': 'Claude Sonnet 5.5',
                  'description': 'Anthropic 主力模型，性能与速度均衡',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.01,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-06'},
                 {'name': 'claude-haiku-5-5',
                  'display_name': 'Claude Haiku 5.5',
                  'description': 'Anthropic 快速经济模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.0001,
                  'output_price_per_1k': 0.0005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-06'},
                 {'name': 'claude-sonnet-5',
                  'display_name': 'Claude Sonnet 5',
                  'description': 'Anthropic 上一代主力模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.01,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-01'},
                 {'name': 'claude-opus-5',
                  'display_name': 'Claude Opus 5',
                  'description': 'Anthropic 上一代高端模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.005,
                  'output_price_per_1k': 0.025,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-05'},
                 {'name': 'claude-sonnet-4-6',
                  'display_name': 'Claude Sonnet 4.6',
                  'description': 'Anthropic 经典主力模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.003,
                  'output_price_per_1k': 0.015,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2025-08'},
                 {'name': 'claude-haiku-4-5',
                  'display_name': 'Claude Haiku 4.5',
                  'description': 'Anthropic 经典快速模型',
                  'context_length': 200000,
                  'max_tokens': 64000,
                  'input_price_per_1k': 0.001,
                  'output_price_per_1k': 0.005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2025-10'}]
            },
            {
                "provider": "google",
                "provider_name": "Google Gemini",
                "models": [{'name': 'gemini-4-argon',
                  'display_name': 'Gemini 4 Argon',
                  'description': 'Google 最新旗舰（2026-12-01 起标准价 $4/$20，此前限时 $2/$10）',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.004,
                  'output_price_per_1k': 0.02,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-03'},
                 {'name': 'gemini-3.8-flash',
                  'display_name': 'Gemini 3.8 Flash',
                  'description': 'Google 新一代快速模型（12-31 前限时 $0.75/$3.75）',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.00075,
                  'output_price_per_1k': 0.00375,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-08'},
                 {'name': 'gemini-3.6-flash',
                  'display_name': 'Gemini 3.6 Flash',
                  'description': 'Google 快速均衡模型',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.00075,
                  'output_price_per_1k': 0.00375,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision'],
                  'release_date': '2026-03'}]
            },
            {
                "provider": "deepseek",
                "provider_name": "DeepSeek",
                "models": [{'name': 'deepseek-flash',
                  'display_name': 'DeepSeek Flash（V4.1-Flash-1017）',
                  'description': 'DeepSeek 最新快速模型，100 万上下文；高峰 $0.3/$1.2、空闲半价',
                  'context_length': 1048576,
                  'max_tokens': 384000,
                  'input_price_per_1k': 0.0003,
                  'output_price_per_1k': 0.0012,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'deepseek-v4-pro',
                  'display_name': 'DeepSeek V4 Pro（0813）',
                  'description': 'DeepSeek 旗舰推理模型；高峰 $1.32/$3.96、空闲半价',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.00132,
                  'output_price_per_1k': 0.00396,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-08'}]
            },
            {
                "provider": "zhipu",
                "provider_name": "智谱 GLM",
                "models": [{'name': 'glm-5.3',
                  'display_name': 'GLM-5.3',
                  'description': '智谱旗舰（¥8/¥28 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.028,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'glm-5.3-flash',
                  'display_name': 'GLM-5.3 Flash',
                  'description': '智谱高速免费档主力（¥0.8/¥2.8 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.0008,
                  'output_price_per_1k': 0.0028,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'glm-5.3-flashx',
                  'display_name': 'GLM-5.3 FlashX',
                  'description': '智谱极速版（¥2/¥7 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.007,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'glm-5.2',
                  'display_name': 'GLM-5.2',
                  'description': '智谱上一代旗舰（¥8/¥28 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.028,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-07'}]
            },
            {
                "provider": "kimi",
                "provider_name": "Kimi（月之暗面）",
                "models": [{'name': 'kimi-k3.1-pro',
                  'display_name': 'Kimi K3.1 Pro',
                  'description': '月之暗面旗舰（¥13/¥68 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.013,
                  'output_price_per_1k': 0.068,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-09'},
                 {'name': 'kimi-k3.1-pro-highspeed',
                  'display_name': 'Kimi K3.1 Pro Highspeed',
                  'description': '旗舰高速版（¥26/¥136 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.026,
                  'output_price_per_1k': 0.136,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-09'},
                 {'name': 'kimi-k3',
                  'display_name': 'Kimi K3',
                  'description': '上一代旗舰（¥20/¥100 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.02,
                  'output_price_per_1k': 0.1,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-05'},
                 {'name': 'kimi-k2.7-code',
                  'display_name': 'Kimi K2.7 Code',
                  'description': '代码专用模型（2026-12 底下线，¥6.5/¥27）',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.0065,
                  'output_price_per_1k': 0.027,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-04'},
                 {'name': 'kimi-k2.6',
                  'display_name': 'Kimi K2.6',
                  'description': '经典模型（2026-12 底下线，¥6.5/¥27）',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.0065,
                  'output_price_per_1k': 0.027,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-03'}]
            },
            {
                "provider": "qianfan",
                "provider_name": "百度千帆",
                "models": [{'name': 'ernie-5.5-flash-preview',
                  'display_name': '文心 5.5 Flash Preview',
                  'description': '百度最新模型（忙时 ¥2/¥8、闲时 ¥1/¥4 每百万 tokens；权重 2026-11-25 开源）',
                  'context_length': 131072,
                  'max_tokens': 32768,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.008,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-11-11'}]
            },
            {
                "provider": "siliconflow",
                "provider_name": "SiliconFlow 硅基流动",
                "models": [{'name': 'deepseek-ai/DeepSeek-V4.1-Flash',
                  'display_name': 'DeepSeek V4.1 Flash',
                  'description': 'DeepSeek 最新快速模型（忙时 ¥2/¥8 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.008,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'deepseek-ai/DeepSeek-V4-Pro',
                  'display_name': 'DeepSeek V4 Pro',
                  'description': 'DeepSeek 旗舰（¥12/¥24 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.012,
                  'output_price_per_1k': 0.024,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-08'},
                 {'name': 'deepseek-ai/DeepSeek-V3.2',
                  'display_name': 'DeepSeek V3.2',
                  'description': 'DeepSeek 经典模型（¥4/¥6 每百万 tokens）',
                  'context_length': 163840,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.004,
                  'output_price_per_1k': 0.006,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2025-12'},
                 {'name': 'zai-org/GLM-5.3',
                  'display_name': 'GLM-5.3',
                  'description': '智谱旗舰（¥8/¥28 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.028,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'zai-org/GLM-5.3-Flash',
                  'display_name': 'GLM-5.3 Flash',
                  'description': '智谱高速模型（¥0.8/¥2.8 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.0008,
                  'output_price_per_1k': 0.0028,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-10'},
                 {'name': 'zai-org/GLM-5.2',
                  'display_name': 'GLM-5.2',
                  'description': '智谱上一代旗舰（¥8/¥28 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.028,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-07'},
                 {'name': 'moonshotai/Kimi-K2.7-Code',
                  'display_name': 'Kimi K2.7 Code',
                  'description': '月之暗面代码模型（¥6.5/¥27 每百万 tokens）',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.0065,
                  'output_price_per_1k': 0.027,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-04'},
                 {'name': 'Qwen/Qwen3.8-27B',
                  'display_name': 'Qwen3.8 27B',
                  'description': '阿里开源模型（¥3/¥12 每百万 tokens）',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.003,
                  'output_price_per_1k': 0.012,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-08'},
                 {'name': 'Qwen/Qwen3.6-35B-A3B',
                  'display_name': 'Qwen3.6 35B-A3B',
                  'description': '阿里开源 MoE 模型（¥1.8/¥10.8 每百万 tokens）',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.0018,
                  'output_price_per_1k': 0.0108,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-06'},
                 {'name': 'tencent/Hy4-preview',
                  'display_name': '混元 Hy4 Preview',
                  'description': '腾讯混元预览版（¥6/¥18 每百万 tokens）',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.006,
                  'output_price_per_1k': 0.018,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-09'}]
            },
            {
                "provider": "xiaomi",
                "provider_name": "小米 MiMo",
                "models": [{'name': 'mimo-v2.6-flash',
                  'display_name': 'MiMo V2.6 Flash',
                  'description': '小米快速模型（¥1/¥2 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.001,
                  'output_price_per_1k': 0.002,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-09'},
                 {'name': 'mimo-v2.6-pro',
                  'display_name': 'MiMo V2.6 Pro',
                  'description': '小米旗舰（¥3/¥6 每百万 tokens）',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.003,
                  'output_price_per_1k': 0.006,
                  'currency': 'CNY',
                  'capabilities': ['chat', 'function_calling'],
                  'release_date': '2026-09'}]
            },
            {
                "provider": "openrouter",
                "provider_name": "OpenRouter",
                "models": [{'name': 'openai/gpt-6-luna',
                  'display_name': 'GPT-6 Luna',
                  'description': 'OpenAI 最高性价比模型',
                  'context_length': 1050000,
                  'max_tokens': 130000,
                  'input_price_per_1k': 0.0001,
                  'output_price_per_1k': 0.0005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-opus-5.5',
                  'display_name': 'Claude Opus 5.5',
                  'description': 'Anthropic 高端模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.004,
                  'output_price_per_1k': 0.02,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-sonnet-5.5',
                  'display_name': 'Claude Sonnet 5.5',
                  'description': 'Anthropic 主力模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-haiku-5.5',
                  'display_name': 'Claude Haiku 5.5',
                  'description': 'Anthropic 快速经济模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-fable-5.1',
                  'display_name': 'Claude Fable 5.1',
                  'description': 'Anthropic 深度推理模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-sonnet-5',
                  'display_name': 'Claude Sonnet 5',
                  'description': 'Anthropic 上一代主力',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-sonnet-4.6',
                  'display_name': 'Claude Sonnet 4.6',
                  'description': 'Anthropic 经典主力',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'anthropic/claude-haiku-4.5',
                  'display_name': 'Claude Haiku 4.5',
                  'description': 'Anthropic 经典快速模型',
                  'context_length': 200000,
                  'max_tokens': 64000,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'google/gemini-4-argon',
                  'display_name': 'Gemini 4 Argon',
                  'description': 'Google 最新旗舰',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'google/gemini-3.8-flash',
                  'display_name': 'Gemini 3.8 Flash',
                  'description': 'Google 新一代快速模型',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'google/gemini-3.6-flash',
                  'display_name': 'Gemini 3.6 Flash',
                  'description': 'Google 快速均衡模型',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'deepseek/deepseek-v4.1-flash-1017',
                  'display_name': 'DeepSeek V4.1 Flash (1017)',
                  'description': 'DeepSeek 最新快速模型',
                  'context_length': 1048576,
                  'max_tokens': 384000,
                  'input_price_per_1k': 0.00015,
                  'output_price_per_1k': 0.0006,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'deepseek/deepseek-v4-pro-0813',
                  'display_name': 'DeepSeek V4 Pro (0813)',
                  'description': 'DeepSeek 旗舰推理模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'z-ai/glm-5.3-flash',
                  'display_name': 'GLM 5.3 Flash',
                  'description': '智谱高速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.00012,
                  'output_price_per_1k': 0.00038,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'moonshotai/kimi-k3.1-pro',
                  'display_name': 'Kimi K3.1 Pro',
                  'description': '月之暗面旗舰',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'minimax/minimax-m3.1-flash',
                  'display_name': 'MiniMax M3.1 Flash',
                  'description': 'MiniMax 最新快速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 7.5e-05,
                  'output_price_per_1k': 0.0003,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'minimax/minimax-m3',
                  'display_name': 'MiniMax M3',
                  'description': 'MiniMax 经典模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'tencent/hy4-flash',
                  'display_name': '混元 Hy4 Flash',
                  'description': '腾讯混元快速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 3.5e-05,
                  'output_price_per_1k': 0.0001405,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']}]
            },
            {
                "provider": "aihubmix",
                "provider_name": "AiHubMix",
                "models": [{'name': 'gpt-6.2-astra',
                  'display_name': 'GPT-6.2 Astra',
                  'description': 'OpenAI 最新旗舰推理模型（2026-11-18 上线）',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.008,
                  'output_price_per_1k': 0.04,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gpt-6.1-terra',
                  'display_name': 'GPT-6.1 Terra',
                  'description': 'OpenAI 推理模型',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.001,
                  'output_price_per_1k': 0.005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gpt-6.1-sol',
                  'display_name': 'GPT-6.1 Sol',
                  'description': 'OpenAI 日常主力模型',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.01,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gpt-6-luna',
                  'display_name': 'GPT-6 Luna',
                  'description': 'OpenAI 最高性价比模型',
                  'context_length': 1050000,
                  'max_tokens': 130000,
                  'input_price_per_1k': 0.0001,
                  'output_price_per_1k': 0.0005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'gpt-5.5',
                  'display_name': 'GPT-5.5',
                  'description': 'OpenAI 上一代旗舰',
                  'context_length': 1050000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.005,
                  'output_price_per_1k': 0.03,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gpt-5.4-mini',
                  'display_name': 'GPT-5.4 Mini',
                  'description': 'OpenAI 轻量模型',
                  'context_length': 400000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.00075,
                  'output_price_per_1k': 0.0045,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'gpt-5.3-codex',
                  'display_name': 'GPT-5.3 Codex',
                  'description': 'OpenAI 代码模型',
                  'context_length': 400000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.00175,
                  'output_price_per_1k': 0.014,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'claude-fable-5-1',
                  'display_name': 'Claude Fable 5.1',
                  'description': 'Anthropic 深度推理模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.011,
                  'output_price_per_1k': 0.055,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'claude-opus-5-5',
                  'display_name': 'Claude Opus 5.5',
                  'description': 'Anthropic 高端模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.004,
                  'output_price_per_1k': 0.02,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'claude-sonnet-5-5',
                  'display_name': 'Claude Sonnet 5.5',
                  'description': 'Anthropic 主力模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.01,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'claude-haiku-5-5',
                  'display_name': 'Claude Haiku 5.5',
                  'description': 'Anthropic 快速经济模型',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.0001,
                  'output_price_per_1k': 0.0005,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'claude-sonnet-4-6',
                  'display_name': 'Claude Sonnet 4.6',
                  'description': 'Anthropic 经典主力',
                  'context_length': 1000000,
                  'max_tokens': 128000,
                  'input_price_per_1k': 0.003,
                  'output_price_per_1k': 0.015,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gemini-4-argon',
                  'display_name': 'Gemini 4 Argon',
                  'description': 'Google 最新旗舰',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.01,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gemini-3.8-flash',
                  'display_name': 'Gemini 3.8 Flash',
                  'description': 'Google 新一代快速模型',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.00075,
                  'output_price_per_1k': 0.00375,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'gemini-3.6-flash',
                  'display_name': 'Gemini 3.6 Flash',
                  'description': 'Google 快速均衡模型',
                  'context_length': 1048576,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.00075,
                  'output_price_per_1k': 0.00375,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'deepseek-v4.1-flash',
                  'display_name': 'DeepSeek V4.1 Flash',
                  'description': 'DeepSeek 最新快速模型',
                  'context_length': 1048576,
                  'max_tokens': 384000,
                  'input_price_per_1k': 0.000155,
                  'output_price_per_1k': 0.00062,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'deepseek-v4-pro-0813',
                  'display_name': 'DeepSeek V4 Pro',
                  'description': 'DeepSeek 旗舰推理模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.000692,
                  'output_price_per_1k': 0.00208,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'kimi-k3',
                  'display_name': 'Kimi K3',
                  'description': '月之暗面旗舰',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.003,
                  'output_price_per_1k': 0.015,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'kimi-k2.7-code',
                  'display_name': 'Kimi K2.7 Code',
                  'description': '月之暗面代码模型',
                  'context_length': 262144,
                  'max_tokens': 65536,
                  'input_price_per_1k': 0.00095,
                  'output_price_per_1k': 0.004,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'glm-5.3',
                  'display_name': 'GLM 5.3',
                  'description': '智谱旗舰',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.00113,
                  'output_price_per_1k': 0.00394,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'glm-5.3-flash',
                  'display_name': 'GLM 5.3 Flash',
                  'description': '智谱高速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.000113,
                  'output_price_per_1k': 0.000394,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'qwen3.8-max',
                  'display_name': 'Qwen3.8 Max',
                  'description': '阿里旗舰模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.00169,
                  'output_price_per_1k': 0.00507,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling', 'vision']},
                 {'name': 'qwen3.8-flash',
                  'display_name': 'Qwen3.8 Flash',
                  'description': '阿里快速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.000113,
                  'output_price_per_1k': 0.00038,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'qwen3.7-plus',
                  'display_name': 'Qwen3.7 Plus',
                  'description': '阿里平衡主力',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.000282,
                  'output_price_per_1k': 0.00113,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'mimo-v2.6-flash',
                  'display_name': 'MiMo V2.6 Flash',
                  'description': '小米快速模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.000155,
                  'output_price_per_1k': 0.00031,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'minimax-m3',
                  'display_name': 'MiniMax M3',
                  'description': 'MiniMax 经典模型',
                  'context_length': 1048576,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.000288,
                  'output_price_per_1k': 0.00115,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']},
                 {'name': 'grok-4.7',
                  'display_name': 'Grok 4.7',
                  'description': 'xAI 推理模型',
                  'context_length': 500000,
                  'max_tokens': 131072,
                  'input_price_per_1k': 0.002,
                  'output_price_per_1k': 0.006,
                  'currency': 'USD',
                  'capabilities': ['chat', 'function_calling']}]
            },
            {
                "provider": "volcengine",
                "provider_name": "火山方舟",
                "models": [{'name': 'glm-5-2-260617',
                  'display_name': 'glm-5-2',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2-1-turbo-260628',
                  'display_name': 'doubao-seed-2-1-turbo',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2-1-pro-260628',
                  'display_name': 'doubao-seed-2-1-pro',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'deepseek-v4-flash-260425',
                  'display_name': 'deepseek-v4-flash',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'deepseek-v4-pro-260425',
                  'display_name': 'deepseek-v4-pro',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2-0-lite-260428',
                  'display_name': 'doubao-seed-2-0-lite',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2-0-pro-260215',
                  'display_name': 'doubao-seed-2-0-pro',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2-0-lite-260215',
                  'display_name': 'doubao-seed-2-0-lite',
                  'description': '',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-evolving',
                  'display_name': 'doubao-seed-evolving',
                  'description': None,
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'CNY',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None}]
            },
            {
                "provider": "volcengine_coding",
                "provider_name": "火山方舟编程",
                "models": [{'name': 'doubao-seed-2.0-code',
                  'display_name': 'doubao-seed-2.0-code',
                  'description': '依托 Seed 2.0 Agent 与 VLM 能力，强化代码能力：前端出众，多语言适配，适合接入各类 AI '
                                 '编程工具。默认non-thinking，支持开启深度思考。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2.0-pro',
                  'display_name': 'doubao-seed-2.0-pro',
                  'description': '旗舰级全能通用模型，适合复杂推理与长链路任务执行场景，强调多模态理解、长上下文推理、结构化生成与工具增强执行。默认-thinking，支持关闭深度思考。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-2.0-lite',
                  'display_name': 'doubao-seed-2.0-lite',
                  'description': '兼顾生成质量与响应速度，适合作为通用生产级模型，胜任非结构化信息处理、内容创作、搜索推荐、数据分析等生产型工作。默认-thinking，支持关闭深度思考。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-code',
                  'display_name': 'doubao-seed-code',
                  'description': '豆包编程模型，面向Agentic编程任务进行了深度优化，具备精准的代码生成、任务调度与逻辑协同能力。默认non-thinking，支持开启深度思考。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'glm-5.2',
                  'display_name': 'glm-5.2',
                  'description': '【当前火爆中，如遇卡顿建议切换其他模型】智谱最新旗舰模型，支持 1M 上下文窗口，长程任务效果表现突出，多项权威评测榜单成绩稳居前列。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'kimi-k2.7-code',
                  'display_name': 'kimi-k2.7-code',
                  'description': '【尝鲜版】Kimi 最新 Coding 模型，在长上下文中更可靠地遵循指令，能以更高的成功率完成编程任务，同时支持文本、图片与视频输入，思考模式，对话与 '
                                 'Agent 任务。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'minimax-m3',
                  'display_name': 'minimax-m3',
                  'description': '新一代 M 系列语言模型，在编码与智能体评测中达到行业顶尖水平，适用于 Agent 推理、工具调用、代码和长上下文任务',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'deepseek-v4-flash',
                  'display_name': 'deepseek-v4-flash',
                  'description': '【超低抵扣系数】DeepSeek-V4-Flash，能够提供更加快捷、经济的 API 服务。默认开启深度思考(thinking)，支持手动关闭',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'deepseek-v4-pro',
                  'display_name': 'deepseek-v4-pro',
                  'description': '【模型抵扣系数较高，推荐用于复杂问题，或关闭深度思考】DeepSeek-V4-Pro，Agent '
                                 '能力显著增强，具备丰富的世界知识。默认开启深度思考(thinking)，支持手动关闭',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'minimax-m2.7',
                  'display_name': 'minimax-m2.7',
                  'description': 'M2.7 能够自行构建复杂 Agent Harness，并基于 Agent Teams、复杂 Skills、Tool '
                                 '等能力，完成高度复杂的生产力任务。默认-thinking，支持关闭深度思考。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'kimi-k2.6',
                  'display_name': 'kimi-k2.6',
                  'description': '【模型抵扣系数较高，推荐用于复杂问题，或关闭深度思考】月之暗面新一代智能模型，默认-thinking，支持关闭深度思考。',
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'USD',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None},
                 {'name': 'doubao-seed-evolving',
                  'display_name': 'doubao-seed-evolving',
                  'description': None,
                  'context_length': None,
                  'max_tokens': None,
                  'input_price_per_1k': None,
                  'output_price_per_1k': None,
                  'currency': 'CNY',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None}]
            },
            {
                "provider": "ollama",
                "provider_name": "Ollama (本地模型)",
                "models": [{'name': 'qwen2.5:7b',
                  'display_name': '千问本地2.5-7b',
                  'description': None,
                  'context_length': 4000,
                  'max_tokens': None,
                  'input_price_per_1k': 0.0,
                  'output_price_per_1k': 0.0,
                  'currency': 'CNY',
                  'is_deprecated': False,
                  'release_date': None,
                  'capabilities': [],
                  'original_provider': None,
                  'original_model': None}]
            },
        ]

    async def get_available_models(self) -> List[Dict[str, Any]]:
        """获取可用的模型列表（从数据库读取，如果为空则返回默认数据）"""
        try:
            catalogs = await self.get_model_catalog()

            # 如果数据库中没有数据，初始化默认目录
            if not catalogs:
                print("📦 模型目录为空，初始化默认目录...")
                await self.init_default_model_catalog()
                catalogs = await self.get_model_catalog()

            # 转换为API响应格式
            result = []
            for catalog in catalogs:
                result.append({
                    "provider": catalog.provider,
                    "provider_name": catalog.provider_name,
                    "models": [
                        {
                            "name": model.name,
                            "display_name": model.display_name,
                            "description": model.description,
                            "context_length": model.context_length,
                            "input_price_per_1k": model.input_price_per_1k,
                            "output_price_per_1k": model.output_price_per_1k,
                            "is_deprecated": model.is_deprecated
                        }
                        for model in catalog.models
                    ]
                })

            return result
        except Exception as e:
            print(f"获取模型列表失败: {e}")
            # 失败时返回默认数据
            return self._get_default_model_catalog()


    async def set_default_llm(self, model_name: str) -> bool:
        """设置默认大模型"""
        try:
            config = await self.get_system_config()
            if not config:
                return False

            # 检查模型是否存在
            model_exists = any(
                llm.model_name == model_name
                for llm in config.llm_configs
            )

            if not model_exists:
                return False

            config.default_llm = model_name
            return await self.save_system_config(config)
        except Exception as e:
            print(f"设置默认LLM失败: {e}")
            return False

    async def set_default_data_source(self, source_name: str) -> bool:
        """设置默认数据源"""
        try:
            config = await self.get_system_config()
            if not config:
                return False

            # 检查数据源是否存在
            source_exists = any(
                ds.name == source_name
                for ds in config.data_source_configs
            )

            if not source_exists:
                return False

            config.default_data_source = source_name
            return await self.save_system_config(config)
        except Exception as e:
            print(f"设置默认数据源失败: {e}")
            return False

    # ========== 大模型厂家管理 ==========

    async def get_llm_providers(self) -> List[LLMProvider]:
        """获取所有大模型厂家（合并环境变量配置）"""
        try:
            db = await self._get_db()
            providers_collection = db.llm_providers

            providers_data = await providers_collection.find().sort({"_id": -1}).to_list(length=None)
            providers = []

            logger.info(f"🔍 [get_llm_providers] 从数据库获取到 {len(providers_data)} 个供应商")

            # 🔥 本地模型列表（不需要 API Key）
            local_models = ["ollama", "localai"]
            
            for provider_data in providers_data:
                provider = LLMProvider(**provider_data)

                # 初始化 extra_config
                provider.extra_config = provider.extra_config or {}

                # 🔥 本地模型不需要 API Key，跳过检查
                if provider.name.lower() in local_models:
                    provider.extra_config["has_api_key"] = True
                    provider.extra_config["source"] = "local_model"
                    provider.extra_config["api_key_required"] = False
                    logger.info(f"✅ [get_llm_providers] 本地模型 {provider.display_name} 不需要 API Key")
                else:
                    # 🔥 判断数据库中的 API Key 是否有效
                    db_key_valid = self._is_valid_api_key(provider.api_key)
                    logger.info(f"🔍 [get_llm_providers] 供应商 {provider.display_name} ({provider.name}): 数据库密钥有效={db_key_valid}")

                    if not db_key_valid:
                        # 数据库中的 Key 无效，尝试从环境变量获取
                        logger.info(f"🔍 [get_llm_providers] 尝试从环境变量获取 {provider.name} 的 API 密钥...")
                        env_key = self._get_env_api_key(provider.name)
                        if env_key:
                            provider.api_key = env_key
                            provider.extra_config["source"] = "environment"
                            provider.extra_config["has_api_key"] = True
                            logger.info(f"✅ [get_llm_providers] 从环境变量为厂家 {provider.display_name} 获取API密钥")
                        else:
                            provider.extra_config["has_api_key"] = False
                            logger.warning(f"⚠️ [get_llm_providers] 厂家 {provider.display_name} 的数据库配置和环境变量都未配置有效的API密钥")
                    else:
                        # 数据库中的 Key 有效，使用数据库配置
                        provider.extra_config["source"] = "database"
                        provider.extra_config["has_api_key"] = True
                        logger.info(f"✅ [get_llm_providers] 使用数据库配置的 {provider.display_name} API密钥")

                providers.append(provider)

            logger.info(f"🔍 [get_llm_providers] 返回 {len(providers)} 个供应商")
            return providers
        except Exception as e:
            logger.error(f"❌ [get_llm_providers] 获取厂家列表失败: {e}", exc_info=True)
            return []

    async def get_embedding_providers(self) -> List[Dict[str, Any]]:
        """获取所有支持 embedding 的厂家和模型列表"""
        try:
            db = await self._get_db()
            providers_collection = db.llm_providers
            
            # 查询支持 embedding 的厂商
            providers_data = await providers_collection.find({
                "supported_features": "embedding",  # 🔥 直接匹配，避免 $in 在某些 MongoDB 版本上返回空结果
                "is_active": True
            }).sort("priority", 1).to_list(length=None)
            
            result = []
            for provider_data in providers_data:
                provider_name = provider_data.get("name", "")
                display_name = provider_data.get("display_name", provider_name)
                embedding_model = provider_data.get("embedding_model", "")
                
                # 如果配置了 embedding_model，使用配置的模型
                if embedding_model:
                    models = [embedding_model]
                else:
                    # 否则使用默认模型列表
                    default_models: Dict[str, List[str]] = {
                        "dashscope": ["text-embedding-v3", "text-embedding-v2"],
                        "openai": ["text-embedding-3-small", "text-embedding-3-large", "text-embedding-ada-002"],
                        "deepseek": ["text-embedding-v3"],
                        "google": ["text-embedding-004", "text-embedding-003"],
                        "qianfan": ["bge-large-zh-v1.5", "bge-base-zh-v1.5"]
                    }
                    models = default_models.get(provider_name, [])
                
                # 只返回有模型的厂家
                if models:
                    result.append({
                        "name": provider_name,
                        "display_name": display_name,
                        "models": models
                    })

            logger.info(f"✅ [get_embedding_providers] 返回 {len(result)} 个支持 embedding 的厂家")
            return result
        except Exception as e:
            logger.error(f"❌ [get_embedding_providers] 获取 Embedding 厂家列表失败: {e}", exc_info=True)
            return []

    async def _get_current_embedding_model(self) -> str:
        """获取当前系统配置的 embedding 模型标识（如 dashscope:text-embedding-v4）"""
        try:
            from app.core.database import get_mongo_db_sync
            db = get_mongo_db_sync()
            # 优先获取激活的配置
            configs = list(db.system_configs.find(
                {"config_type": "system", "is_active": True},
                sort=[("version", -1)]
            ).limit(1))
            if configs:
                return configs[0].get("system_settings", {}).get("default_embedding_model", "")
        except Exception:
            pass
        return os.environ.get("DEFAULT_EMBEDDING_MODEL", "")

    async def _get_migration_records(self) -> Dict[str, Dict[str, Any]]:
        """从 MongoDB 读取已迁移的 collection 记录
        
        Returns:
            {collection_name: {model_used: "dashscope:text-embedding-v4", migrated_at: "..."}}
        """
        try:
            from app.core.database import get_mongo_db_sync
            db = get_mongo_db_sync()
            records = {}
            for doc in db.system_configs.find({"config_key": {"$regex": "^qdrant_migration_"}}):
                col_name = doc["config_key"].replace("qdrant_migration_", "")
                records[col_name] = doc.get("config_value", {})
            return records
        except Exception:
            return {}

    async def _save_migration_record(self, collection_name: str, model_used: str):
        """保存迁移记录到 MongoDB"""
        try:
            from app.core.database import get_mongo_db_sync
            db = get_mongo_db_sync()
            db.system_configs.update_one(
                {"config_key": f"qdrant_migration_{collection_name}"},
                {"$set": {
                    "config_key": f"qdrant_migration_{collection_name}",
                    "config_type": "system",
                    "config_value": {
                        "model_used": model_used,
                        "migrated_at": datetime.utcnow().isoformat(),
                    },
                    "updated_at": datetime.utcnow(),
                }},
                upsert=True,
            )
        except Exception as e:
            logger.warning(f"⚠️ 保存迁移记录失败: {e}")

    async def get_qdrant_collections(self) -> Dict[str, List[Dict[str, Any]]]:
        """获取 Qdrant 中所有 collection 信息（主存储 + mem0），用于迁移选择
        
        返回按存储区域分组的数据，包含迁移状态标记，无需初始化 embedder。
        """
        result = {"main": [], "mem0": []}
        try:
            # 获取当前 embedding 模型和迁移记录
            current_model = await self._get_current_embedding_model()
            migration_records = await self._get_migration_records()

            def _migration_status(col_name: str, source: str) -> str:
                """判断迁移状态"""
                record = migration_records.get(col_name)
                if not record:
                    return "pending"
                if record.get("model_used") == current_model:
                    return "migrated"
                return "outdated"

            # 1. 主存储 — 复用 QdrantAdapter 单例的已有客户端，避免锁冲突
            try:
                from core.memory.qdrant_adapter import QdrantAdapter
                adapter = QdrantAdapter()
                for col in adapter.list_collections():
                    result["main"].append({
                        "name": col["name"],
                        "point_count": col["point_count"],
                        "dimensions": col["dimensions"],
                        "source": "main",
                        "migration_status": _migration_status(col["name"], "main"),
                        "current_model": current_model,
                        "last_migration": migration_records.get(col["name"], {}).get("migrated_at") or None,
                    })
                result["main"] = sorted(result["main"], key=lambda x: x["name"])
                logger.info(f"✅ [get_qdrant_collections] 主存储: {len(result['main'])} 个 collection")
            except Exception as e:
                logger.warning(f"⚠️ [get_qdrant_collections] 主存储读取失败: {e}")

            # 2. mem0 存储
            try:
                from qdrant_client import QdrantClient
                qdrant_base = os.environ.get("QDRANT_DATA_DIR", "./data/qdrant")
                mem0_path = os.path.join(os.path.abspath(qdrant_base), "mem0")
                if os.path.exists(mem0_path):
                    mem0_client = QdrantClient(path=mem0_path)
                    for col in mem0_client.get_collections().collections:
                        if not col.name.startswith("mem0_memories"):
                            continue
                        info = mem0_client.get_collection(col.name)
                        result["mem0"].append({
                            "name": col.name,
                            "point_count": info.points_count or 0,
                            "dimensions": info.config.params.vectors.size if info.config.params.vectors else 0,
                            "source": "mem0",
                            "migration_status": _migration_status(col.name, "mem0"),
                            "current_model": current_model,
                            "last_migration": migration_records.get(col.name, {}).get("migrated_at") or None,
                        })
                    mem0_client.close()
                    result["mem0"] = sorted(result["mem0"], key=lambda x: x["name"])
                    logger.info(f"✅ [get_qdrant_collections] mem0 存储: {len(result['mem0'])} 个 collection")
            except Exception as e:
                logger.warning(f"⚠️ [get_qdrant_collections] mem0 存储读取失败: {e}")

            return result
        except Exception as e:
            logger.error(f"❌ [get_qdrant_collections] 获取 collection 列表失败: {e}", exc_info=True)
            return {"main": [], "mem0": []}

    async def get_mem0_collections(self) -> List[Dict[str, Any]]:
        """[兼容旧接口] 获取 Qdrant 中所有 mem0 相关 collection 信息"""
        data = await self.get_qdrant_collections()
        return data.get("mem0", [])

    async def delete_qdrant_collection(self, collection_name: str, source: str = "main", force: bool = False) -> Dict[str, Any]:
        """删除 Qdrant collection
        
        Args:
            collection_name: collection 名称
            source: "main" 或 "mem0"
            force: 是否强制删除（跳过点数和安全性检查）
        """
        if not collection_name:
            raise ValueError("collection 名称不能为空")

        try:
            from qdrant_client import QdrantClient
            from core.memory.qdrant_adapter import QdrantAdapter

            qdrant_base = os.environ.get("QDRANT_DATA_DIR", "./data/qdrant")

            if source == "mem0":
                client = QdrantClient(path=os.path.join(os.path.abspath(qdrant_base), "mem0"))
            else:
                # 主存储，复用单例客户端
                client = QdrantAdapter().get_raw_client()

            # 检查是否存在
            existing = {col.name for col in client.get_collections().collections}
            if collection_name not in existing:
                if source == "mem0":
                    client.close()
                raise RuntimeError(f"collection 不存在: {collection_name}")

            # 安全校验：非强制模式下检查是否为空
            if not force:
                info = client.get_collection(collection_name)
                if (info.points_count or 0) > 0:
                    if source == "mem0":
                        client.close()
                    raise RuntimeError(
                        f"collection {collection_name} 包含 {info.points_count} 条数据，"
                        f"请先迁移或使用 force=true 强制删除"
                    )

            client.delete_collection(collection_name)
            if source == "mem0":
                client.close()

            logger.info(f"🗑️ [delete_qdrant_collection] 已删除 collection: {collection_name} (source={source})")
            return {"success": True, "message": f"已删除 {collection_name}"}
        except Exception as e:
            logger.error(f"❌ [delete_qdrant_collection] 删除失败: {e}", exc_info=True)
            raise

    async def migrate_qdrant_collection(self, collection_name: str, dry_run: bool = False) -> Dict[str, Any]:
        """将主存储中的 collection 向量用当前 embedding 模型重新编码（原地迁移）
        
        Args:
            collection_name: collection 名称（如 memory_bull_researcher_v2）
            dry_run: 是否只预览不执行
        """
        if not collection_name:
            raise ValueError("collection 名称不能为空")

        try:
            from qdrant_client.models import PointStruct
            from core.llm.embedding_manager import EmbeddingManager
            from core.memory.qdrant_adapter import QdrantAdapter

            # 复用 QdrantAdapter 单例的已有客户端
            adapter = QdrantAdapter()
            client = adapter.get_raw_client()

            # 检查 collection 是否存在
            existing = {col.name for col in client.get_collections().collections}
            if collection_name not in existing:
                raise RuntimeError(f"collection 不存在: {collection_name}")

            info = client.get_collection(collection_name)
            target_dims = info.config.params.vectors.size if info.config.params.vectors else 0

            # 获取当前 embedding manager
            embed_manager = EmbeddingManager()

            logger.info(
                f"🔄 [主存储迁移] collection={collection_name} dims={target_dims} dry_run={dry_run}"
            )

            batch_size = 10
            total_seen = 0
            total_migrated = 0
            total_skipped = 0

            if not dry_run:
                offset = None
                while True:
                    points, offset = client.scroll(
                        collection_name=collection_name,
                        limit=batch_size,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )
                    if not points:
                        break

                    to_upsert = []
                    for point in points:
                        payload = dict(point.payload or {})
                        # 提取文本内容用于重新编码
                        text = str(payload.get("document") or payload.get("content") or "").strip()
                        if not text:
                            total_skipped += 1
                            continue

                        embedding, provider = embed_manager.get_embedding(text)
                        if embedding is None:
                            total_skipped += 1
                            continue

                        to_upsert.append(PointStruct(id=point.id, vector=embedding, payload=payload))

                    if to_upsert:
                        client.upsert(collection_name=collection_name, points=to_upsert)

                    total_seen += len(points)
                    total_migrated += len(to_upsert)
                    logger.info(
                        f"  批次: 已处理={total_seen}, 已迁移={total_migrated}, 已跳过={total_skipped}"
                    )

                    if offset is None:
                        break
            else:
                # dry_run: 只统计
                offset = None
                while True:
                    points, offset = client.scroll(
                        collection_name=collection_name,
                        limit=batch_size,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )
                    if not points:
                        break
                    for point in points:
                        payload = dict(point.payload or {})
                        text = str(payload.get("document") or payload.get("content") or "").strip()
                        if text:
                            total_migrated += 1
                        else:
                            total_skipped += 1
                    total_seen += len(points)
                    if offset is None:
                        break

            result = {
                "success": True,
                "collection_name": collection_name,
                "total_seen": total_seen,
                "migrated": total_migrated,
                "skipped": total_skipped,
                "dry_run": dry_run,
            }

            # 迁移成功后记录状态
            if not dry_run and total_migrated > 0:
                current_model = await self._get_current_embedding_model()
                await self._save_migration_record(collection_name, current_model)
                result["model_used"] = current_model

            logger.info(f"✅ [主存储迁移] 完成: {result}")
            return result
        except Exception as e:
            logger.error(f"❌ [主存储迁移] 失败: {e}", exc_info=True)
            raise

    async def migrate_mem0_collection(self, source_collection: str, dry_run: bool = False) -> Dict[str, Any]:
        """将旧 Qdrant mem0 collection 的数据迁移到 MongoDB（向量存储已从 Qdrant 迁移到 MongoDB）

        从 Qdrant 本地存储读取所有点（含 payload + vector），直接写入 MongoDB 同名 collection，
        文档格式与 mongodb_vector_adapter.add() 一致。
        """
        if not source_collection or not source_collection.startswith("mem0_memories"):
            raise ValueError("源 collection 名称必须以 mem0_memories 开头")

        try:
            import sys
            # Qdrant pickle 反序列化需要 core 模块在 path 中
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            if project_root not in sys.path:
                sys.path.insert(0, project_root)

            from qdrant_client import QdrantClient
            from pymongo import UpdateOne
            from app.core.database import get_mongo_db_sync

            qdrant_base = os.environ.get("QDRANT_DATA_DIR", "./data/qdrant")
            mem0_path = os.path.join(qdrant_base, "mem0")
            client = QdrantClient(path=mem0_path)

            # 检查 Qdrant 源是否存在
            qdrant_collections = {col.name for col in client.get_collections().collections}
            if source_collection not in qdrant_collections:
                client.close()
                raise RuntimeError(f"Qdrant 中不存在源 collection: {source_collection}")

            source_count = client.count(source_collection).count
            logger.info(f"🔄 Qdrant->MongoDB 迁移开始: {source_collection} ({source_count} points), dry_run={dry_run}")

            mongo_db = get_mongo_db_sync()
            mongo_col = mongo_db[source_collection]

            batch_size = 100
            total_migrated = 0
            total_skipped = 0
            offset = None

            while True:
                points, offset = client.scroll(
                    collection_name=source_collection,
                    limit=batch_size,
                    offset=offset,
                    with_payload=True,
                    with_vectors=True,
                )
                if not points:
                    break

                operations = []
                for point in points:
                    doc_id = str(point.id)
                    vector = point.vector
                    # 处理 named vector 的情况
                    if isinstance(vector, dict):
                        vector = list(vector.values())[0] if vector else []
                    elif not isinstance(vector, list):
                        vector = list(vector) if vector else []

                    payload = point.payload or {}
                    doc = {
                        "embedding": vector,
                        "document": payload.get("document", payload.get("page_content", payload.get("data", ""))),
                    }
                    # 将 payload 字段平铺到文档顶层
                    for k, v in payload.items():
                        if k not in ("document", "page_content"):
                            doc[k] = v
                    if not doc.get("document") and payload.get("page_content"):
                        doc["document"] = payload["page_content"]

                    operations.append(
                        UpdateOne(
                            {"_id": doc_id},
                            {"$set": doc},
                            upsert=True,
                        )
                    )

                if not dry_run and operations:
                    result = mongo_col.bulk_write(operations, ordered=False)
                    total_migrated += len(points)
                    logger.info(
                        f"  批次: 已处理={total_migrated}/{source_count}, "
                        f"upserted={result.upserted_count}, modified={result.modified_count}"
                    )
                else:
                    total_migrated += len(points)

                if offset is None:
                    break

            client.close()

            # 验证
            mongo_count = mongo_col.count_documents({}) if not dry_run else 0

            result = {
                "success": True,
                "source_collection": source_collection,
                "target": "mongodb",
                "source_count": source_count,
                "migrated": total_migrated,
                "skipped": total_skipped,
                "mongo_count": mongo_count,
                "dry_run": dry_run,
            }
            logger.info(f"✅ Qdrant->MongoDB 迁移完成: {result}")
            return result
        except Exception as e:
            logger.error(f"❌ 迁移失败: {e}", exc_info=True)
            raise

    def _is_valid_api_key(self, api_key: Optional[str]) -> bool:
        """
        判断 API Key 是否有效

        有效条件：
        1. Key 不为空
        2. Key 不是占位符（不以 'your_' 或 'your-' 开头，不以 '_here' 结尾）
        3. Key 不是截断的密钥（不包含 '...'）
        4. Key 长度 > 10（基本的格式验证）

        Args:
            api_key: 待验证的 API Key

        Returns:
            bool: True 表示有效，False 表示无效
        """
        if not api_key:
            return False

        # 去除首尾空格
        api_key = api_key.strip()

        # 检查是否为空
        if not api_key:
            return False

        # 检查是否为占位符（前缀）
        if api_key.startswith('your_') or api_key.startswith('your-'):
            return False

        # 检查是否为占位符（后缀）
        if api_key.endswith('_here') or api_key.endswith('-here'):
            return False

        # 🔥 检查是否为截断的密钥（包含 '...'）
        if '...' in api_key:
            return False

        # 检查长度（允许较短的测试 Key，但仍需排除明显无效值）
        if len(api_key) < 5:
            return False

        return True

    def _get_env_api_key(self, provider_name: str) -> Optional[str]:
        """从环境变量获取API密钥"""
        import os

        # 环境变量映射表
        env_key_mapping = {
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "google": "GOOGLE_API_KEY",
            "zhipu": "ZHIPU_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "dashscope": "DASHSCOPE_API_KEY",
            "qianfan": "QIANFAN_API_KEY",
            "azure": "AZURE_OPENAI_API_KEY",
            "siliconflow": "SILICONFLOW_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            # 🆕 聚合渠道
            "302ai": "AI302_API_KEY",
            "oneapi": "ONEAPI_API_KEY",
            "newapi": "NEWAPI_API_KEY",
            "custom_aggregator": "CUSTOM_AGGREGATOR_API_KEY",
            "modelflare": "MODELFLARE_API_KEY",
            "x6": "X6_API_KEY"
        }

        env_var = env_key_mapping.get(provider_name)
        if env_var:
            api_key = os.getenv(env_var)
            # 使用统一的验证方法
            if self._is_valid_api_key(api_key):
                return api_key

        return None

    async def add_llm_provider(self, provider: LLMProvider) -> str:
        """添加大模型厂家"""
        try:
            db = await self._get_db()
            providers_collection = db.llm_providers

            # 检查厂家名称是否已存在
            existing = await providers_collection.find_one({"name": provider.name})
            if existing:
                raise ValueError(f"厂家 {provider.name} 已存在")

            provider.created_at = now_tz()
            provider.updated_at = now_tz()

            # 修复：删除 _id 字段，让 MongoDB 自动生成 ObjectId
            provider_data = provider.model_dump(by_alias=True, exclude_unset=True)
            if "_id" in provider_data:
                del provider_data["_id"]

            result = await providers_collection.insert_one(provider_data)
            return str(result.inserted_id)
        except Exception as e:
            print(f"添加厂家失败: {e}")
            raise

    async def update_llm_provider(self, provider_id: str, update_data: Dict[str, Any]) -> bool:
        """更新大模型厂家"""
        try:
            db = await self._get_db()
            providers_collection = db.llm_providers

            update_data["updated_at"] = now_tz()

            # 兼容处理：尝试 ObjectId 和字符串两种类型
            # 原因：历史数据可能混用了 ObjectId 和字符串作为 _id
            try:
                # 先尝试作为 ObjectId 查询
                result = await providers_collection.update_one(
                    {"_id": ObjectId(provider_id)},
                    {"$set": update_data}
                )

                # 如果没有匹配到，再尝试作为字符串查询
                if result.matched_count == 0:
                    result = await providers_collection.update_one(
                        {"_id": provider_id},
                        {"$set": update_data}
                    )
            except Exception:
                # 如果 ObjectId 转换失败，直接用字符串查询
                result = await providers_collection.update_one(
                    {"_id": provider_id},
                    {"$set": update_data}
                )

            # 修复：matched_count > 0 表示找到了记录（即使没有修改）
            # modified_count > 0 只有在实际修改了字段时才为真
            # 如果记录存在但值相同，modified_count 为 0，但这不应该返回 404
            return result.matched_count > 0
        except Exception as e:
            print(f"更新厂家失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def delete_llm_provider(self, provider_id: str) -> bool:
        """删除大模型厂家"""
        try:
            print(f"🗑️ 删除厂家 - provider_id: {provider_id}")
            print(f"🔍 ObjectId类型: {type(ObjectId(provider_id))}")

            db = await self._get_db()
            providers_collection = db.llm_providers
            print(f"📊 数据库: {db.name}, 集合: {providers_collection.name}")

            # 先列出所有厂家的ID，看看格式
            all_providers = await providers_collection.find({}, {"_id": 1, "display_name": 1}).to_list(length=None)
            print(f"📋 数据库中所有厂家ID:")
            for p in all_providers:
                print(f"   - {p['_id']} ({type(p['_id'])}) - {p.get('display_name')}")
                if str(p['_id']) == provider_id:
                    print(f"   ✅ 找到匹配的ID!")

            # 尝试不同的查找方式
            print(f"🔍 尝试用ObjectId查找...")
            existing1 = await providers_collection.find_one({"_id": ObjectId(provider_id)})

            print(f"🔍 尝试用字符串查找...")
            existing2 = await providers_collection.find_one({"_id": provider_id})

            print(f"🔍 ObjectId查找结果: {existing1 is not None}")
            print(f"🔍 字符串查找结果: {existing2 is not None}")

            existing = existing1 or existing2
            if not existing:
                print(f"❌ 两种方式都找不到厂家: {provider_id}")
                return False

            print(f"✅ 找到厂家: {existing.get('display_name')}")

            # 使用找到的方式进行删除
            if existing1:
                result = await providers_collection.delete_one({"_id": ObjectId(provider_id)})
            else:
                result = await providers_collection.delete_one({"_id": provider_id})

            success = result.deleted_count > 0

            print(f"🗑️ 删除结果: {success}, deleted_count: {result.deleted_count}")
            return success

        except Exception as e:
            print(f"❌ 删除厂家失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def toggle_llm_provider(self, provider_id: str, is_active: bool) -> bool:
        """切换大模型厂家状态"""
        try:
            db = await self._get_db()
            providers_collection = db.llm_providers

            # 兼容处理：尝试 ObjectId 和字符串两种类型
            try:
                # 先尝试作为 ObjectId 查询
                result = await providers_collection.update_one(
                    {"_id": ObjectId(provider_id)},
                    {"$set": {"is_active": is_active, "updated_at": now_tz()}}
                )

                # 如果没有匹配到，再尝试作为字符串查询
                if result.matched_count == 0:
                    result = await providers_collection.update_one(
                        {"_id": provider_id},
                        {"$set": {"is_active": is_active, "updated_at": now_tz()}}
                    )
            except Exception:
                # 如果 ObjectId 转换失败，直接用字符串查询
                result = await providers_collection.update_one(
                    {"_id": provider_id},
                    {"$set": {"is_active": is_active, "updated_at": now_tz()}}
                )

            return result.matched_count > 0
        except Exception as e:
            print(f"切换厂家状态失败: {e}")
            return False

    async def init_aggregator_providers(self) -> Dict[str, Any]:
        """
        初始化聚合渠道厂家配置

        Returns:
            初始化结果统计
        """
        from app.constants.model_capabilities import AGGREGATOR_PROVIDERS

        try:
            db = await self._get_db()
            providers_collection = db.llm_providers

            added_count = 0
            skipped_count = 0
            updated_count = 0

            for provider_name, config in AGGREGATOR_PROVIDERS.items():
                # 从环境变量获取 API Key
                api_key = self._get_env_api_key(provider_name)

                # 检查是否已存在
                existing = await providers_collection.find_one({"name": provider_name})

                if existing:
                    # 如果已存在但没有 API Key，且环境变量中有，则更新
                    if not existing.get("api_key") and api_key:
                        update_data = {
                            "api_key": api_key,
                            "is_active": True,  # 有 API Key 则自动启用
                            "updated_at": now_tz()
                        }
                        await providers_collection.update_one(
                            {"name": provider_name},
                            {"$set": update_data}
                        )
                        updated_count += 1
                        print(f"✅ 更新聚合渠道 {config['display_name']} 的 API Key")
                    else:
                        skipped_count += 1
                        print(f"⏭️ 聚合渠道 {config['display_name']} 已存在，跳过")
                    continue

                # 创建聚合渠道厂家配置
                provider_data = {
                    "name": provider_name,
                    "display_name": config["display_name"],
                    "description": config["description"],
                    "website": config.get("website"),
                    "api_doc_url": config.get("api_doc_url"),
                    "default_base_url": config["default_base_url"],
                    "is_active": bool(api_key),  # 有 API Key 则自动启用
                    "supported_features": ["chat", "completion", "function_calling", "streaming"],
                    "api_key": api_key or "",
                    "extra_config": {
                        "supported_providers": config.get("supported_providers", []),
                        "source": "environment" if api_key else "manual"
                    },
                    # 🆕 聚合渠道标识
                    "is_aggregator": True,
                    "aggregator_type": "openai_compatible",
                    "model_name_format": config.get("model_name_format", "{provider}/{model}"),
                    "created_at": now_tz(),
                    "updated_at": now_tz()
                }

                provider = LLMProvider(**provider_data)
                # 修复：删除 _id 字段，让 MongoDB 自动生成 ObjectId
                insert_data = provider.model_dump(by_alias=True, exclude_unset=True)
                if "_id" in insert_data:
                    del insert_data["_id"]
                await providers_collection.insert_one(insert_data)
                added_count += 1

                if api_key:
                    print(f"✅ 添加聚合渠道: {config['display_name']} (已从环境变量获取 API Key)")
                else:
                    print(f"✅ 添加聚合渠道: {config['display_name']} (需手动配置 API Key)")

            message_parts = []
            if added_count > 0:
                message_parts.append(f"成功添加 {added_count} 个聚合渠道")
            if updated_count > 0:
                message_parts.append(f"更新 {updated_count} 个")
            if skipped_count > 0:
                message_parts.append(f"跳过 {skipped_count} 个已存在的")

            return {
                "success": True,
                "added": added_count,
                "updated": updated_count,
                "skipped": skipped_count,
                "message": "，".join(message_parts) if message_parts else "无变更"
            }

        except Exception as e:
            print(f"❌ 初始化聚合渠道失败: {e}")
            import traceback
            traceback.print_exc()
            return {
                "success": False,
                "error": str(e),
                "message": "初始化聚合渠道失败"
            }

    async def migrate_env_to_providers(self) -> Dict[str, Any]:
        """将环境变量配置迁移到厂家管理"""
        import os

        try:
            db = await self._get_db()
            providers_collection = db.llm_providers

            # 预设厂家配置
            default_providers = [
                {
                    "name": "openai",
                    "display_name": "OpenAI",
                    "description": "OpenAI是人工智能领域的领先公司，提供GPT系列模型",
                    "website": "https://openai.com",
                    "api_doc_url": "https://platform.openai.com/docs",
                    "default_base_url": "https://api.openai.com/v1",
                    "supported_features": ["chat", "completion", "embedding", "image", "vision", "function_calling", "streaming"]
                },
                {
                    "name": "anthropic",
                    "display_name": "Anthropic",
                    "description": "Anthropic专注于AI安全研究，提供Claude系列模型",
                    "website": "https://anthropic.com",
                    "api_doc_url": "https://docs.anthropic.com",
                    "default_base_url": "https://api.anthropic.com",
                    "supported_features": ["chat", "completion", "function_calling", "streaming"]
                },
                {
                    "name": "dashscope",
                    "display_name": "阿里云百炼",
                    "description": "阿里云百炼大模型服务平台，提供通义千问等模型",
                    "website": "https://bailian.console.aliyun.com",
                    "api_doc_url": "https://help.aliyun.com/zh/dashscope/",
                    "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "supported_features": ["chat", "completion", "embedding", "function_calling", "streaming"]
                },
                {
                    "name": "deepseek",
                    "display_name": "DeepSeek",
                    "description": "DeepSeek提供高性能的AI推理服务",
                    "website": "https://www.deepseek.com",
                    "api_doc_url": "https://platform.deepseek.com/api-docs",
                    "default_base_url": "https://api.deepseek.com",
                    "supported_features": ["chat", "completion", "function_calling", "streaming"]
                },
                {
                    "name": "modelflare",
                    "display_name": "Modelflare",
                    "description": "Modelflare聚合网关，一把Key调用GPT、Claude、Gemini、DeepSeek等多厂模型",
                    "website": "https://modelflare.dev",
                    "api_doc_url": "https://docs.modelflare.dev/zh/quickstart/",
                    "default_base_url": "https://modelflare.dev/v1",
                    "supported_features": ["chat", "completion", "function_calling", "streaming"]
                },
                {
                    "name": "x6",
                    "display_name": "X6.AI",
                    "description": "X6.AI聚合网关，一个Key直连Claude、GPT、Gemini、Grok及国产主流模型等100+模型，缓存命中保底91%，会员$5/月起，注册送8折、9折优惠券",
                    "website": "https://x6.ai",
                    "api_doc_url": "https://x6.ai/en/docs",
                    "default_base_url": "https://api.x6.ai/v1",
                    "supported_features": ["chat", "completion", "function_calling", "streaming"]
                }
            ]

            migrated_count = 0
            updated_count = 0
            skipped_count = 0

            for provider_config in default_providers:
                # 从环境变量获取API密钥
                api_key = self._get_env_api_key(provider_config["name"])

                # 检查是否已存在
                existing = await providers_collection.find_one({"name": provider_config["name"]})

                if existing:
                    # 如果已存在但没有API密钥，且环境变量中有密钥，则更新
                    if not existing.get("api_key") and api_key:
                        update_data = {
                            "api_key": api_key,
                            "is_active": True,
                            "extra_config": {"migrated_from": "environment"},
                            "updated_at": now_tz()
                        }
                        await providers_collection.update_one(
                            {"name": provider_config["name"]},
                            {"$set": update_data}
                        )
                        updated_count += 1
                        print(f"✅ 更新厂家 {provider_config['display_name']} 的API密钥")
                    else:
                        skipped_count += 1
                        print(f"⏭️ 跳过厂家 {provider_config['display_name']} (已有配置)")
                    continue

                # 创建新厂家配置
                provider_data = {
                    **provider_config,
                    "api_key": api_key,
                    "is_active": bool(api_key),  # 有密钥的自动启用
                    "extra_config": {"migrated_from": "environment"} if api_key else {},
                    "created_at": now_tz(),
                    "updated_at": now_tz()
                }

                await providers_collection.insert_one(provider_data)
                migrated_count += 1
                print(f"✅ 创建厂家 {provider_config['display_name']}")

            total_changes = migrated_count + updated_count
            message_parts = []
            if migrated_count > 0:
                message_parts.append(f"新建 {migrated_count} 个厂家")
            if updated_count > 0:
                message_parts.append(f"更新 {updated_count} 个厂家的API密钥")
            if skipped_count > 0:
                message_parts.append(f"跳过 {skipped_count} 个已配置的厂家")

            if total_changes > 0:
                message = "迁移完成：" + "，".join(message_parts)
            else:
                message = "所有厂家都已配置，无需迁移"

            return {
                "success": True,
                "migrated_count": migrated_count,
                "updated_count": updated_count,
                "skipped_count": skipped_count,
                "message": message
            }

        except Exception as e:
            print(f"环境变量迁移失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "message": "环境变量迁移失败"
            }

    async def test_provider_api(self, provider_id: str, overrides: Optional[Dict[str, Any]] = None) -> dict:
        """测试厂家API密钥

        overrides 支持表单尚未保存的凭据（添加/编辑对话框中直接测试用）：
        api_key / base_url / test_model / display_name
        """
        overrides = overrides or {}
        try:
            print(f"🔍 测试厂家API - provider_id: {provider_id}")

            db = await self._get_db()
            providers_collection = db.llm_providers

            # 兼容处理：尝试 ObjectId 和字符串两种类型
            from bson import ObjectId
            provider_data = None
            try:
                # 先尝试作为 ObjectId 查询
                provider_data = await providers_collection.find_one({"_id": ObjectId(provider_id)})
            except Exception:
                pass

            # 如果没有找到，再尝试作为字符串查询
            if not provider_data:
                provider_data = await providers_collection.find_one({"_id": provider_id})

            # 前端可能传的是厂家 name 而非 _id，按 name 兜底查找。
            if not provider_data and provider_id:
                provider_data = await providers_collection.find_one({"name": provider_id})

            if not provider_data:
                # 厂家尚未落库（添加模式）：直接用表单填写的凭据和测试模型进行测试
                override_api_key = overrides.get("api_key")
                if not override_api_key:
                    return {
                        "success": False,
                        "message": f"厂家不存在 (ID: {provider_id})"
                    }
                return await self._test_provider_connection(
                    provider_id,
                    override_api_key,
                    overrides.get("display_name") or provider_id,
                    base_url_override=overrides.get("base_url"),
                    test_model_override=overrides.get("test_model"),
                )

            provider_name = provider_data.get("name")
            api_key = provider_data.get("api_key")
            display_name = overrides.get("display_name") or provider_data.get("display_name", provider_name)

            # 🔥 表单填写的 API Key 优先（编辑对话框中未保存的新密钥）
            override_api_key = overrides.get("api_key")
            if override_api_key:
                api_key = override_api_key
                print(f"✅ 使用表单填写的 {display_name} API密钥进行测试")
            # 判断数据库中的 API Key 是否有效
            elif not self._is_valid_api_key(api_key):
                # 数据库中的 Key 无效，尝试从环境变量读取
                env_api_key = self._get_env_api_key(provider_name)
                if env_api_key:
                    api_key = env_api_key
                    print(f"✅ 数据库配置无效，从环境变量读取到 {display_name} 的 API Key")
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} 未配置有效的API密钥（数据库和环境变量中都未找到）"
                    }
            else:
                print(f"✅ 使用数据库配置的 {display_name} API密钥")

            # 根据厂家类型调用相应的测试函数
            test_result = await self._test_provider_connection(
                provider_name,
                api_key,
                display_name,
                base_url_override=overrides.get("base_url"),
                test_model_override=overrides.get("test_model"),
            )

            return test_result

        except Exception as e:
            print(f"测试厂家API失败: {e}")
            return {
                "success": False,
                "message": f"测试失败: {str(e)}"
            }

    async def _test_provider_connection(
        self,
        provider_name: str,
        api_key: str,
        display_name: str,
        base_url_override: Optional[str] = None,
        test_model_override: Optional[str] = None,
    ) -> dict:
        """测试具体厂家的连接"""
        import asyncio

        def normalize_provider_aliases(value: Any) -> set[str]:
            provider_value = getattr(value, "value", value)
            normalized = str(provider_value or "").strip().lower()

            if not normalized:
                return set()

            alias_groups = {
                "kimi": {"kimi", "moonshot"},
                "moonshot": {"kimi", "moonshot"},
            }
            return alias_groups.get(normalized, {normalized})

        # 获取厂家的配置信息（包括 test_model）
        db = await self._get_db()
        providers_collection = db.llm_providers
        provider_data = await providers_collection.find_one({"name": provider_name})
        # 表单填写的测试模型优先
        test_model = test_model_override or (provider_data.get("test_model") if provider_data else None)

        llm_temperature = 0.1
        llm_max_tokens = 200
        llm_timeout = 15

        try:
            system_config = await self.get_system_config()
            llm_configs = system_config.llm_configs if system_config else []
            provider_aliases = normalize_provider_aliases(provider_name)

            def matches_provider(llm: Any) -> bool:
                llm_provider_aliases = normalize_provider_aliases(getattr(llm, "provider", None))
                return bool(provider_aliases & llm_provider_aliases)

            candidate_configs = [
                llm for llm in llm_configs
                if matches_provider(llm)
            ]

            matched_llm_config = None
            if test_model:
                matched_llm_config = next(
                    (
                        llm for llm in candidate_configs
                        if llm.model_name == test_model
                    ),
                    None
                )

            if matched_llm_config is None:
                matched_llm_config = next(
                    (
                        llm for llm in candidate_configs
                        if llm.enabled
                    ),
                    None
                )

            if matched_llm_config is not None:
                llm_temperature = matched_llm_config.temperature
                llm_max_tokens = matched_llm_config.max_tokens
                llm_timeout = matched_llm_config.timeout
                logger.info(
                    f"🔧 [{display_name}] API测试使用配置参数: "
                    f"model={matched_llm_config.model_name}, "
                    f"temperature={llm_temperature}, max_tokens={llm_max_tokens}, timeout={llm_timeout}"
                )
            else:
                candidate_summary = [
                    {
                        "provider": getattr(llm, "provider", None),
                        "model_name": getattr(llm, "model_name", None),
                        "enabled": getattr(llm, "enabled", None),
                    }
                    for llm in candidate_configs
                ]
                logger.info(
                    f"⚠️ [{display_name}] 未找到匹配的模型配置，使用测试默认值: "
                    f"temperature={llm_temperature}, max_tokens={llm_max_tokens}, timeout={llm_timeout}; "
                    f"provider_name={provider_name}, provider_aliases={sorted(provider_aliases)}, "
                    f"test_model={test_model}, candidate_configs={candidate_summary}"
                )
        except Exception as config_error:
            logger.warning(f"⚠️ [{display_name}] 读取模型测试配置失败，回退默认测试参数: {config_error}")

        try:
            # 聚合渠道（使用 OpenAI 兼容 API）
            if provider_name in ["302ai", "oneapi", "newapi", "custom_aggregator"]:
                # 获取厂家的 base_url
                base_url = base_url_override or (provider_data.get("default_base_url") if provider_data else None)
                return await asyncio.get_event_loop().run_in_executor(
                    None, self._test_openai_compatible_api, api_key, display_name, base_url, provider_name, test_model,
                    llm_temperature, llm_max_tokens, llm_timeout
                )
            elif provider_name == "google":
                # 获取厂家的 base_url
                base_url = base_url_override or (provider_data.get("default_base_url") if provider_data else None)
                return await asyncio.get_event_loop().run_in_executor(None, self._test_google_api, api_key, display_name, base_url, test_model)
            elif provider_name == "deepseek":
                return await asyncio.get_event_loop().run_in_executor(
                    None,
                    self._test_deepseek_api,
                    api_key,
                    display_name,
                    test_model,
                    llm_temperature,
                    llm_max_tokens,
                    llm_timeout,
                )
            elif provider_name == "dashscope":
                return await asyncio.get_event_loop().run_in_executor(None, self._test_dashscope_api, api_key, display_name, test_model)
            elif provider_name == "openrouter":
                return await asyncio.get_event_loop().run_in_executor(None, self._test_openrouter_api, api_key, display_name, test_model)
            elif provider_name == "openai":
                return await asyncio.get_event_loop().run_in_executor(None, self._test_openai_api, api_key, display_name, test_model)
            elif provider_name == "anthropic":
                return await asyncio.get_event_loop().run_in_executor(None, self._test_anthropic_api, api_key, display_name, test_model)
            elif provider_name == "qianfan":
                return await asyncio.get_event_loop().run_in_executor(None, self._test_qianfan_api, api_key, display_name, test_model)
            elif provider_name == "openai_compatible":
                # 🔥 通用的 OpenAI 兼容 API 测试
                logger.info(f"🔍 使用 OpenAI 兼容 API 测试通用兼容厂家: {provider_name}")
                # 获取厂家的 base_url
                base_url = base_url_override or (provider_data.get("default_base_url") if provider_data else None)

                if not base_url:
                    return {
                        "success": False,
                        "message": f"OpenAI 兼容厂家 {display_name} 未配置 API 基础 URL (default_base_url)"
                    }

                return await asyncio.get_event_loop().run_in_executor(
                    None, self._test_openai_compatible_api, api_key, display_name, base_url, provider_name, test_model,
                    llm_temperature, llm_max_tokens, llm_timeout
                )
            else:
                # 🔧 对于未知的自定义厂家，使用 OpenAI 兼容 API 测试
                logger.info(f"🔍 使用 OpenAI 兼容 API 测试自定义厂家: {provider_name}")
                # 获取厂家的 base_url
                base_url = base_url_override or (provider_data.get("default_base_url") if provider_data else None)

                if not base_url:
                    return {
                        "success": False,
                        "message": f"自定义厂家 {display_name} 未配置 API 基础 URL"
                    }

                return await asyncio.get_event_loop().run_in_executor(
                    None, self._test_openai_compatible_api, api_key, display_name, base_url, provider_name, test_model,
                    llm_temperature, llm_max_tokens, llm_timeout
                )
        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} 连接测试失败: {str(e)}"
            }

    def _test_google_api(self, api_key: str, display_name: str, base_url: str = None, test_model: str = None) -> dict:
        """测试Google AI API"""
        try:
            import requests

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "gemini-2.0-flash-exp"
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            logger.info(f"🔍 [Google AI 测试] 开始测试")
            logger.info(f"   display_name: {display_name}")
            logger.info(f"   model_name: {model_name}")
            logger.info(f"   base_url (原始): {base_url}")
            logger.info(f"   api_key 长度: {len(api_key) if api_key else 0}")

            # 使用配置的 base_url 或默认值
            if not base_url:
                base_url = "https://generativelanguage.googleapis.com/v1beta"
                logger.info(f"   ⚠️ base_url 为空，使用默认值: {base_url}")

            # 移除末尾的斜杠
            base_url = base_url.rstrip('/')
            logger.info(f"   base_url (去除斜杠): {base_url}")

            # 如果 base_url 以 /v1 结尾，替换为 /v1beta（Google AI 的正确端点）
            if base_url.endswith('/v1'):
                base_url = base_url[:-3] + '/v1beta'
                logger.info(f"   ✅ 将 /v1 替换为 /v1beta: {base_url}")

            # 构建完整的 API 端点（使用用户配置的模型）
            url = f"{base_url}/models/{model_name}:generateContent?key={api_key}"

            logger.info(f"🔗 [Google AI 测试] 最终请求 URL: {url.replace(api_key, '***')}")

            headers = {
                "Content-Type": "application/json"
            }

            # 🔧 增加 token 限制到 2000，避免思考模式消耗导致无输出
            data = {
                "contents": [{
                    "parts": [{
                        "text": "Hello, please respond with 'OK' if you can read this."
                    }]
                }],
                "generationConfig": {
                    "maxOutputTokens": 2000,
                    "temperature": 0.1
                }
            }

            response = requests.post(url, json=data, headers=headers, timeout=15)

            print(f"📥 [Google AI 测试] 响应状态码: {response.status_code}")

            if response.status_code == 200:
                # 打印完整的响应内容用于调试
                print(f"📥 [Google AI 测试] 响应内容（前1000字符）: {response.text[:1000]}")

                result = response.json()
                print(f"📥 [Google AI 测试] 解析后的 JSON 结构:")
                print(f"   - 顶层键: {list(result.keys())}")
                print(f"   - 是否包含 'candidates': {'candidates' in result}")
                if "candidates" in result:
                    print(f"   - candidates 长度: {len(result['candidates'])}")
                    if len(result['candidates']) > 0:
                        print(f"   - candidates[0] 的键: {list(result['candidates'][0].keys())}")

                if "candidates" in result and len(result["candidates"]) > 0:
                    candidate = result["candidates"][0]
                    print(f"📥 [Google AI 测试] candidate 结构: {candidate}")

                    # 检查 finishReason
                    finish_reason = candidate.get("finishReason", "")
                    print(f"📥 [Google AI 测试] finishReason: {finish_reason}")

                    if "content" in candidate:
                        content = candidate["content"]

                        # 检查是否有 parts
                        if "parts" in content and len(content["parts"]) > 0:
                            text = content["parts"][0].get("text", "")
                            print(f"📥 [Google AI 测试] 提取的文本: {text}")

                            if text and len(text.strip()) > 0:
                                return {
                                    "success": True,
                                    "message": f"{display_name} API连接测试成功"
                                }
                            else:
                                print(f"❌ [Google AI 测试] 文本为空")
                                return {
                                    "success": False,
                                    "message": f"{display_name} API响应内容为空"
                                }
                        else:
                            # content 中没有 parts，可能是因为 MAX_TOKENS 或其他原因
                            print(f"❌ [Google AI 测试] content 中没有 parts")
                            print(f"   content 的键: {list(content.keys())}")

                            if finish_reason == "MAX_TOKENS":
                                return {
                                    "success": False,
                                    "message": f"{display_name} API响应被截断（MAX_TOKENS），请增加 maxOutputTokens 配置"
                                }
                            else:
                                return {
                                    "success": False,
                                    "message": f"{display_name} API响应格式异常（缺少 parts，finishReason: {finish_reason}）"
                                }
                    else:
                        print(f"❌ [Google AI 测试] candidate 中缺少 'content'")
                        print(f"   candidate 的键: {list(candidate.keys())}")
                        return {
                            "success": False,
                            "message": f"{display_name} API响应格式异常（缺少 content）"
                        }
                else:
                    print(f"❌ [Google AI 测试] 缺少 candidates 或 candidates 为空")
                    return {
                        "success": False,
                        "message": f"{display_name} API无有效候选响应"
                    }
            elif response.status_code == 400:
                print(f"❌ [Google AI 测试] 400 错误，响应内容: {response.text[:500]}")
                try:
                    error_detail = response.json()
                    error_msg = error_detail.get("error", {}).get("message", "未知错误")
                    return {
                        "success": False,
                        "message": f"{display_name} API请求错误: {error_msg}"
                    }
                except:
                    return {
                        "success": False,
                        "message": f"{display_name} API请求格式错误"
                    }
            elif response.status_code == 403:
                print(f"❌ [Google AI 测试] 403 错误，响应内容: {response.text[:500]}")
                return {
                    "success": False,
                    "message": f"{display_name} 认证或权限异常，请检查账号、API Key 和模型访问权限"
                }
            elif response.status_code == 402:
                print(f"❌ [Google AI 测试] 402 错误，响应内容: {response.text[:500]}")
                return {
                    "success": False,
                    "message": f"{display_name} 账号额度不足，请检查余额、套餐或模型付费权限"
                }
            elif response.status_code == 503:
                print(f"❌ [Google AI 测试] 503 错误，响应内容: {response.text[:500]}")
                try:
                    error_detail = response.json()
                    error_code = error_detail.get("code", "")
                    error_msg = error_detail.get("message", "服务暂时不可用")

                    if error_code == "NO_KEYS_AVAILABLE":
                        return {
                            "success": False,
                            "message": f"{display_name} 中转服务暂时无可用密钥，请稍后重试或联系中转服务提供商"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} 服务暂时不可用: {error_msg}"
                        }
                except:
                    return {
                        "success": False,
                        "message": f"{display_name} 服务暂时不可用 (HTTP 503)"
                    }
            else:
                print(f"❌ [Google AI 测试] {response.status_code} 错误，响应内容: {response.text[:500]}")
                return {
                    "success": False,
                    "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    def _test_deepseek_api(
        self,
        api_key: str,
        display_name: str,
        test_model: str = None,
        temperature: float = 0.1,
        max_tokens: int = 200,
        timeout: int = 15,
    ) -> dict:
        """测试DeepSeek API"""
        try:
            import requests

            def _normalize_message_text(value: Any) -> str:
                if value is None:
                    return ""
                if isinstance(value, str):
                    return value.strip()
                if isinstance(value, list):
                    text_parts = []
                    for item in value:
                        if isinstance(item, dict):
                            text = item.get("text") or item.get("content") or item.get("reasoning_content")
                            if text:
                                text_parts.append(str(text))
                        elif item:
                            text_parts.append(str(item))
                    return "".join(text_parts).strip()
                return str(value).strip()

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "deepseek-chat"
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            logger.info(f"🔍 [DeepSeek 测试] 使用模型: {model_name}")

            url = "https://api.deepseek.com/chat/completions"
            effective_temperature = float(temperature if temperature is not None else 0.1)
            effective_timeout = max(int(timeout if timeout is not None else 15), 1)
            requested_max_tokens = int(max_tokens if max_tokens is not None else 200)
            effective_max_tokens = max(requested_max_tokens, 256)

            logger.info(
                f"🔧 [DeepSeek 测试] 使用测试参数: "
                f"temperature={effective_temperature}, max_tokens={effective_max_tokens}, timeout={effective_timeout}"
            )

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }

            data = {
                "model": model_name,
                "messages": [
                    {"role": "user", "content": "你好，请简单介绍一下你自己。"}
                ],
                "max_tokens": effective_max_tokens,
                "temperature": effective_temperature
            }

            response = requests.post(url, json=data, headers=headers, timeout=effective_timeout)

            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    choice = result["choices"][0] or {}
                    message = choice.get("message") or {}
                    content = _normalize_message_text(message.get("content"))
                    reasoning_content = _normalize_message_text(message.get("reasoning_content"))
                    finish_reason = str(choice.get("finish_reason") or "").lower()

                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    elif reasoning_content:
                        logger.info(
                            f"✅ [{display_name}] DeepSeek 测试返回 reasoning_content，视为连接成功: "
                            f"finish_reason={finish_reason or 'N/A'}"
                        )
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    elif finish_reason in {"length", "max_tokens"}:
                        logger.info(
                            f"✅ [{display_name}] DeepSeek 测试响应因 token 限制截断，视为连接成功: "
                            f"finish_reason={finish_reason}, max_tokens={effective_max_tokens}"
                        )
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功（响应因 token 限制截断）"
                        }
                    else:
                        logger.warning(
                            f"⚠️ [{display_name}] DeepSeek 测试返回空内容: "
                            f"finish_reason={finish_reason or 'N/A'}, has_reasoning={bool(reasoning_content)}, "
                            f"response_keys={list(result.keys())}"
                        )
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            elif response.status_code == 401:
                return {
                    "success": False,
                    "message": f"{display_name} 账号认证失败，请检查 API Key、账号状态和模型访问权限"
                }
            elif response.status_code == 402:
                return {
                    "success": False,
                    "message": f"{display_name} 账号额度不足，请检查余额、套餐配额或模型付费权限"
                }
            elif response.status_code == 403:
                return {
                    "success": False,
                    "message": f"{display_name} 账号权限不足，或当前模型配额已用完，请检查套餐和模型授权"
                }
            else:
                return {
                    "success": False,
                    "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    def _test_dashscope_api(self, api_key: str, display_name: str, test_model: str = None) -> dict:
        """测试阿里云百炼API"""
        try:
            import requests

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "qwen-turbo"
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            logger.info(f"🔍 [DashScope 测试] 使用模型: {model_name}")
            #logger.info(f"🔍 [DashScope 测试] API Key: 已配置（脱敏）")
            logger.info(f"🔍 [DashScope 测试] API Key 长度: {len(api_key) if api_key else 0}")

            # 使用阿里云百炼的OpenAI兼容接口
            url = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }

            data = {
                "model": model_name,
                "messages": [
                    {"role": "user", "content": "你好，请简单介绍一下你自己。"}
                ],
                "max_tokens": 50,
                "temperature": 0.1
            }

            response = requests.post(url, json=data, headers=headers, timeout=10)

            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            else:
                return {
                    "success": False,
                    "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    def _test_openrouter_api(self, api_key: str, display_name: str, test_model: str = None) -> dict:
        """测试OpenRouter API"""
        try:
            import requests

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "meta-llama/llama-3.2-3b-instruct:free"  # 使用免费模型
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            url = "https://openrouter.ai/api/v1/chat/completions"

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": "https://tradingagents.cn",  # OpenRouter要求
                "X-Title": "TradingAgents-CN"
            }

            data = {
                "model": model_name,
                "messages": [
                    {"role": "user", "content": "你好，请简单介绍一下你自己。"}
                ],
                "max_tokens": 50,
                "temperature": 0.1
            }

            response = requests.post(url, json=data, headers=headers, timeout=15)

            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            else:
                return {
                    "success": False,
                    "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    def _test_openai_api(self, api_key: str, display_name: str, test_model: str = None) -> dict:
        """测试OpenAI API"""
        try:
            import requests

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "gpt-3.5-turbo"
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            url = "https://api.openai.com/v1/chat/completions"

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }

            data = {
                "model": model_name,
                "messages": [
                    {"role": "user", "content": "你好，请简单介绍一下你自己。"}
                ],
                "max_tokens": 50,
                "temperature": 0.1
            }

            response = requests.post(url, json=data, headers=headers, timeout=10)

            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            else:
                return {
                    "success": False,
                    "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    def _test_anthropic_api(self, api_key: str, display_name: str, test_model: str = None) -> dict:
        """测试Anthropic API"""
        try:
            import requests

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "claude-3-haiku-20240307"
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            url = "https://api.anthropic.com/v1/messages"

            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01"
            }

            data = {
                "model": model_name,
                "max_tokens": 50,
                "messages": [
                    {"role": "user", "content": "你好，请简单介绍一下你自己。"}
                ]
            }

            response = requests.post(url, json=data, headers=headers, timeout=10)

            if response.status_code == 200:
                result = response.json()
                if "content" in result and len(result["content"]) > 0:
                    content = result["content"][0]["text"]
                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            else:
                return {
                    "success": False,
                    "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    def _test_qianfan_api(self, api_key: str, display_name: str, test_model: str = None) -> dict:
        """测试百度千帆API"""
        try:
            import requests

            # 🔥 优先使用用户填写的测试模型，如果没有则使用默认模型
            if test_model and test_model.strip():
                model_name = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {model_name}")
            else:
                model_name = "ernie-3.5-8k"
                logger.info(f"⚠️ 未指定模型，使用默认模型: {model_name}")

            # 千帆新一代API使用OpenAI兼容接口
            url = "https://qianfan.baidubce.com/v2/chat/completions"

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }

            data = {
                "model": model_name,
                "messages": [
                    {"role": "user", "content": "你好，请简单介绍一下你自己。"}
                ],
                "max_tokens": 50,
                "temperature": 0.1
            }

            response = requests.post(url, json=data, headers=headers, timeout=15)

            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            elif response.status_code == 401:
                return {
                    "success": False,
                    "message": f"{display_name} 账号认证失败，请检查 API Key、账号状态和模型访问权限"
                }
            elif response.status_code == 402:
                return {
                    "success": False,
                    "message": f"{display_name} 账号额度不足，请检查余额、套餐配额或模型付费权限"
                }
            elif response.status_code == 403:
                return {
                    "success": False,
                    "message": f"{display_name} 账号权限不足，或当前模型配额已用完，请检查套餐和模型授权"
                }
            else:
                try:
                    error_detail = response.json()
                    error_msg = error_detail.get("error", {}).get("message", f"HTTP {response.status_code}")
                    return {
                        "success": False,
                        "message": f"{display_name} API测试失败: {error_msg}"
                    }
                except:
                    return {
                        "success": False,
                        "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                    }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }

    async def fetch_provider_models(
        self,
        provider_id: str,
        filters: Optional[Dict[str, Any]] = None,
        api_key_override: Optional[str] = None,
        base_url_override: Optional[str] = None,
    ) -> dict:
        """从厂家 API 获取模型列表

        Args:
            provider_id: 厂家 ID
            filters: 可选的筛选参数（前端拉取后在客户端筛选，服务端仅做兼容接收）
            api_key_override: 直接使用指定的 API Key（用于向导流程：厂家还没落库，
                但用户刚填了 Key）。传入时跳过数据库 / 环境变量查找。
            base_url_override: 直接使用指定的 base_url（同上）。
        """
        try:
            filters = filters or {}
            print(f"🔍 获取厂家模型列表 - provider_id: {provider_id}, filters: {filters}")

            db = await self._get_db()
            providers_collection = db.llm_providers

            # 兼容处理：尝试 ObjectId 和字符串两种类型
            from bson import ObjectId
            provider_data = None
            try:
                provider_data = await providers_collection.find_one({"_id": ObjectId(provider_id)})
            except Exception:
                pass

            if not provider_data:
                provider_data = await providers_collection.find_one({"_id": provider_id})

            # 前端可能传的是厂家 name（如 "sensenova"）而非 _id，按 name 兜底查找。
            if not provider_data and provider_id:
                provider_data = await providers_collection.find_one({"name": provider_id})

            # 支持覆盖参数：向导流程下厂家可能尚未落库（provider_id 传占位符），
            # 或用户刚填了新的 Key / base_url 还没保存。此时用覆盖值直连 API。
            if api_key_override is None and base_url_override is None:
                if not provider_data:
                    return {
                        "success": False,
                        "message": f"厂家不存在 (ID: {provider_id})"
                    }
            else:
                # 覆盖模式：用覆盖值构造最小厂家视图，缺省字段从数据库补齐
                provider_data = dict(provider_data or {})
                if base_url_override is not None:
                    provider_data["default_base_url"] = base_url_override
                if api_key_override is not None:
                    provider_data["api_key"] = api_key_override
                provider_data.setdefault("name", provider_id)
                provider_data.setdefault("display_name", provider_data["name"])

            # name 兜底：覆盖模式下 provider_data 可能由占位符 provider_id 构造；
            # 数据库记录也可能缺 name 字段。缺省回落到 provider_id，避免下游拿到 None。
            provider_name = provider_data.get("name") or provider_id
            api_key = provider_data.get("api_key")
            base_url = provider_data.get("default_base_url")
            display_name = provider_data.get("display_name", provider_name)

            # 火山方舟编程：直接返回硬编码的 11 个模型，不调 API
            if provider_name == "volcengine_coding":
                coding_plan_models = [
                    {"id": "doubao-seed-2.0-code", "name": "Doubao-Seed-2.0-Code"},
                    {"id": "doubao-seed-2.0-pro", "name": "Doubao-Seed-2.0-pro"},
                    {"id": "doubao-seed-2.0-lite", "name": "Doubao-Seed-2.0-lite"},
                    {"id": "doubao-seed-code", "name": "Doubao-Seed-Code"},
                    {"id": "glm-5.2", "name": "GLM-5.2"},
                    {"id": "kimi-k2.7-code", "name": "Kimi-K2.7-Code"},
                    {"id": "minimax-m3", "name": "MiniMax-M3"},
                    {"id": "deepseek-v4-flash", "name": "DeepSeek-V4-Flash"},
                    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro"},
                    {"id": "minimax-m2.7", "name": "MiniMax-M2.7"},
                    {"id": "kimi-k2.6", "name": "Kimi-K2.6"},
                ]
                print(f"✅ [火山方舟编程] 直接返回 {len(coding_plan_models)} 个预设模型")
                return {
                    "success": True,
                    "models": coding_plan_models,
                    "message": f"成功获取 {len(coding_plan_models)} 个预设模型"
                }

            # 🔥 判断数据库中的 API Key 是否有效
            if not self._is_valid_api_key(api_key):
                # 数据库中的 Key 无效，尝试从环境变量读取
                env_api_key = self._get_env_api_key(provider_name)
                if env_api_key:
                    api_key = env_api_key
                    print(f"✅ 数据库配置无效，从环境变量读取到 {display_name} 的 API Key")
                else:
                    # 某些聚合平台（如 OpenRouter）的 /models 端点不需要 API Key
                    print(f"⚠️ {display_name} 未配置有效的API密钥，尝试无认证访问")
            else:
                print(f"✅ 使用数据库配置的 {display_name} API密钥")

            if not base_url:
                return {
                    "success": False,
                    "message": f"{display_name} 未配置 API 基础地址 (default_base_url)"
                }

            # 调用 OpenAI 兼容的 /v1/models 端点
            import asyncio
            result = await asyncio.get_event_loop().run_in_executor(
                None, self._fetch_models_from_api, str(api_key or ""), str(base_url), str(display_name), str(provider_name)
            )

            return result

        except Exception as e:
            print(f"获取模型列表失败: {e}")
            import traceback
            traceback.print_exc()
            return {
                "success": False,
                "message": f"获取模型列表失败: {str(e)}"
            }

    def _fetch_models_from_api(self, api_key: str, base_url: str, display_name: str, provider_name: str = None) -> dict:
        """从 API 获取模型列表"""
        try:
            import requests

            # 🔧 智能版本号处理：只有在没有版本号的情况下才添加 /v1
            # 避免对已有版本号的URL（如智谱AI的 /v4）重复添加 /v1
            import re
            base_url = base_url.rstrip("/")
            if not re.search(r'/v\d+$', base_url):
                # URL末尾没有版本号，添加 /v1（OpenAI标准）
                base_url = base_url + "/v1"
                logger.info(f"   [获取模型列表] 添加 /v1 版本号: {base_url}")
            else:
                # URL已包含版本号（如 /v4），不添加
                logger.info(f"   [获取模型列表] 检测到已有版本号，保持原样: {base_url}")

            url = f"{base_url}/models"

            # 构建请求头
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
                print(f"🔍 请求 URL: {url} (with API Key)")
            else:
                print(f"🔍 请求 URL: {url} (without API Key)")

            response = requests.get(url, headers=headers, timeout=15)

            print(f"📊 响应状态码: {response.status_code}")
            print(f"📊 响应内容: {response.text[:500]}...")

            if response.status_code == 200:
                result = response.json()
                print(f"📊 响应 JSON 结构: {list(result.keys())}")

                if "data" in result and isinstance(result["data"], list):
                    all_models = result["data"]
                    print(f"📊 API 返回 {len(all_models)} 个模型")

                    # 打印前几个模型的完整结构（用于调试价格字段）
                    if all_models:
                        print(f"🔍 第一个模型的完整结构:")
                        import json
                        print(json.dumps(all_models[0], indent=2, ensure_ascii=False))

                    # 打印所有 Anthropic 模型（用于调试）
                    anthropic_models = [m for m in all_models if "anthropic" in m.get("id", "").lower()]
                    if anthropic_models:
                        print(f"🔍 Anthropic 模型列表 ({len(anthropic_models)} 个):")
                        for m in anthropic_models[:20]:  # 只打印前 20 个
                            print(f"   - {m.get('id')}")

                    # 过滤：只保留主流大厂的常用模型
                    filtered_models = self._filter_popular_models(all_models, provider_name)
                    print(f"✅ 过滤后保留 {len(filtered_models)} 个常用模型")

                    # 转换模型格式，包含价格信息
                    formatted_models = self._format_models_with_pricing(filtered_models)

                    return {
                        "success": True,
                        "models": formatted_models,
                        "message": f"成功获取 {len(formatted_models)} 个常用模型（已过滤）"
                    }
                else:
                    print(f"❌ 响应格式异常，期望 'data' 字段为列表")
                    return {
                        "success": False,
                        "message": f"{display_name} API 响应格式异常（缺少 data 字段或格式不正确）"
                    }
            elif response.status_code == 401:
                return {
                    "success": False,
                    "message": f"{display_name} 账号认证失败，请检查 API Key、账号状态和模型访问权限"
                }
            elif response.status_code == 402:
                return {
                    "success": False,
                    "message": f"{display_name} 账号额度不足，请检查余额、套餐配额或模型付费权限"
                }
            elif response.status_code == 403:
                return {
                    "success": False,
                    "message": f"{display_name} 账号权限不足，请检查套餐和模型授权"
                }
            else:
                try:
                    error_detail = response.json()
                    error_msg = error_detail.get("error", {}).get("message", f"HTTP {response.status_code}")
                    print(f"❌ API 错误: {error_msg}")
                    return {
                        "success": False,
                        "message": f"{display_name} API请求失败: {error_msg}"
                    }
                except:
                    print(f"❌ HTTP 错误: {response.status_code}")
                    return {
                        "success": False,
                        "message": f"{display_name} API请求失败: HTTP {response.status_code}, 响应: {response.text[:200]}"
                    }

        except Exception as e:
            print(f"❌ 异常: {e}")
            import traceback
            traceback.print_exc()
            return {
                "success": False,
                "message": f"{display_name} API请求异常: {str(e)}"
            }

    def _format_models_with_pricing(self, models: list) -> list:
        """
        格式化模型列表，包含价格信息

        支持多种价格格式：
        1. OpenRouter: pricing.prompt/completion (USD per token)
        2. 302.ai: price.prompt/completion 或 price.input/output
        3. 其他: 可能没有价格信息
        """
        formatted = []
        for model in models:
            model_id = model.get("id", "")
            model_name = model.get("name", model_id)

            # 尝试从多个字段获取价格信息
            input_price_per_1k = None
            output_price_per_1k = None

            # 方式1：OpenRouter 格式 (pricing.prompt/completion)
            pricing = model.get("pricing", {})
            if pricing:
                prompt_price = pricing.get("prompt", "0")  # USD per token
                completion_price = pricing.get("completion", "0")  # USD per token

                try:
                    if prompt_price and float(prompt_price) > 0:
                        input_price_per_1k = float(prompt_price) * 1000
                    if completion_price and float(completion_price) > 0:
                        output_price_per_1k = float(completion_price) * 1000
                except (ValueError, TypeError):
                    pass

            # 方式2：302.ai 格式 (price.prompt/completion 或 price.input/output)
            if not input_price_per_1k and not output_price_per_1k:
                price = model.get("price", {})
                if price and isinstance(price, dict):
                    # 尝试 prompt/completion 字段
                    prompt_price = price.get("prompt") or price.get("input")
                    completion_price = price.get("completion") or price.get("output")

                    try:
                        if prompt_price and float(prompt_price) > 0:
                            # 假设是 per token，转换为 per 1K tokens
                            input_price_per_1k = float(prompt_price) * 1000
                        if completion_price and float(completion_price) > 0:
                            output_price_per_1k = float(completion_price) * 1000
                    except (ValueError, TypeError):
                        pass

            # 获取上下文长度
            context_length = model.get("context_length")
            if not context_length:
                # 尝试从 top_provider 获取
                top_provider = model.get("top_provider", {})
                context_length = top_provider.get("context_length")

            # 如果还是没有，尝试从 max_completion_tokens 推断
            if not context_length:
                max_tokens = model.get("max_completion_tokens")
                if max_tokens and max_tokens > 0:
                    # 通常上下文长度是最大输出的 4-8 倍
                    context_length = max_tokens * 4

            formatted_model = {
                "id": model_id,
                "name": model_name,
                "context_length": context_length,
                "input_price_per_1k": input_price_per_1k,
                "output_price_per_1k": output_price_per_1k,
            }

            formatted.append(formatted_model)

            # 打印价格信息（用于调试）
            if input_price_per_1k or output_price_per_1k:
                print(f"💰 {model_id}: 输入=${input_price_per_1k:.6f}/1K, 输出=${output_price_per_1k:.6f}/1K")

        return formatted

    def _filter_popular_models(self, models: list, provider_name: str = None) -> list:
        """过滤模型列表，剔除过时/预览版本，其余一律保留

        历史实现只保留 OpenAI / Anthropic / Google 三大厂及 doubao/ep 前缀，
        导致国产与聚合渠道模型（deepseek / qwen / glm / kimi / sensenova 等）
        在 fetch-models 阶段被静默全部丢弃——用户看到的不是"配完不显示"，
        而是"压根拉不出来"（issue #785）。现改为：只剔除明确过时/预览的版本，
        不再做厂商白名单。
        """
        import re

        # 入参防御：调用方可能传 None（fetch 失败 / 厂商无模型），不能抛 TypeError
        if not models:
            return []

        # 火山方舟编程：不过滤，返回所有模型（API 已按套餐权限返回对应的模型）
        # 火山方舟（非编程）：同上
        if provider_name in ("volcengine_coding", "volcengine"):
            print(f"✅ [{provider_name}] 返回全部 {len(models)} 个模型（不过滤）")
            return models

        # 统一的「分隔符 + 关键词」模式：避免裸子串误伤（如 flash 是 DeepSeek
        # 稳定线名，pretrained 与 preview 无关）。三个分支：
        #   1. 标签在最开头        —— free-basic、instruct-v3
        #   2. 标签前有 -_:. 分隔  —— kimi-k2-preview、glm-4.5-online
        #   3. 标签跟在 / 后       —— Ollama 写法 deepseek-v3/free、/free
        exclude_pattern = re.compile(
            r'(?:^'                                    # 分支1：字符串开头
            r'|[-_:]\s*'                               # 分支2：- _ : . 分隔符
            r'|/\s*)'                                  # 分支3：路径分隔符
            r'(preview|experimental|alpha|beta|nitro|rc'
            r'|online|extended|instruct|free)\b'
        )

        # 带日期的版本快照（gpt-4o-2024-05-13 / deepseek-v3-20250110）
        # 这类版本通常会被 API 侧的无前缀别名（gpt-4o、deepseek-v3）取代
        date_pattern = re.compile(r'-\d{4}-\d{2}-\d{2}|\d{8}$')

        filtered = []
        for model in models:
            model_id = model.get("id", "")
            model_name = model.get("name", model_id)

            id_lower = model_id.lower()
            name_lower = model_name.lower()

            if exclude_pattern.search(id_lower) or exclude_pattern.search(name_lower):
                print(f"⏭️ 跳过预览/实验/功能变体版本: {model_id}")
                continue

            if date_pattern.search(id_lower):
                print(f"⏭️ 跳过日期快照版本: {model_id}")
                continue

            filtered.append(model)

        return filtered

    def _test_openai_compatible_api(
        self,
        api_key: str,
        display_name: str,
        base_url: str = None,
        provider_name: str = None,
        test_model: str = None,
        temperature: float = 0.1,
        max_tokens: int = 200,
        timeout: int = 15,
    ) -> dict:
        """测试 OpenAI 兼容 API（用于聚合渠道和自定义厂家）"""
        try:
            import requests

            # 如果没有提供 base_url，使用默认值
            if not base_url:
                return {
                    "success": False,
                    "message": f"{display_name} 未配置 API 基础地址 (default_base_url)"
                }

            # 🔧 智能版本号处理：只有在没有版本号的情况下才添加 /v1
            # 避免对已有版本号的URL（如智谱AI的 /v4）重复添加 /v1
            import re
            logger.info(f"   [测试API] 原始 base_url: {base_url}")
            base_url = base_url.rstrip("/")
            logger.info(f"   [测试API] 去除斜杠后: {base_url}")

            if not re.search(r'/v\d+$', base_url):
                # URL末尾没有版本号，添加 /v1（OpenAI标准）
                base_url = base_url + "/v1"
                logger.info(f"   [测试API] 添加 /v1 版本号: {base_url}")
            else:
                # URL已包含版本号（如 /v4），不添加
                logger.info(f"   [测试API] 检测到已有版本号，保持原样: {base_url}")

            url = f"{base_url}/chat/completions"
            logger.info(f"   [测试API] 最终请求URL: {url}")

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }

            # 🔥 优先使用用户填写的测试模型，如果没有则根据厂家类型选择默认模型
            if test_model and test_model.strip():
                # 用户填写了测试模型，优先使用
                final_test_model = test_model.strip()
                logger.info(f"🔍 使用用户指定的测试模型: {final_test_model}")
            else:
                # 用户未填写，使用系统默认值
                final_test_model = "gpt-3.5-turbo"  # 默认模型
                if provider_name == "siliconflow":
                    # 硅基流动使用免费的 Qwen 模型进行测试
                    final_test_model = "Qwen/Qwen2.5-7B-Instruct"
                    logger.info(f"🔍 硅基流动使用测试模型: {final_test_model}")
                elif provider_name == "zhipu":
                    # 智谱AI使用 glm-4 模型进行测试
                    final_test_model = "glm-4.5-flash"
                    logger.info(f"🔍 智谱AI使用测试模型: {final_test_model}")
                elif provider_name == "modelflare":
                    # Modelflare聚合网关使用官方示例模型进行测试
                    final_test_model = "gpt-5.6-sol"
                    logger.info(f"🔍 Modelflare使用测试模型: {final_test_model}")
                elif provider_name == "x6":
                    # X6.AI聚合网关使用默认测试模型
                    final_test_model = "zhipu/glm-5.3-flash-discount"
                    logger.info(f"🔍 X6.AI使用测试模型: {final_test_model}")
                else:
                    logger.info(f"🔍 使用默认测试模型: {final_test_model}")

            # 使用一个通用的模型名称进行测试
            # 聚合渠道通常支持多种模型，这里使用用户指定的或默认的测试模型
            data = {
                "model": final_test_model,
                "messages": [
                    {"role": "user", "content": "Hello, please respond with 'OK' if you can read this."}
                ],
                "max_tokens": max_tokens,
                "temperature": temperature
            }

            response = requests.post(url, json=data, headers=headers, timeout=timeout)

            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    if content and len(content.strip()) > 0:
                        return {
                            "success": True,
                            "message": f"{display_name} API连接测试成功"
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"{display_name} API响应为空"
                        }
                else:
                    return {
                        "success": False,
                        "message": f"{display_name} API响应格式异常"
                    }
            elif response.status_code == 401:
                return {
                    "success": False,
                    "message": f"{display_name} 账号认证失败，请检查 API Key、账号状态和模型访问权限"
                }
            elif response.status_code == 402:
                return {
                    "success": False,
                    "message": f"{display_name} 账号额度不足，请检查余额、套餐配额或模型付费权限"
                }
            elif response.status_code == 403:
                return {
                    "success": False,
                    "message": f"{display_name} 账号权限不足，或当前模型配额已用完，请检查套餐和模型授权"
                }
            else:
                try:
                    error_detail = response.json()
                    error_msg = error_detail.get("error", {}).get("message", f"HTTP {response.status_code}")
                    logger.error(f"❌ [{display_name}] API测试失败")
                    logger.error(f"   请求URL: {url}")
                    logger.error(f"   状态码: {response.status_code}")
                    logger.error(f"   错误详情: {error_detail}")
                    return {
                        "success": False,
                        "message": f"{display_name} API测试失败: {error_msg}"
                    }
                except:
                    logger.error(f"❌ [{display_name}] API测试失败")
                    logger.error(f"   请求URL: {url}")
                    logger.error(f"   状态码: {response.status_code}")
                    logger.error(f"   响应内容: {response.text[:500]}")
                    return {
                        "success": False,
                        "message": f"{display_name} API测试失败: HTTP {response.status_code}"
                    }

        except Exception as e:
            return {
                "success": False,
                "message": f"{display_name} API测试异常: {str(e)}"
            }


# 创建全局实例
config_service = ConfigService()
