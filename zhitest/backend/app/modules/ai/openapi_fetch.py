"""Fetch OpenAPI documents without executing repository or document content."""

import httpx

from app.core.errors import AppError
from app.execution.ssrf import pinned_request

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024


def fetch_openapi_document(raw_url: str) -> str:
    try:
        url = httpx.URL(raw_url.strip())
        if not url.host or url.scheme not in {"http", "https"} or url.userinfo or url.fragment:
            raise ValueError("invalid document URL")
    except (httpx.InvalidURL, ValueError) as exc:
        raise AppError(422, "VALIDATION_ERROR", "请输入有效的 HTTP 或 HTTPS 文档地址") from exc

    document = bytearray()
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=10) as client:
            request = pinned_request(client, "GET", str(url))
            response = client.send(request, stream=True, follow_redirects=False)
            try:
                response.raise_for_status()
                for chunk in response.iter_bytes(chunk_size=65536):
                    document.extend(chunk)
                    if len(document) > MAX_DOCUMENT_BYTES:
                        raise AppError(413, "DOCUMENT_TOO_LARGE", "OpenAPI 文档不能超过 2 MiB")
            finally:
                response.close()
        return document.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AppError(422, "VALIDATION_ERROR", "OpenAPI 文档必须使用 UTF-8 编码") from exc
    except httpx.HTTPError as exc:
        raise AppError(502, "UPSTREAM_ERROR", "读取 OpenAPI 文档失败，请检查地址并使用最终文件 URL") from exc
