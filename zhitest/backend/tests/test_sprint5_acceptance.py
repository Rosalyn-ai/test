"""Sprint 5 验收补测。只用本地样本，不访问外部服务。"""

from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.execution.runner import _execute_with_retry
from app.execution.variables import extract_values, order_versions, substitute
from app.modules.testing.service import pass_rate


def test_variable_handoff():
    values = extract_values([{"name": "itemId", "path": "id"}], '{"id": 42}')
    assert substitute("/items/{{itemId}}", values) == "/items/42"


@pytest.mark.parametrize("deps", [["missing"], ["self"]])
def test_invalid_dependencies(deps):
    with pytest.raises(AppError) as error:
        order_versions([SimpleNamespace(case_id="self", dependencies=deps)])
    assert error.value.code == "DEPENDENCY_INVALID"


@pytest.mark.parametrize(("method", "expected"), [("GET", 2), ("POST", 1)])
def test_timeout_attempts(method, expected):
    calls = []

    def timeout(request):
        calls.append(request["method"])
        return None, "", "timeout", "mock"

    case = SimpleNamespace(method=method, relative_path="/sample", path_params={}, query={},
                           headers={}, body=None, timeout_seconds=1, assertions=[])
    outcome = _execute_with_retry("http://127.0.0.1", case, timeout)
    assert calls == [method] * expected
    assert outcome["status"] == "execution_error"
    assert outcome["attempt_count"] == expected


def test_pass_rate_denominator():
    assert pass_rate(0, 0)[0] is None
    assert pass_rate(1, 3) == (0.25, "25%")
