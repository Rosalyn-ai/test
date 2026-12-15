import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import client_ip, get_current_user, get_db
from app.core.config import Settings, get_settings
from app.core.responses import success
from app.models.user import User
from app.modules.testing.pytest_validator import baseline_gate, validate_pytest_draft
from app.modules.testing.service import (
    approve_version,
    cancel_run,
    create_generation_task,
    create_run,
    edit_version,
    endpoint_payload,
    evaluate_pytest_baseline,
    generate_pytest_draft_for_version,
    generation_payload,
    get_generation_task,
    get_run,
    get_version_for_user,
    list_cases,
    list_endpoints,
    list_reports,
    list_runs,
    load_demo_contract,
    reject_version,
    report_for_run,
    report_payload,
    regenerate_report_analysis,
    run_payload,
    submit_review,
    version_payload,
)

router = APIRouter()


class RejectBody(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class GenerationBody(BaseModel):
    detectionGuidance: str | None = Field(default=None, max_length=3000)


class PytestValidateBody(BaseModel):
    code: str = Field(default="", max_length=100000)
    declaredVariables: list[str] = Field(default_factory=list)
    allowedNames: list[str] = Field(default_factory=list)


class ReviewBody(BaseModel):
    """US-07.2：提交/通过审核时携带 pytest 草稿，服务端强制跑基线门禁。

    不传 ``pytestCode`` 时保持原有审核行为，避免误伤存量 HTTP 接口用例
    （Sprint4 的 pytest 草稿生成与持久化由 US-07.1 负责，尚未落库）。
    """

    pytestCode: str | None = Field(default=None, max_length=100000)
    declaredVariables: list[str] = Field(default_factory=list)


class EditBody(BaseModel):
    """编辑用例版本的请求体。

    未提供（None）的字段沿用当前版本取值。name/description/scenario/basis 属于
    非可执行内容，仅修改它们时原地更新；method/relativePath/headers/query/
    pathParams/body/timeout/assertions/extract/dependencies 属于可执行内容，
    任一变化时新增版本。body 传 null 按未提供处理，需要清空请求体请传空对象。
    """

    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    scenario: str | None = Field(default=None, max_length=64)
    basis: str | None = None
    method: str | None = Field(default=None, max_length=16)
    relative_path: str | None = Field(default=None, alias="relativePath", max_length=300)
    headers: dict[str, Any] | None = None
    query: dict[str, Any] | None = None
    path_params: dict[str, Any] | None = Field(default=None, alias="pathParams")
    body: Any | None = None
    timeout_seconds: int | None = Field(default=None, alias="timeout")
    assertions: list[dict] | None = None
    extract: list[dict] | None = None
    dependencies: list[uuid.UUID] | None = Field(default=None, max_length=300)
    # US-07.2：修改时可直接替换 pytest 草稿，新版本继承未改动的部分，
    # 并回到待审核状态受同一套基线门禁约束。
    pytestCode: str | None = Field(default=None, max_length=100000)
    declaredVariables: list[str] | None = None

    model_config = {"populate_by_name": True}


class RunBody(BaseModel):
    confirm_writes: bool = Field(default=False, alias="confirmWrites")
    # US-08.3：单次执行可覆盖覆盖率采集地址（不传则用环境配置）。
    coverage_endpoint: str | None = Field(default=None, alias="coverageEndpoint", max_length=500)

    model_config = {"populate_by_name": True}


@router.post("/projects/{project_id}/contract/demo")
def demo_contract(
    project_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    rows = load_demo_contract(db, user, project_id, client_ip(request, settings))
    return success({"items": [endpoint_payload(item) for item in rows]}, "已载入作者编写的演示契约")


@router.get("/projects/{project_id}/endpoints")
def endpoints(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    rows = list_endpoints(db, user, project_id)
    return success({"items": [endpoint_payload(item) for item in rows]})


@router.post("/projects/{project_id}/generation-tasks", status_code=202)
def generate(
    project_id: uuid.UUID,
    request: Request,
    body: GenerationBody | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    task = create_generation_task(
        db, user, project_id, client_ip(request, settings),
        detection_guidance=body.detectionGuidance if body else None,
    )
    return success(generation_payload(db, task), "生成任务已入队")


@router.get("/generation-tasks/{task_id}")
def generation_detail(
    task_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    task = get_generation_task(db, user, task_id)
    return success(generation_payload(db, task))


@router.get("/projects/{project_id}/cases")
def cases(
    project_id: uuid.UUID,
    review_status: str | None = Query(default=None, alias="reviewStatus"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success({"items": list_cases(db, user, project_id, review_status)})


@router.post("/pytest/validate")
def validate_pytest(body: PytestValidateBody) -> dict[str, object]:
    """US-07.2：对 pytest 草稿做基线校验，返回结构化问题报告（结果上报）。

    纯静态校验，不执行草稿代码，也不需要登录态，便于生成侧在提交审核前调用。
    """
    report = validate_pytest_draft(
        body.code,
        declared_variables=body.declaredVariables,
        allowed_names=body.allowedNames,
    )
    return success(report.to_dict())


@router.post("/pytest/baseline-gate")
def pytest_baseline_gate(
    body: PytestValidateBody,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """US-07.2 审核门禁：校验草稿并返回放行/拦截决策，同时写审计留痕。

    审核流应在 decision=pass 时才允许用例进入 pending_review / confirmed，
    实现"有问题的用例被拦截，修改后需重新审核"。
    """
    decision = evaluate_pytest_baseline(
        db,
        user,
        body.code,
        client_ip(request, settings),
        declared_variables=body.declaredVariables,
    )
    return success(decision)


@router.get("/case-versions/{version_id}")
def case_detail(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    version = get_version_for_user(db, user, version_id)
    return success(version_payload(db, version))


@router.post("/case-versions/{version_id}/submit")
def submit(
    version_id: uuid.UUID,
    request: Request,
    body: ReviewBody | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    version = submit_review(
        db,
        user,
        version_id,
        client_ip(request, settings),
        pytest_code=body.pytestCode if body else None,
        declared_variables=body.declaredVariables if body else [],
    )
    return success(version_payload(db, version), "已提交审核")


@router.post("/case-versions/{version_id}/approve")
def approve(
    version_id: uuid.UUID,
    request: Request,
    body: ReviewBody | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    version = approve_version(
        db,
        user,
        version_id,
        client_ip(request, settings),
        pytest_code=body.pytestCode if body else None,
        declared_variables=body.declaredVariables if body else [],
    )
    return success(version_payload(db, version), "审核通过")


@router.post("/case-versions/{version_id}/reject")
def reject(
    version_id: uuid.UUID,
    body: RejectBody,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    version = reject_version(db, user, version_id, body.reason, client_ip(request, settings))
    return success(version_payload(db, version), "已驳回")


@router.post("/case-versions/{version_id}/edit")
def edit(
    version_id: uuid.UUID,
    body: EditBody,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    version = edit_version(
        db,
        user,
        version_id,
        name=body.name,
        description=body.description,
        scenario=body.scenario,
        basis=body.basis,
        method=body.method,
        relative_path=body.relative_path,
        headers=body.headers,
        query=body.query,
        path_params=body.path_params,
        body=body.body,
        timeout_seconds=body.timeout_seconds,
        assertions=body.assertions,
        extract=body.extract,
        dependencies=[str(item) for item in body.dependencies] if body.dependencies is not None else None,
        ip=client_ip(request, settings),
        pytest_code=body.pytestCode,
        declared_variables=body.declaredVariables,
    )
    # 返回结构与字段保持不变：原地更新时返回的是原版本 id，据此给出更准确的提示文案。
    message = "已保存（仅非可执行内容变更，未产生新版本）" if version.id == version_id else "已保存为新版本"
    return success(version_payload(db, version), message)


@router.post("/case-versions/{version_id}/pytest-draft")
def create_pytest_draft(
    version_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """US-07.1 补位：从接口用例的请求参数与断言生成 pytest 草稿并落库。"""
    version = generate_pytest_draft_for_version(db, user, version_id, client_ip(request, settings))
    return success(version_payload(db, version), "已生成 pytest 草稿")


@router.post("/projects/{project_id}/runs", status_code=202)
def start_run(
    project_id: uuid.UUID,
    body: RunBody,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    run = create_run(
        db,
        user,
        project_id,
        confirm_writes=body.confirm_writes,
        ip=client_ip(request, settings),
        idempotency_key=request.headers.get("idempotency-key"),
        coverage_endpoint=body.coverage_endpoint,
    )
    return success(run_payload(db, run), "执行任务已入队")


@router.get("/projects/{project_id}/runs")
def runs(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    from app.models.project import Project

    project = db.get(Project, project_id)
    name = project.name if project else None
    # 列表供轮询与表格使用，不返回结果响应体（明细页用 GET /runs/{run_id} 获取完整数据）。
    return success(
        {
            "items": [
                run_payload(db, item, project_name=name, with_response_body=False)
                for item in list_runs(db, user, project_id)
            ]
        }
    )


@router.get("/runs/{run_id}")
def run_detail(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    from app.models.project import Project

    run = get_run(db, user, run_id)
    project = db.get(Project, run.project_id)
    return success(run_payload(db, run, project_name=project.name if project else None))


@router.post("/runs/{run_id}/cancel")
def cancel(
    run_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    run = cancel_run(db, user, run_id, client_ip(request, settings))
    return success(run_payload(db, run), "已请求取消")


@router.post("/runs/{run_id}/report/analysis")
def rerun_report_analysis(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success(report_payload(regenerate_report_analysis(db, user, run_id)))


@router.get("/runs/{run_id}/report")
def report(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success(report_payload(report_for_run(db, user, run_id)))


@router.get("/runs/{run_id}/coverage")
def coverage(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """US-08.3：读取一次执行的行覆盖率采集结果。"""

    run = get_run(db, user, run_id)
    return success(
        {
            "runId": str(run.id),
            "coverage": run.coverage or {"status": "unavailable", "message": "尚未采集"},
        }
    )


@router.get("/projects/{project_id}/reports")
def reports(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success({"items": list_reports(db, user, project_id)})
