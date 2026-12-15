import json
from types import SimpleNamespace

import pytest

from app.execution.assertions import evaluate_assertions
from app.execution.redaction import redact_record
from app.modules.ai.mock_provider import MockGenerationProvider
from app.modules.ai.openapi_parser import parse_openapi_document
from app.modules.testing.pytest_generator import generate_pytest_draft
from app.modules.testing.service import partition_generated_cases


def test_header_checks_work_without_json_and_compare_repeated_values():
    results = evaluate_assertions(
        [
            {"type": "headerExists", "header": "X-Empty"},
            {"type": "headerEquals", "header": "Content-Type", "expected": "application/pdf"},
            {"type": "headerContains", "header": "X-Example", "expected": "bar"},
            {"type": "headerExists", "header": "X-Missing"},
        ],
        status_code=200,
        body_text="",
        response_headers=[("x-empty", ""), ("content-type", "text/html"), ("X-Example", "foo"), ("x-example", "foobar")],
    )
    assert [result["passed"] for result in results] == [True, False, True, False]
    assert results[1]["actual"] == ["text/html"]
    assert results[2]["actual"] == ["foo", "foobar"]
    assert results[3]["errorClass"] == "missing_header"


def test_sensitive_header_values_are_hidden_in_saved_evidence():
    assertion = {"type": "headerContains", "header": "Set-Cookie", "expected": "sample-secret"}
    results = evaluate_assertions(
        [assertion], status_code=200, body_text="", response_headers=[("set-cookie", "session=sample-secret")],
    )
    assert results[0]["passed"]
    saved = redact_record({"request": {}, "assertion_results": results}, [assertion])
    assert saved["assertion_results"][0]["actual"] == saved["assertion_results"][0]["expected"] == "***"


def test_binary_contract_generates_header_checks_and_pytest_draft():
    document = {"openapi": "3.0.3", "paths": {"/export": {"get": {"responses": {"200": {
        "description": "PDF", "content": {"application/pdf": {}},
        "headers": {
            "Content-Disposition": {"required": True, "schema": {"type": "string"}},
            "X-Optional": {"schema": {"type": "string"}},
        },
    }}}}}}
    contract = parse_openapi_document(json.dumps(document))["endpoints"][0]
    draft, = MockGenerationProvider().generate(project_name="reports", contract=contract)
    accepted, errors = partition_generated_cases([draft], contract)
    assert not errors
    assert accepted[0]["assertions"] == [
        {"type": "statusCode", "expected": 200},
        {"type": "headerExists", "header": "content-disposition"},
        {"type": "headerContains", "header": "content-type", "expected": "application/pdf"},
    ]
    source, _ = generate_pytest_draft(SimpleNamespace(assertions=accepted[0]["assertions"]))
    assert "content-disposition" in source and "getlist('content-type')" in source
    compile(source, "<pytest draft>", "exec")


@pytest.mark.parametrize("assertion", [
    {"type": "headerExists", "header": "invalid header"},
    {"type": "headerEquals", "header": "Content-Type", "expected": False},
])
def test_invalid_generated_header_checks_are_rejected(assertion):
    accepted, errors = partition_generated_cases(
        [{"name": "测试", "method": "GET", "relativePath": "/export", "assertions": [assertion]}],
        {"method": "GET", "path": "/export"},
    )
    assert accepted == [] and len(errors) == 1
