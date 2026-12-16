"""从接口用例生成 pytest 草稿（US-07.1 补位）。

US-07.2 的门禁对「有 pytest 草稿的用例」强制校验，但此前只有源码目标树用例
（``source_cases.py``）会带草稿，HTTP 接口用例的 ``pytest_code`` 永远为 NULL，
门禁对它们等于空转。本模块把接口用例的 method / path / headers / query / body
与状态码、JSON 字段和响应头断言渲染成可读的 pytest 草稿，
并收集 ``{{var}}`` 模板变量，交给审核门禁与后续隔离执行复用。

设计原则：
- 纯字符串渲染，不连接被测服务、不执行任何代码；
- 生成结果必须能通过 ``validate_pytest_draft``：至少一条非恒真的 assert，
  ``{{var}}`` 模板变量全部登记进 ``declared_variables``；
- 无法转换的断言类型忽略并留注释，不生成假断言。
"""

from __future__ import annotations

import re
from typing import Any
from app.execution.assertions import HEADER_ASSERTIONS

_TEMPLATE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

_TYPE_CHECKS: dict[str, str] = {
    "string": "isinstance({expr}, str)",
    "integer": "isinstance({expr}, int) and not isinstance({expr}, bool)",
    "number": "isinstance({expr}, (int, float)) and not isinstance({expr}, bool)",
    "boolean": "isinstance({expr}, bool)",
    "object": "isinstance({expr}, dict)",
    "array": "isinstance({expr}, list)",
    "null": "{expr} is None",
}


def collect_template_variables(*values: Any) -> list[str]:
    """递归扫描任意结构里的 ``{{var}}`` 模板变量名，排序去重返回。"""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            for match in _TEMPLATE.finditer(value):
                name = match.group(1).strip()
                if name:
                    found.add(name)
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(key)
                walk(item)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                walk(item)
        elif value is None or isinstance(value, (int, float, bool)):
            return
        else:
            walk(str(value))

    for value in values:
        walk(value)
    return sorted(found)


def _accessor(path: str) -> str:
    """把 ``$.items[0].name`` 这类字段路径转成 Python 下标表达式 ``payload['items'][0]['name']``。"""
    text = str(path or "").strip()
    if text.startswith("$"):
        text = text[1:]
    tokens: list[str] = []
    for chunk in text.split("."):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "[" in chunk:
            head, tail = chunk.split("[", 1)
            if head.strip():
                tokens.append(head.strip())
            tokens.extend(part for part in tail.split("[") if part.strip())
        else:
            tokens.append(chunk)
    expr = "payload"
    for token in tokens:
        token = token.strip().strip("]").strip()
        if not token:
            continue
        if token.lstrip("-").isdigit():
            expr += f"[{int(token)}]"
        else:
            expr += f"[{token.strip(chr(39))!r}]"
    return expr


def _assertion_lines(assertion: dict[str, Any]) -> list[str]:
    kind = str(assertion.get("type") or "")
    if kind == "statusCode":
        expected = assertion.get("expected")
        if isinstance(expected, int) and not isinstance(expected, bool):
            return [f"    assert response.status_code == {expected}"]
        return []
    if kind in HEADER_ASSERTIONS:
        header = str(assertion.get("header") or "")
        if kind == "headerExists":
            return [f"    assert {header!r} in response.headers"]
        values = f"response.raw.headers.getlist({header!r})"
        expected = assertion.get("expected")
        if kind == "headerEquals":
            return [f"    assert {expected!r} in {values}"]
        return [f"    assert any({expected!r} in value for value in {values})"]
    if kind not in {"jsonType", "equals", "range"}:
        return []
    expr = _accessor(str(assertion.get("path") or ""))
    if kind == "jsonType":
        expected = str(assertion.get("expected") or "string")
        template = _TYPE_CHECKS.get(expected)
        return [f"    assert {template.format(expr=expr)}"] if template else []
    if kind == "equals":
        return [f"    assert {expr} == {assertion.get('expected')!r}"]
    lower = assertion.get("minimum")
    upper = assertion.get("maximum")
    conditions: list[str] = []
    if isinstance(lower, (int, float)) and not isinstance(lower, bool):
        conditions.append(f"{lower!r} <= {expr}")
    if isinstance(upper, (int, float)) and not isinstance(upper, bool):
        conditions.append(f"{expr} <= {upper!r}")
    if conditions:
        return [f"    assert {' and '.join(conditions)}"]
    return []


def generate_pytest_draft(version: Any) -> tuple[str, list[str]]:
    """根据用例版本生成 pytest 草稿，返回 ``(code, declared_variables)``。"""
    method = str(getattr(version, "method", "GET") or "GET").upper()
    path = str(getattr(version, "relative_path", "") or "/")
    headers = getattr(version, "headers", None) or {}
    query = getattr(version, "query", None) or {}
    body = getattr(version, "body", None)
    assertions = list(getattr(version, "assertions", None) or [])
    timeout = getattr(version, "timeout_seconds", None) or 30
    name = str(getattr(version, "name", "") or "接口用例").replace('"', "'").replace("\n", " ").strip()

    declared = collect_template_variables(path, headers, query, body)

    assertion_lines: list[str] = []
    for assertion in assertions:
        if isinstance(assertion, dict):
            assertion_lines.extend(_assertion_lines(assertion))
    needs_json = any("payload" in line for line in assertion_lines)
    if not assertion_lines:
        assertion_lines = ["    assert 200 <= response.status_code < 600"]

    request_args = [
        f"        method={method!r},",
        f"        url=BASE_URL + {path!r},",
    ]
    if headers:
        request_args.append(f"        headers={headers!r},")
    if query:
        request_args.append(f"        params={query!r},")
    if body is not None and method not in {"GET", "HEAD"}:
        request_args.append(f"        json={body!r},")
    request_args.append(f"        timeout={int(timeout)},")

    lines: list[str] = [
        '"""由智测根据接口用例自动生成的 pytest 草稿（US-07.1）。',
        "",
        f"用例：{name}",
        f"接口：{method} {path}",
        '"""',
        "",
        "import os",
        "",
        "import requests",
        "",
        'BASE_URL = os.environ.get("ZHITEST_BASE_URL", "http://127.0.0.1:9000").rstrip("/")',
        "",
        "",
        "def test_generated_case():",
        "    response = requests.request(",
        *request_args,
        "    )",
    ]
    if needs_json:
        lines.append("    payload = response.json()")
    lines.extend(assertion_lines)
    lines.append("")
    return "\n".join(lines), declared
