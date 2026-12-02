"""
v3.0.3 migration

新增 X6.AI 聚合网关厂家与模型目录。

增量插入，不修改/删除任何现有文档，保留用户已配置的 API Key。
所有操作幂等（可安全重复执行）。
"""

from datetime import datetime, timezone

VERSION = "3.0.3"
DESCRIPTION = "新增 X6.AI 聚合网关厂家与模型目录"


X6_PROVIDER = {
    "name": "x6",
    "display_name": "X6.AI",
    "description": "X6.AI聚合网关，一个Key直连Claude、GPT、Gemini、Grok及国产主流模型等100+模型，缓存命中保底91%，会员$5/月起，注册送8折、9折优惠券",
    "website": "https://x6.ai",
    "api_doc_url": "https://x6.ai/en/docs",
    "default_base_url": "https://api.x6.ai/v1",
    "test_model": "zhipu/glm-5.3-flash-discount",
    "is_active": True,
    "supported_features": ["chat", "completion", "function_calling", "streaming"],
}

X6_CATALOG = {
    "provider": "x6",
    "provider_name": "X6.AI",
    "models": [
        {
            "name": "zhipu/glm-5.3-flash-discount",
            "display_name": "GLM 5.3 Flash Discount (X6.AI)",
            "description": "智谱 GLM 高速模型折扣版，经 X6.AI 网关路由（默认测试模型）",
            "context_length": 128000,
            "currency": "CNY",
            "capabilities": ["chat", "function_calling"],
        },
        {
            "name": "deepseek/deepseek-chat",
            "display_name": "DeepSeek Chat (X6.AI)",
            "description": "DeepSeek 对话模型，经 X6.AI 网关路由",
            "context_length": 128000,
            "currency": "CNY",
            "capabilities": ["chat", "function_calling"],
        },
    ],
}


async def upgrade(db):
    now = datetime.now(timezone.utc)

    # 1) 厂家：仅当不存在时插入，不动现有数据（保留用户已配置的 API Key）
    if not await db.llm_providers.find_one({"name": "x6"}):
        provider_data = dict(X6_PROVIDER)
        provider_data["created_at"] = now
        provider_data["updated_at"] = now
        await db.llm_providers.insert_one(provider_data)
        print("✅ 已插入 X6.AI 厂家配置")
    else:
        print("ℹ️ X6.AI 厂家已存在，跳过")

    # 2) 模型目录：仅当不存在时插入
    if not await db.model_catalog.find_one({"provider": "x6"}):
        catalog_data = dict(X6_CATALOG)
        catalog_data["created_at"] = now
        catalog_data["updated_at"] = now
        await db.model_catalog.insert_one(catalog_data)
        print("✅ 已插入 X6.AI 模型目录")
    else:
        print("ℹ️ X6.AI 模型目录已存在，跳过")


async def downgrade(db):
    await db.llm_providers.delete_one({"name": "x6"})
    await db.model_catalog.delete_one({"provider": "x6"})
