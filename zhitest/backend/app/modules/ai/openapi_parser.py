"""OpenAPI 3.x 与 Swagger 2.0 解析。不支持的 $ref 会记入错误，不静默丢弃。"""

from __future__ import annotations

import json
from typing import Any

import yaml

_METHODS = ("get", "post", "put", "patch", "delete")


def parse_openapi_document(raw: str, *, include_empty_errors: bool = False) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise ValueError("文档为空")
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        try:
            document = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"既不是 JSON 也不是 YAML: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("OpenAPI 文档必须是对象")
    version = str(document.get("openapi") or "")
    if not version.startswith("3."):
        swagger = str(document.get("swagger") or "")
        if not swagger.startswith("2."):
            raise ValueError("只支持 OpenAPI 3.x 或 Swagger 2.0，当前缺少 openapi/swagger 版本声明")
        document = _normalize_swagger2(document)
        version = swagger
    paths = document.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise ValueError("文档没有 paths")
    endpoints: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    for path, item in paths.items():
        if not isinstance(item, dict):
            errors.append({"loc": f"paths.{path}", "msg": "路径定义不是对象"})
            continue
        for unsupported in ("head", "options", "trace"):
            if unsupported in item:
                errors.append({
                    "loc": f"paths.{path}.{unsupported}",
                    "msg": f"暂不支持 {unsupported.upper()} 方法，请移除该操作后再导入",
                })
        for method in _METHODS:
            operation = item.get(method)
            if operation is None:
                continue
            if not isinstance(operation, dict):
                errors.append({"loc": f"paths.{path}.{method}", "msg": "操作定义不是对象"})
                continue
            try:
                endpoints.append(_operation(document, str(path), method.upper(), item, operation, warnings))
            except ValueError as exc:
                errors.append({"loc": f"paths.{path}.{method}", "msg": str(exc)})
    if len(endpoints) > 300:
        raise ValueError("单次最多导入 300 个接口")
    if not endpoints and not (include_empty_errors and errors):
        raise ValueError("没有解析出可导入的接口")
    return {"openapi": version, "endpoints": endpoints, "errors": errors, "warnings": warnings}


def _normalize_swagger2(document: dict[str, Any]) -> dict[str, Any]:
    """把 Swagger 2.0 文档整理成解析器认识的形状：basePath 并入路径，
    in: body 参数转 requestBody，响应 schema 包进 content，并就地解析引用。"""

    base = str(document.get("basePath") or "").rstrip("/")
    paths = document.get("paths")
    if not isinstance(paths, dict):
        document["paths"] = {}
        return document
    normalized: dict[str, Any] = {}
    for path, item in paths.items():
        text = str(path)
        if base and not text.startswith(base + "/") and text != base:
            key = base + text
        else:
            key = text
        if isinstance(item, dict):
            for operation in item.values():
                if not isinstance(operation, dict):
                    continue
                _convert_v2_parameters(document, operation)
                _convert_v2_responses(document, operation)
        normalized[key] = item
    document["paths"] = normalized
    return document


def _convert_v2_parameters(document: dict[str, Any], operation: dict[str, Any]) -> None:
    parameters = operation.get("parameters")
    if not isinstance(parameters, list):
        return
    body_schema = None
    kept: list[Any] = []
    for raw in parameters:
        parameter = raw
        if isinstance(raw, dict) and "$ref" in raw:
            parameter = _resolve(document, str(raw["$ref"]), "parameter")
        if not isinstance(parameter, dict):
            kept.append(raw)
            continue
        if parameter.get("in") == "body":
            if body_schema is None and parameter.get("schema") is not None:
                body_schema = parameter["schema"]
            continue
        # 2.0 的 type/items 直接写在参数上，3.x 收在 schema 里。复制后改写，避免动到共享的全局参数对象。
        if "schema" not in parameter and parameter.get("type") is not None:
            parameter = dict(parameter)
            schema: dict[str, Any] = {"type": parameter.pop("type")}
            if isinstance(parameter.get("items"), dict):
                schema["items"] = parameter.pop("items")
            parameter["schema"] = schema
        kept.append(parameter)
    if body_schema is not None:
        operation["requestBody"] = {"content": {"application/json": {"schema": body_schema}}}
    operation["parameters"] = kept


def _convert_v2_responses(document: dict[str, Any], operation: dict[str, Any]) -> None:
    responses = operation.get("responses")
    if not isinstance(responses, dict):
        return
    for status, payload in responses.items():
        if isinstance(payload, dict) and "$ref" in payload:
            payload = _resolve(document, str(payload["$ref"]), f"response {status}")
            responses[status] = payload
        if isinstance(payload, dict) and "content" not in payload and payload.get("schema") is not None:
            payload["content"] = {"application/json": {"schema": payload["schema"]}}


