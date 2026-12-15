"""US-07.2 pytest 草稿基线校验单元测试。

覆盖三类拦截：语法错误、错误引用（含未声明模板变量）、空断言，
以及合法草稿通过、审核流复用接口 ``assert_pytest_draft_valid``。
本文件不依赖数据库，可在无 Postgres 的环境单独运行。
"""

from __future__ import annotations

import pytest

from app.modules.testing.pytest_validator import (
    CODE_EMPTY_ASSERTION,
    CODE_MISSING_ASSERTION,
    CODE_SYNTAX_ERROR,
    CODE_UNDECLARED_VARIABLE,
    CODE_UNDEFINED_NAME,
    assert_pytest_draft_valid,
    baseline_gate,
    validate_pytest_draft,
)

VALID_DRAFT = """
def test_discount():
    price = 100
    rate = 0.8
    result = price * rate
    assert result == 80
"""


def _codes(report) -> set[str]:
    return {issue.code for issue in report.issues}


def test_valid_draft_passes() -> None:
    report = validate_pytest_draft(VALID_DRAFT)
    assert report.valid
    assert report.issues == []


def test_syntax_error_is_blocked() -> None:
    report = validate_pytest_draft("def test_broken(:\n    assert True")
    assert not report.valid
    assert CODE_SYNTAX_ERROR in _codes(report)
    issue = report.errors[0]
    assert issue.line is not None
    assert "语法错误" in issue.message


def test_undefined_name_is_blocked() -> None:
    draft = """
def test_reference():
    value = missing_helper(1)
    assert value == 1
"""
    report = validate_pytest_draft(draft)
    assert not report.valid
    assert CODE_UNDEFINED_NAME in _codes(report)
    assert any("missing_helper" in i.message for i in report.errors)


def test_allowed_names_whitelist() -> None:
    draft = """
def test_injected(client):
    response = client.get("/health")
    assert response.status_code == 200
"""
    # client 是函数参数，本身应被识别；allowed_names 演示宿主注入白名单
    report = validate_pytest_draft(draft, allowed_names=["client"])
    assert report.valid


def test_undefined_name_without_param_is_blocked() -> None:
    draft = """
def test_injected():
    response = client.get("/health")
    assert response.status_code == 200
"""
    report = validate_pytest_draft(draft)
    assert CODE_UNDEFINED_NAME in _codes(report)


def test_undeclared_template_variable_is_blocked() -> None:
    draft = """
def test_param():
    url = "/items/{{itemId}}"
    assert "itemId" in url
"""
    report = validate_pytest_draft(draft)
    assert CODE_UNDECLARED_VARIABLE in _codes(report)
    assert any("itemId" in i.message for i in report.errors)


def test_declared_template_variable_passes() -> None:
    draft = """
def test_param():
    url = "/items/{{itemId}}"
    assert "itemId" in url
"""
    report = validate_pytest_draft(draft, declared_variables=["itemId"])
    assert CODE_UNDECLARED_VARIABLE not in _codes(report)


def test_missing_assertion_is_blocked() -> None:
    draft = """
def test_no_assert():
    price = 100
    result = price * 0.8
"""
    report = validate_pytest_draft(draft)
    assert CODE_MISSING_ASSERTION in _codes(report)


def test_empty_draft_is_blocked() -> None:
    report = validate_pytest_draft("   \n  ")
    assert CODE_MISSING_ASSERTION in _codes(report)


@pytest.mark.parametrize(
    "assert_line",
    [
        "assert True",
        "assert 1",
        "assert 1 == 1",
    ],
)
def test_empty_assertion_is_blocked(assert_line: str) -> None:
    draft = f"""
def test_empty():
    value = 1
    {assert_line}
"""
    report = validate_pytest_draft(draft)
    assert CODE_EMPTY_ASSERTION in _codes(report)


def test_multiple_issues_collected() -> None:
    """不静默丢弃：多个问题应同时出现在报告中。"""
    draft = """
def test_multi():
    assert True
    url = "/x/{{token}}"
    assert undefined_fn() == 1
"""
    report = validate_pytest_draft(draft)
    codes = _codes(report)
    assert CODE_EMPTY_ASSERTION in codes
    assert CODE_UNDECLARED_VARIABLE in codes
    assert CODE_UNDEFINED_NAME in codes
    assert report.to_dict()["valid"] is False


def test_assert_pytest_draft_valid_raises() -> None:
    with pytest.raises(ValueError, match="基线校验未通过"):
        assert_pytest_draft_valid("def test_x():\n    assert True")


def test_assert_pytest_draft_valid_passes() -> None:
    assert_pytest_draft_valid(VALID_DRAFT) is None


def test_baseline_gate_blocks_bad_draft() -> None:
    """审核门禁：有问题的草稿必须被拦截，禁止进入审核。"""
    report = validate_pytest_draft("def test_x():\n    assert True")
    decision = baseline_gate(report)
    assert decision["allowed"] is False
    assert decision["decision"] == "block"
    assert CODE_EMPTY_ASSERTION in decision["codes"]
    assert decision["reason"]


def test_baseline_gate_passes_valid_draft() -> None:
    report = validate_pytest_draft(VALID_DRAFT)
    decision = baseline_gate(report)
    assert decision["allowed"] is True
    assert decision["decision"] == "pass"
    assert decision["codes"] == []
    assert decision["reason"] == ""
