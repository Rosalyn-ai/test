"""Give functional test preparation advice from detection metadata."""

import logging
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.modules.ai.llm_provider import LLMGenerationProvider, redact_secrets
from app.modules.system_settings.service import report_model_settings

logger = logging.getLogger(__name__)


def assess_detection(
    db: Session,
    detection: dict[str, Any],
    *,
    source: Literal["github", "site"],
    execution_base_url: str,
) -> dict[str, str]:
    settings = report_model_settings(db)
    key = settings.llm_api_key.strip()
    if not key:
        return {"status": "not_configured", "message": "在系统配置中填写模型 API 密钥后，重新检测即可生成建议。"}

    candidates = detection["specCandidates"]
    facts = {
        "source": source,
        "executionBaseUrlIsGitHub": urlsplit(execution_base_url).hostname == "github.com",
        "specCandidateCount": len(candidates),
        "parseableContractEndpointCounts": [item["endpointCount"] for item in candidates if item["parseOk"]],
    }
    if source == "github":
        facts.update(frameworks=detection["frameworks"], fileCount=detection["fileCount"])
    else:
        facts.update(pageStatus=detection["status"], redirectCount=len(detection["redirects"]))

    try:
        provider = LLMGenerationProvider(base_url=settings.llm_base_url, model=settings.llm_model, api_key=key)
        message = provider.assess_detection(facts)
        return {"status": "succeeded", "message": message, "model": settings.llm_model}
    except Exception as error:
        reason = redact_secrets(str(error), secret=key)
        logger.warning("Detection model request failed: %s", reason[:300])
        return {"status": "failed", "message": "模型调用失败。检测结果仍可查看，检查模型配置后可重新检测。"}
