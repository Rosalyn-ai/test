from threading import Barrier
from types import SimpleNamespace

from app.execution import runner
from app.execution.assertions import evaluate_assertions
from app.modules.ai.mock_provider import MockGenerationProvider


def test_independent_reads_dispatch_five_at_a_time(monkeypatch) -> None:
    barrier = Barrier(5, timeout=5)

    def execute(_url, version, _sender):
        barrier.wait()
        return {"status": "passed", "ordinal": version.ordinal}

    monkeypatch.setattr(runner, "_render_version", lambda version, _variables: version)
    monkeypatch.setattr(runner, "_execute_with_retry", execute)
    versions = [
        SimpleNamespace(method="GET", dependencies=[], extract=[], ordinal=index)
        for index in range(1, 7)
    ]
    outcomes = runner._execute_read_batch("http://localhost", versions, 1, {}, lambda _: None)
    assert [outcome["ordinal"] for outcome in outcomes.values()] == [1, 2, 3, 4, 5]
    versions[1].method = "POST"
    assert runner._execute_read_batch("http://localhost", versions, 1, {}, lambda _: None) == {}


def test_missing_field_is_not_null() -> None:
    results = evaluate_assertions(
        [{"type": "jsonType", "path": "name", "expected": "string"}],
        status_code=200,
        body_text='{"id": "p-1"}',
    )
    assert results[0]["errorClass"] == "missing_field"
    null_result = evaluate_assertions(
        [{"type": "jsonType", "path": "name", "expected": "string"}],
        status_code=200,
        body_text='{"name": null}',
    )
    assert null_result[0]["errorClass"] == "null_value"


def test_equals_does_not_coerce_string_and_number() -> None:
    result = evaluate_assertions(
        [{"type": "equals", "path": "price", "expected": 1}],
        status_code=200,
        body_text='{"price": "1"}',
    )
    assert result[0]["passed"] is False
    assert result[0]["errorClass"] == "strict_mismatch"
    integer_ok = evaluate_assertions(
        [{"type": "equals", "path": "price", "expected": 1}],
        status_code=200,
        body_text='{"price": 1}',
    )
    assert integer_ok[0]["passed"] is True


def test_integer_and_number_are_distinct() -> None:
    result = evaluate_assertions(
        [{"type": "jsonType", "path": "price", "expected": "integer"}],
        status_code=200,
        body_text='{"price": 1.5}',
    )
    assert result[0]["errorClass"] == "type_mismatch"
    assert result[0]["actual"] == "number"


def test_number_accepts_integer() -> None:
    integer = evaluate_assertions(
        [{"type": "jsonType", "path": "price", "expected": "number"}],
        status_code=200,
        body_text='{"price": 100000}',
    )
    assert integer[0]["passed"] is True
    assert integer[0]["actual"] == "integer"
    decimal = evaluate_assertions(
        [{"type": "jsonType", "path": "price", "expected": "number"}],
        status_code=200,
        body_text='{"price": 12.5}',
    )
    assert decimal[0]["passed"] is True
    text = evaluate_assertions(
        [{"type": "jsonType", "path": "price", "expected": "number"}],
        status_code=200,
        body_text='{"price": "100000"}',
    )
    assert text[0]["passed"] is False
    assert text[0]["actual"] == "string"


def test_range_rejects_numeric_string() -> None:
    result = evaluate_assertions(
        [{"type": "range", "path": "price", "minimum": 0, "maximum": 10}],
        status_code=200,
        body_text='{"price": "5"}',
    )
    assert result[0]["errorClass"] == "type_mismatch"
    inside = evaluate_assertions(
        [{"type": "range", "path": "price", "minimum": 0, "maximum": 10}],
        status_code=200,
        body_text='{"price": 5}',
    )
    assert inside[0]["passed"] is True


def test_non_json_body() -> None:
    result = evaluate_assertions(
        [{"type": "jsonType", "path": "name", "expected": "string"}],
        status_code=200,
        body_text="not-json",
    )
    assert result[0]["errorClass"] == "non_json"


def test_mock_does_not_invent_401_without_contract() -> None:
    cases = MockGenerationProvider().generate(
        project_name="演示",
        contract={
            "method": "GET",
            "path": "/api/products",
            "requiresAuth": False,
            "responses": {"200": {"type": "object", "properties": {"items": {"type": "array"}}}},
        },
    )
    expected = [item.get("expected") for case in cases for item in case["assertions"]]
    assert 401 not in expected
    assert cases[0]["assertions"]
    assert cases[0]["origin"] == "mock"


def test_mock_adds_401_only_when_contract_declares_it() -> None:
    denied = MockGenerationProvider().generate(
        project_name="演示",
        contract={"method": "GET", "path": "/secure", "requiresAuth": True, "responses": {"200": {}, "401": {}}},
    )
    allowed = [item.get("expected") for case in denied for item in case["assertions"]]
    assert 401 in allowed
    silent = MockGenerationProvider().generate(
        project_name="演示",
        contract={"method": "GET", "path": "/secure", "requiresAuth": True, "responses": {"200": {}}},
    )
    silent_expected = [item.get("expected") for case in silent for item in case["assertions"]]
    assert 401 not in silent_expected