def _operation(
    document: dict[str, Any],
    path: str,
    method: str,
    path_item: dict[str, Any],
    operation: dict[str, Any],
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    parameters = list(path_item.get("parameters") or []) + list(operation.get("parameters") or [])
    query: list[dict[str, Any]] = []
    path_params: list[dict[str, Any]] = []
    path_index: dict[str, int] = {}
    for parameter in parameters:
        if isinstance(parameter, dict) and "$ref" in parameter:
            parameter = _resolve(document, str(parameter["$ref"]), f"{method} {path} parameter")
        if not isinstance(parameter, dict):
            raise ValueError("参数不是对象")
        location = parameter.get("in")
        schema = _schema(document, parameter.get("schema") or {"type": "string"}, f"{method} {path}")
        field = {
            "name": parameter.get("name"),
            "type": schema.get("type") or "string",
            "required": bool(parameter.get("required")),
        }
        if location == "query":
            field.update({
                key: schema[key] for key in ("enum", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "default")
                if key in schema
            })
            query.append(field)
        elif location == "path":
            name = str(parameter.get("name") or "")
            field["required"] = True
            example, generated = _path_example(parameter, schema)
            field["example"] = example
            field["exampleGenerated"] = generated
            if name in path_index:
                path_params[path_index[name]] = field
            else:
                path_index[name] = len(path_params)
                path_params.append(field)
    for field in path_params:
        if not field.get("exampleGenerated"):
            field.pop("exampleGenerated", None)
            continue
        warnings.append(
            {
                "loc": f"{method} {path} path.{field.get('name')}",
                "msg": (
                    f"路径参数 {field.get('name')} 没有 example，"
                    f"已按类型 {field.get('type')} 使用默认值 {field.get('example')!r}"
                ),
            }
        )
    body = None
    request_body = operation.get("requestBody")
    if isinstance(request_body, dict):
        if "$ref" in request_body:
            request_body = _resolve(document, str(request_body["$ref"]), f"{method} {path} requestBody")
        content = request_body.get("content") or {}
        json_body = content.get("application/json") if isinstance(content, dict) else None
        if content and not isinstance(json_body, dict):
            media = ", ".join(map(str, content)) if isinstance(content, dict) else "未知"
            raise ValueError(f"请求体类型 {media} 暂不支持，仅支持 application/json")
        if isinstance(json_body, dict):
            body = _schema(document, json_body.get("schema") or {}, f"{method} {path} requestBody")
    responses: dict[str, Any] = {}
    response_headers: dict[str, dict[str, Any]] = {}
    raw_responses = operation.get("responses") or {}
    if isinstance(raw_responses, dict):
        for status, payload in raw_responses.items():
            if isinstance(payload, dict) and "$ref" in payload:
                payload = _resolve(document, str(payload["$ref"]), f"{method} {path} response")
            schema = {}
            if isinstance(payload, dict):
                content = payload.get("content") or {}
                json_body = content.get("application/json") if isinstance(content, dict) else None
                if isinstance(json_body, dict) and json_body.get("schema") is not None:
                    schema = _schema(document, json_body.get("schema"), f"{method} {path} {status}")
                headers = payload.get("headers")
                names = sorted({str(name).lower() for name in headers}) if isinstance(headers, dict) else []
                required_names = []
                if isinstance(headers, dict):
                    for name, definition in headers.items():
                        if isinstance(definition, dict) and "$ref" in definition:
                            definition = _resolve(document, str(definition["$ref"]), f"{method} {path} response header")
                        if isinstance(definition, dict) and definition.get("required") is True:
                            required_names.append(str(name).lower())
                media = sorted(str(name) for name in content) if isinstance(content, dict) else []
                if names or media:
                    response_headers[str(status)] = {"names": names, "requiredNames": sorted(set(required_names)), "mediaTypes": media}
            responses[str(status)] = schema or {"description": "已声明"}
    return {
        "method": method,
        "path": path,
        "summary": str(operation.get("summary") or operation.get("operationId") or path),
        "requiresAuth": False,
        "query": query,
        "pathParams": path_params,
        "body": body,
        "responses": responses,
        **({"responseHeaders": response_headers} if response_headers else {}),
    }


def typed_example(kind: str) -> Any:
    if kind == "integer":
        return 1
    if kind == "number":
        return 1
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    return "example"


def _path_example(parameter: dict[str, Any], schema: dict[str, Any]) -> tuple[Any, bool]:
    if parameter.get("example") is not None:
        return parameter["example"], False
    if schema.get("example") is not None:
        return schema["example"], False
    return typed_example(str(schema.get("type") or "string")), True


def _schema(document: dict[str, Any], schema: Any, loc: str, seen: set[str] | None = None) -> dict[str, Any]:
    seen = set(seen) if seen else set()
    if not isinstance(schema, dict):
        raise ValueError(f"{loc} 的 schema 不是对象")
    if "$ref" in schema:
        ref = str(schema["$ref"])
        if ref in seen:
            raise ValueError(f"{loc} 存在循环引用: {ref}")
        seen.add(ref)
        schema = _resolve(document, ref, loc)
    properties = {}
    raw_properties = schema.get("properties") or {}
    if isinstance(raw_properties, dict):
        for name, value in raw_properties.items():
            # 每个属性传入 seen 的副本：兄弟属性引用同一 schema 不是循环，
            # 只有沿引用链回到已展开的 schema 才判定为循环引用。
            properties[name] = _schema(document, value, f"{loc}.{name}", set(seen))
    result: dict[str, Any] = {"type": schema.get("type") or ("object" if properties else "string")}
    if properties:
        result["properties"] = properties
    if schema.get("required"):
        result["required"] = list(schema["required"])
    for key in ("minimum", "maximum", "minLength", "maxLength", "example", "enum", "default", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema:
            result[key] = schema[key]
    return result


def _resolve(document: dict[str, Any], ref: str, loc: str, seen: set[str] | None = None) -> dict[str, Any]:
    seen = set(seen) if seen else set()
    if ref in seen:
        raise ValueError(f"{loc} 存在循环引用: {ref}")
    seen.add(ref)
    if not ref.startswith("#/"):
        raise ValueError(f"{loc} 使用了无法解析的引用 {ref}")
    current: Any = document
    for part in ref[2:].split("/"):
        if not isinstance(current, dict) or part not in current:
            raise ValueError(f"{loc} 引用不存在: {ref}")
        current = current[part]
    if not isinstance(current, dict):
        raise ValueError(f"{loc} 引用 {ref} 不是对象")
    if "$ref" in current:
        return _resolve(document, str(current["$ref"]), loc, seen)
    return current
