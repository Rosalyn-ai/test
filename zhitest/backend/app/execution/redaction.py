"""Mask credentials in stored run evidence while preserving live assertion inputs."""

import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.modules.ai.llm_provider import redact_secrets

MASK = "***"
KEYS = {
    "authorization", "proxyauthorization", "cookie", "setcookie", "password",
    "passwd", "secret", "clientsecret", "apikey", "xapikey", "token",
    "accesstoken", "refreshtoken", "idtoken",
}


def _sensitive(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", name.lower())
    return normalized in KEYS or normalized.endswith(("token", "apikey", "sessionid", "secret"))


def _redact(value):
    if isinstance(value, dict):
        return {key: MASK if _sensitive(key) else _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return redact_secrets(value) if isinstance(value, str) else value


def _url(value: str) -> str:
    try:
        parts = urlsplit(value)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if any(_sensitive(key) for key, _ in query):
            value = urlunsplit(parts._replace(query=urlencode([
                (key, MASK if _sensitive(key) else item) for key, item in query
            ])))
    except ValueError:
        pass
    return redact_secrets(value)


def redact_record(outcome: dict, assertions: list[dict] | None = None) -> dict:
    record = _redact(outcome)
    request = record["request"]
    if isinstance(request.get("url"), str):
        request["url"] = _url(request["url"])
    for definition, assertion in zip(assertions or [], record.get("assertion_results", [])):
        path = str(definition.get("path") or "")
        header = str(definition.get("header") or "")
        if _sensitive(header) or any(_sensitive(part) for part in re.split(r"[.\[\]/]+", path)):
            for field in ("expected", "actual"):
                if field in assertion:
                    assertion[field] = MASK
        elif header.lower() == "location":
            for field in ("expected", "actual"):
                if isinstance(assertion.get(field), str):
                    assertion[field] = _url(assertion[field])
                elif isinstance(assertion.get(field), list):
                    assertion[field] = [_url(value) for value in assertion[field]]
    body = outcome.get("response_body")
    if isinstance(body, str) and body:
        try:
            parsed = json.loads(body)
        except ValueError:
            return record
        if isinstance(parsed, (dict, list)):
            masked = _redact(parsed)
            if masked != parsed:
                record["response_body"] = json.dumps(masked, ensure_ascii=False)[:20000]
    return record
