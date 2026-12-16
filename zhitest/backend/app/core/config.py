from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """运行配置。真实密钥只从环境变量读取，不写入代码仓库。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    app_name: str = "智测 ZhiTest"
    env: str = Field(default="development", validation_alias=AliasChoices("ZHITEST_ENV"))
    database_url: str = Field(
        default="postgresql+psycopg://zhitest:zhitest@127.0.0.1:5432/zhitest",
        validation_alias=AliasChoices("DATABASE_URL"),
    )
    auto_bootstrap: bool = Field(default=True, validation_alias=AliasChoices("ZHITEST_AUTO_BOOTSTRAP"))
    seed_demo: bool = Field(default=True, validation_alias=AliasChoices("ZHITEST_SEED_DEMO"))
    admin_username: str = Field(default="admin", validation_alias=AliasChoices("ZHITEST_ADMIN_USERNAME"))
    admin_password: str = Field(default="", validation_alias=AliasChoices("ZHITEST_ADMIN_PASSWORD"))
    admin_display_name: str = Field(
        default="系统管理员",
        validation_alias=AliasChoices("ZHITEST_ADMIN_DISPLAY_NAME"),
    )
    session_ttl_seconds: int = Field(default=7200, validation_alias=AliasChoices("ZHITEST_SESSION_TTL_SECONDS"))
    session_cookie_name: str = "zhitest_session"
    cookie_secure: bool = Field(default=False, validation_alias=AliasChoices("ZHITEST_COOKIE_SECURE"))
    trust_proxy: bool = Field(default=False, validation_alias=AliasChoices("ZHITEST_TRUST_PROXY"))
    cors_origins: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        validation_alias=AliasChoices("ZHITEST_CORS_ORIGINS"),
    )
    log_level: str = Field(default="INFO", validation_alias=AliasChoices("ZHITEST_LOG_LEVEL"))
    target_allowlist: str = Field(
        default="127.0.0.1,localhost,::1",
        validation_alias=AliasChoices("ZHITEST_TARGET_ALLOWLIST"),
    )
    llm_base_url: str = Field(
        default="https://api.deepseek.com",
        validation_alias=AliasChoices("ZHITEST_LLM_BASE_URL"),
    )
    llm_model: str = Field(default="deepseek-chat", validation_alias=AliasChoices("ZHITEST_LLM_MODEL"))
    llm_api_key: str = Field(default="", validation_alias=AliasChoices("ZHITEST_LLM_API_KEY"))
    # US-10.2：模型限额与阈值告警。FR-COM-02 规定一次生成最多 2 次调用且修正/重试共享预算。
    llm_max_calls_per_generation: int = Field(
        default=2, validation_alias=AliasChoices("ZHITEST_LLM_MAX_CALLS_PER_GENERATION")
    )
    llm_call_budget_per_day: int = Field(
        default=1000, validation_alias=AliasChoices("ZHITEST_LLM_CALL_BUDGET_PER_DAY")
    )
    llm_token_budget_per_day: int = Field(
        default=1000000, validation_alias=AliasChoices("ZHITEST_LLM_TOKEN_BUDGET_PER_DAY")
    )
    llm_alert_threshold_percent: int = Field(
        default=80, validation_alias=AliasChoices("ZHITEST_LLM_ALERT_THRESHOLD_PERCENT")
    )
    github_token: str = Field(default="", validation_alias=AliasChoices("ZHITEST_GITHUB_TOKEN"))
    github_proxy: str = Field(default="", validation_alias=AliasChoices("ZHITEST_GITHUB_PROXY"))
    secret_key: str = Field(default="", validation_alias=AliasChoices("ZHITEST_SECRET_KEY"))
    # US-08.3：行覆盖率采集地址（coverage json 报告）。留空表示未配置，采集结果为 unavailable。
    coverage_endpoint: str = Field(default="", validation_alias=AliasChoices("ZHITEST_COVERAGE_ENDPOINT"))
    # US-08.4：证据归档根目录与保留期（天）。
    artifact_dir: str = Field(default="var/artifacts", validation_alias=AliasChoices("ZHITEST_ARTIFACT_DIR"))
    artifact_retention_days: int = Field(
        default=180, validation_alias=AliasChoices("ZHITEST_ARTIFACT_RETENTION_DAYS")
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # 应用管理员在数据库中保存的运行时覆盖项（见 modules/system_settings）。
    for field, value in _RUNTIME_OVERRIDES.items():
        if hasattr(settings, field):
            setattr(settings, field, value)
    return settings


# 运行时配置覆盖：由系统配置模块写入，清缓存后下一次 get_settings() 即返回新值。
_RUNTIME_OVERRIDES: dict[str, object] = {}


def set_runtime_overrides(overrides: dict[str, object]) -> None:
    _RUNTIME_OVERRIDES.clear()
    _RUNTIME_OVERRIDES.update(overrides)
    get_settings.cache_clear()


def runtime_override_fields() -> list[str]:
    return sorted(_RUNTIME_OVERRIDES)
