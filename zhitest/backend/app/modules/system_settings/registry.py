"""可运行时修改的配置项注册表。

每项声明：对应 Settings 字段、类型、分组、是否密钥（脱敏）、是否需重启服务。
前端据此渲染表单，后端据此做类型校验与脱敏，避免两边各写一套。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class SettingSpec:
    key: str
    label: str
    group: str
    field: str
    value_type: str  # str | int | bool
    secret: bool = False
    requires_restart: bool = False
    description: str = ""


# settings.<field> 与 app.core.config.Settings 字段一一对应
SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="llm.baseUrl",
        label="模型服务地址",
        group="model",
        field="llm_base_url",
        value_type="str",
        description="OpenAI 兼容的 API 地址，例如 https://api.deepseek.com",
    ),
    SettingSpec(
        key="llm.model",
        label="模型名称",
        group="model",
        field="llm_model",
        value_type="str",
        description="生成与草稿功能调用的模型标识，例如 deepseek-chat",
    ),
    SettingSpec(
        key="llm.apiKey",
        label="模型 API 密钥",
        group="model",
        field="llm_api_key",
        value_type="str",
        secret=True,
        description="保存前需配置 ZHITEST_SECRET_KEY，数据库加密存储。留空则回退到环境变量",
    ),
    SettingSpec(
        key="limits.sessionTtlSeconds",
        label="会话有效期（秒）",
        group="limits",
        field="session_ttl_seconds",
        value_type="int",
        description="登录会话的生存时间，新登录的连接立即生效",
    ),
    SettingSpec(
        key="limits.logLevel",
        label="日志级别",
        group="limits",
        field="log_level",
        value_type="str",
        requires_restart=True,
        description="修改后需重启 API 服务才会生效",
    ),
    SettingSpec(
        key="security.targetAllowlist",
        label="执行目标白名单",
        group="security",
        field="target_allowlist",
        value_type="str",
        description="允许被测服务访问的主机，逗号分隔；SSRF 校验实时生效",
    ),
    SettingSpec(
        key="security.corsOrigins",
        label="CORS 允许来源",
        group="security",
        field="cors_origins",
        value_type="str",
        requires_restart=True,
        description="允许跨域的前端来源，逗号分隔；修改后需重启 API 服务",
    ),
)

LOG_LEVELS: frozenset[str] = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SPECS}

GROUP_LABELS: dict[str, str] = {
    "model": "模型服务",
    "limits": "运行限额",
    "security": "安全白名单",
}


def coerce(spec: SettingSpec, value: Any) -> Any:
    """按声明类型校验并归一化配置值，非法值抛 ValueError。"""
    if spec.value_type == "str":
        if not isinstance(value, str):
            raise ValueError(f"{spec.label} 必须是字符串")
        return value
    if spec.value_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{spec.label} 必须是整数")
        return value
    if spec.value_type == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{spec.label} 必须是布尔值")
        return value
    raise ValueError(f"未知的配置类型: {spec.value_type}")


def validate_constraints(spec: SettingSpec, value: Any) -> None:
    """业务约束校验，覆盖注册表里所有可写配置项。"""
    if spec.key == "limits.sessionTtlSeconds" and not (60 <= value <= 60 * 60 * 24 * 30):
        raise ValueError("会话有效期需在 60 秒到 30 天之间")
    if spec.key in {"security.targetAllowlist", "security.corsOrigins"}:
        items = [item.strip() for item in str(value).split(",") if item.strip()]
        if not items:
            raise ValueError("白名单不能为空")
    if spec.key == "limits.logLevel" and str(value).strip().upper() not in LOG_LEVELS:
        raise ValueError("日志级别需为 DEBUG/INFO/WARNING/ERROR/CRITICAL 之一")
    if spec.key == "llm.baseUrl":
        parsed = urlparse(str(value).strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("模型服务地址必须是合法的 http/https URL")
    if spec.key == "llm.model" and not str(value).strip():
        raise ValueError("模型名称不能为空")
