"""pytest 草稿基线校验器（US-07.2）。

提供三类静态拦截：语法错误、错误引用（含未声明模板变量）、空断言。

设计原则：
- 静态分析：全程使用 ``ast``，绝不 import / exec / eval 草稿代码，避免执行用户代码。
- 不静默丢弃：所有问题以 ``ValidationIssue`` 收集后返回，由调用方决定如何处理。
- 保守引用判定：只要名字在模块任意作用域被绑定（参数、赋值、import、函数/类定义等），
  即视为已定义，避免误伤跨函数引用；真正的拼写错误、漏 import 才会被拦截。
- 无外部依赖：只依赖 Python 标准库，可被 Worker、审核流、API 层安全复用。
"""

from __future__ import annotations

import ast
import builtins
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

CODE_SYNTAX_ERROR = "SYNTAX_ERROR"
CODE_UNDEFINED_NAME = "UNDEFINED_NAME"
CODE_UNDECLARED_VARIABLE = "UNDECLARED_VARIABLE"
CODE_MISSING_ASSERTION = "MISSING_ASSERTION"
CODE_EMPTY_ASSERTION = "EMPTY_ASSERTION"

_TEMPLATE_TOKEN = re.compile(r"\{\{([^{}]+)\}\}")
_BUILTIN_NAMES = frozenset(dir(builtins))


@dataclass(frozen=True)
class ValidationIssue:
    """单条校验问题。"""

    code: str
    message: str
    line: int | None = None
    column: int | None = None
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    """一次校验的完整结果。"""

    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        """没有 error 级问题即为通过（warning 不阻断）。"""
        return not any(issue.severity == "error" for issue in self.issues)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    def add(self, issue: ValidationIssue) -> None:
        self.issues.append(issue)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "issueCount": len(self.issues),
            "errorCount": len(self.errors),
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _collect_bound_names(tree: ast.AST) -> set[str]:
    """收集模块中出现的所有被绑定名字，作为引用检查的白名单。"""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound.add(alias.asname or alias.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
    return bound


def _check_references(
    tree: ast.AST,
    report: ValidationReport,
    allowed_names: set[str],
) -> None:
    """检查 Load 上下文中的未定义名字。"""
    bound = _collect_bound_names(tree) | _BUILTIN_NAMES | set(allowed_names)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
            continue
        if node.id in bound:
            continue
        report.add(
            ValidationIssue(
                code=CODE_UNDEFINED_NAME,
                message=f"未定义的引用「{node.id}」",
                line=node.lineno,
                column=node.col_offset,
            )
        )


def _check_template_variables(
    tree: ast.AST,
    report: ValidationReport,
    declared_variables: set[str],
) -> None:
    """检查字符串字面量中的 {{var}} 是否已在草稿中声明。"""
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        for match in _TEMPLATE_TOKEN.finditer(node.value):
            token = match.group(1).strip()
            if not token or token in declared_variables or token in seen:
                continue
            seen.add(token)
            report.add(
                ValidationIssue(
                    code=CODE_UNDECLARED_VARIABLE,
                    message=f"模板变量「{token}」未在草稿中声明",
                    line=getattr(node, "lineno", None),
                    column=getattr(node, "col_offset", None),
                )
            )


def _is_constant_assert(test: ast.expr) -> bool:
    """判断断言是否为恒真/恒假的空断言（不含任何被测表达式）。"""
    if isinstance(test, ast.Constant):
        return True
    # assert 1 == 1 / assert 2 > 1 这类常量比较同样没有验证价值
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Constant):
        if all(isinstance(c, ast.Constant) for c in test.comparators):
            return True
    return False


def _check_assertions(tree: ast.AST, report: ValidationReport) -> None:
    """检查断言数量与空断言。"""
    asserts = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    if not asserts:
        report.add(
            ValidationIssue(
                code=CODE_MISSING_ASSERTION,
                message="草稿未包含任何 assert 断言",
            )
        )
        return
    for node in asserts:
        if _is_constant_assert(node.test):
            report.add(
                ValidationIssue(
                    code=CODE_EMPTY_ASSERTION,
                    message="存在无实际验证内容的空断言（如 assert True / assert 1 == 1）",
                    line=node.lineno,
                    column=node.col_offset,
                )
            )


def validate_pytest_draft(
    code: str,
    *,
    declared_variables: Iterable[str] = (),
    allowed_names: Iterable[str] = (),
) -> ValidationReport:
    """校验一段 pytest 草稿代码，返回结构化报告。

    参数：
        code: 待校验的 Python 源码字符串。草稿为空视为缺少断言。
        declared_variables: 草稿中合法可用的 ``{{var}}`` 变量名集合。
        allowed_names: 额外允许的名字白名单（如宿主注入的 fixture 名）。

    注意：本函数只做静态分析，不会执行 ``code``。语法错误时提前返回，
    因为语法树不可用时无法继续做引用/断言分析。
    """
    report = ValidationReport()
    if not code or not code.strip():
        report.add(
            ValidationIssue(
                code=CODE_MISSING_ASSERTION,
                message="草稿为空，未包含任何 assert 断言",
            )
        )
        return report

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        report.add(
            ValidationIssue(
                code=CODE_SYNTAX_ERROR,
                message=f"语法错误：{exc.msg}",
                line=exc.lineno,
                column=exc.offset,
            )
        )
        return report

    _check_references(tree, report, set(allowed_names))
    _check_template_variables(tree, report, set(declared_variables))
    _check_assertions(tree, report)
    return report


def assert_pytest_draft_valid(code: str, **kwargs: Any) -> None:
    """供审核流调用的断言式接口：校验不通过时抛 ValueError。

    与现有 ``validate_generated_case`` 的错误处理风格保持一致，
    便于在 submit_review / approve_version 之前复用同一套基线校验。
    """
    report = validate_pytest_draft(code, **kwargs)
    if not report.valid:
        detail = "；".join(
            f"第 {issue.line} 行：{issue.message}" if issue.line else issue.message
            for issue in report.errors
        )
        raise ValueError(f"pytest 草稿基线校验未通过：{detail}")


def baseline_gate(report: ValidationReport) -> dict[str, Any]:
    """US-07.2 审核门禁：把校验报告转换成审核流可消费的放行决策。

    不通过时 ``allowed=False``，审核流应拒绝把草稿推进到 ``pending_review``
    或 ``confirmed``；通过时 ``allowed=True``。本质是让"有问题的用例被拦截"
    成为审核前的强制关卡，而不是审核人凭肉眼判断。

    返回值包含机器可读的问题编码列表，便于前端逐条展示与留痕。
    """
    allowed = report.valid
    return {
        "allowed": allowed,
        "decision": "pass" if allowed else "block",
        "reason": "" if allowed else "基线校验未通过，禁止进入审核或执行",
        "codes": sorted({issue.code for issue in report.errors}),
        "report": report.to_dict(),
    }
