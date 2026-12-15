"""US-06.2 可测目标树：静态分析不执行用户代码，接口归属可复现。

网络访问（GitHub 仓库读取）全部 monkeypatch，不依赖真实外网。
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import hash_password
from app.models.user import User
from app.modules.analysis.target_tree import (
    analyze_sources,
    attribute_endpoints,
    is_analyzable,
    normalize_route_path,
)
from app.modules.github import service as github_service
from tests.helpers import login

PYTHON_SOURCE = '''
from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/products/{pid}")
def read_product(pid: int):
    return {"id": pid}


@router.route("/products", methods=["POST"])
def create_product():
    return {}


class PetService:
    def load(self, pid: int):
        return pid
'''


def test_analyze_python_extracts_targets_and_routes() -> None:
    result = analyze_sources({"app/main.py": PYTHON_SOURCE})
    assert result["stats"]["fileCount"] == 1
    assert result["stats"]["parseErrors"] == 0
    assert result["stats"]["languages"] == {"python": 1}
    by_name = {item["qualifiedName"]: item for item in result["targets"]}
    assert by_name["app/main.py"]["kind"] == "module"
    assert by_name["read_product"]["kind"] == "function"
    # APIRouter(prefix="/api") 必须拼到装饰器路径前。
    assert by_name["read_product"]["routes"] == [{"method": "GET", "path": "/api/products/{pid}"}]
    # @route(methods=["POST"]) 取第一项作为方法。
    assert by_name["create_product"]["routes"] == [{"method": "POST", "path": "/api/products"}]
    assert by_name["PetService"]["kind"] == "class"
    assert by_name["PetService.load"]["kind"] == "method"
    assert result["stats"]["routeCount"] == 2
    # 目标 id 必须等于 <path>::<qualifiedName>
    for target in result["targets"]:
        assert target["id"] == f"{target['path']}::{target['qualifiedName']}"


def test_analyze_python_builds_dir_and_file_tree() -> None:
    result = analyze_sources(
        {
            "app/main.py": PYTHON_SOURCE,
            "app/utils/helper.py": "def helper():\n    return 1\n",
            "README.md": "# 文档不分析\n",
        }
    )
    assert result["stats"]["skippedFiles"] == 1
    tree = result["tree"]
    assert [node["name"] for node in tree] == ["app"]
    root_dir = tree[0]
    assert root_dir["type"] == "dir"
    assert root_dir["path"] == "app"
    # 目录在前、文件在后，同级按名称升序
    assert [node["type"] for node in root_dir["children"]] == ["dir", "file"]
    assert root_dir["children"][0]["name"] == "utils"
    file_node = root_dir["children"][1]
    assert file_node["type"] == "file"
    assert file_node["language"] == "python"
    assert file_node["targetCount"] == 5
    assert len(file_node["targetIds"]) == 5
    nested = root_dir["children"][0]["children"][0]
    assert nested["path"] == "app/utils/helper.py"


def test_analyze_java_prefix_and_mapping_methods() -> None:
    source = '''
package com.demo;

@RestController
@RequestMapping("/api")
public class PetController {

    @GetMapping("/pets/{id}")
    public Pet getPet(Long id) {
        return service.find(id);
    }

    @PostMapping(value = "/pets")
    public Pet createPet(Pet pet) {
        return service.save(pet);
    }
}
'''
    result = analyze_sources({"src/PetController.java": source})
    assert result["stats"]["languages"] == {"java": 1}
    by_name = {item["qualifiedName"]: item for item in result["targets"]}
    assert by_name["PetController"]["kind"] == "class"
    assert by_name["PetController.getPet"]["routes"] == [
        {"method": "GET", "path": "/api/pets/{id}"}
    ]
    assert by_name["PetController.createPet"]["routes"] == [
        {"method": "POST", "path": "/api/pets"}
    ]


def test_analyze_js_router_route_and_functions() -> None:
    source = '''
const router = require("express").Router();

export async function listPets() {
  return [];
}

router.post('/pets', createPet);

const detail = (id) => id;
class PetService {}
'''
    result = analyze_sources({"web/pets.js": source})
    assert result["stats"]["languages"] == {"javascript": 1}
    targets = result["targets"]
    routes = [route for item in targets for route in item["routes"]]
    assert {"method": "POST", "path": "/pets"} in routes
    kinds = {item["kind"] for item in targets}
    assert {"module", "function", "class"} <= kinds
    assert any(item["name"] == "listPets" for item in targets)


def test_analyze_go_routes_attach_to_nearest_function() -> None:
    source = '''
package main

func register(r *gin.Engine) {
    r.GET("/pets", listPets)
    r.HandleFunc("/health", health)
}

func listPets(c *gin.Context) {
}
'''
    result = analyze_sources({"cmd/main.go": source})
    by_name = {item["qualifiedName"]: item for item in result["targets"]}
    assert by_name["register"]["routes"] == [
        {"method": "GET", "path": "/pets"},
        {"method": "GET", "path": "/health"},
    ]


def test_syntax_error_recorded_without_raising() -> None:
    broken = "def broken(:\n    pass\n"
    result = analyze_sources({"app/broken.py": broken, "app/ok.py": "def ok():\n    return 1\n"})
    assert result["stats"]["parseErrors"] == 1
    assert result["stats"]["fileCount"] == 2
    assert len(result["parseErrors"]) == 1
    assert result["parseErrors"][0]["path"] == "app/broken.py"
    assert "语法错误" in result["parseErrors"][0]["message"]
    # 坏文件不产出目标，好文件照常分析
    assert {item["path"] for item in result["targets"]} == {"app/ok.py"}


def test_analysis_never_executes_user_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_file = tmp_path / "pwned.txt"
    monkeypatch.chdir(tmp_path)
    source = (
        "from pathlib import Path\n"
        f"Path({str(target_file)!r}).write_text('executed', encoding='utf-8')\n"
        "raise SystemExit(1)\n"
    )
    result = analyze_sources({"app/evil.py": source})
    # 只解析不执行：文件没有被创建，分析结果正常返回。
    assert not target_file.exists()
    assert result["stats"]["fileCount"] == 1
    assert result["stats"]["parseErrors"] == 0
    assert result["targets"][0]["kind"] == "module"


def test_java_analysis_is_linear_on_long_lines() -> None:
    """超长行（异常缩进/压缩产物）不得触发正则回溯爆炸。"""

    source = "public class A{\n" + " " * 400 + "\n" + " " * 20000 + "\n}"
    started = time.perf_counter()
    result = analyze_sources({"A.java": source})
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"Java 分析耗时 {elapsed:.2f}s，疑似正则回溯爆炸"
    assert result["stats"]["parseErrors"] == 0
    # 超长行被跳过，类声明照常识别
    assert any(item["qualifiedName"] == "A" and item["kind"] == "class" for item in result["targets"])


def test_java_method_with_generic_return_type_still_recognized() -> None:
    source = """public class PetController {
    public List<Pet> list(int page) {
        return null;
    }
    private Pet get(Long id) throws Exception {
        return null;
    }
}"""
    started = time.perf_counter()
    result = analyze_sources({"PetController.java": source})
    assert time.perf_counter() - started < 2.0
    by_name = {item["qualifiedName"]: item for item in result["targets"]}
    assert by_name["PetController.list"]["kind"] == "method"
    assert by_name["PetController.get"]["kind"] == "method"


def test_analysis_survives_trailing_separator_in_path() -> None:
    """路径带尾部斜杠/反斜杠时不得抛 KeyError（曾导致接口 500）。"""

    for path in ("app/main.py/", "a.py\\"):
        result = analyze_sources({path: "def f():\n    return 1\n"})
        assert result["stats"]["fileCount"] == 1
        assert result["stats"]["parseErrors"] == 0
        assert result["targets"][0]["kind"] == "module"
    # 完全取不到文件名时按跳过处理，同样不抛异常
    weird = analyze_sources({"": "x", "/": "y", "a.": "z"})
    assert weird["stats"]["fileCount"] == 0
    assert weird["stats"]["skippedFiles"] == 3


def test_non_literal_route_argument_produces_no_route() -> None:
    """`@router.get(SOME_CONST)` 不猜默认路径，避免幻影路由把 routeCount 抬高。"""

    source = """from fastapi import APIRouter, SOME_CONST

router = APIRouter(prefix="/api")


@router.get(SOME_CONST)
def phantom():
    return {}


@router.post("/ok")
def real():
    return {}
"""
    result = analyze_sources({"app/routes.py": source})
    by_name = {item["qualifiedName"]: item for item in result["targets"]}
    assert by_name["phantom"]["routes"] == []
    assert by_name["real"]["routes"] == [{"method": "POST", "path": "/api/ok"}]
    assert result["stats"]["routeCount"] == 1


def test_normalize_route_path_and_is_analyzable() -> None:
    assert normalize_route_path("/pets/{id}?x=1") == "/pets/*"
    assert normalize_route_path("/pets/:id") == "/pets/*"
    assert normalize_route_path("/pets/<int:id>/") == "/pets/*"
    assert normalize_route_path("//pets//1/") == "/pets/1"
    assert normalize_route_path("/") == "/"
    assert is_analyzable("app/main.py") is True
    assert is_analyzable("node_modules/pkg/index.js") is False
    assert is_analyzable(".venv/lib/site.py") is False
    assert is_analyzable("docs/readme.md") is False


def test_attribute_endpoints_exact_suffix_and_unmatched() -> None:
    targets = [
        {
            "id": "app/pets.py::read_pet",
            "path": "app/pets.py",
            "language": "python",
            "kind": "function",
            "qualifiedName": "read_pet",
            "name": "read_pet",
            "line": 1,
            "routes": [{"method": "GET", "path": "/api/pets/{pid}"}],
        },
        {
            "id": "app/pets.py::list_pets",
            "path": "app/pets.py",
            "language": "python",
            "kind": "function",
            "qualifiedName": "list_pets",
            "name": "list_pets",
            "line": 2,
            "routes": [{"method": "GET", "path": "/api/pets"}],
        },
        {
            "id": "app/health.py::health",
            "path": "app/health.py",
            "language": "python",
            "kind": "function",
            "qualifiedName": "health",
            "name": "health",
            "line": 3,
            "routes": [{"method": "GET", "path": "/healthz"}],
        },
    ]
    endpoints = [
        {"id": "ep-exact", "method": "GET", "path": "/api/pets"},
        {"id": "ep-param", "method": "GET", "path": "/api/pets/{petId}"},
        # 后缀匹配：契约路径比源码路由多一段前缀
        {"id": "ep-suffix", "method": "GET", "path": "/v1/healthz"},
        {"id": "ep-miss", "method": "POST", "path": "/api/pets"},
    ]
    result = attribute_endpoints(endpoints, targets)
    assert result["byEndpoint"]["ep-exact"] == ["app/pets.py::list_pets"]
    assert result["byEndpoint"]["ep-param"] == ["app/pets.py::read_pet"]
    assert result["byEndpoint"]["ep-suffix"] == ["app/health.py::health"]
    assert result["unmatched"] == ["ep-miss"]


# ---- API ----


REPO_SOURCES = {
    "app/main.py": PYTHON_SOURCE,
    "app/health.py": "def health():\n    return {'status': 'ok'}\n",
}


@pytest.fixture
def fake_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        github_service,
        "repo_meta",
        lambda owner, repo: {"fullName": f"{owner}/{repo}", "defaultBranch": "main"},
    )
    monkeypatch.setattr(
        github_service,
        "repo_tree",
        lambda owner, repo, ref: list(REPO_SOURCES) + ["node_modules/pkg/index.js", "README.md"],
    )
    monkeypatch.setattr(
        github_service,
        "fetch_file",
        lambda owner, repo, ref, path: REPO_SOURCES[path],
    )


def _project(client: TestClient, name: str = "目标树项目") -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def test_target_tree_api_build_and_get(client: TestClient, fake_github: None) -> None:
    project_id = _project(client)
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    built = client.post(
        f"/api/v1/projects/{project_id}/target-tree",
        json={"repoUrl": "https://github.com/demo/pets", "ref": "main"},
    )
    assert built.status_code == 200, built.text
    payload = built.json()["data"]
    assert built.json()["message"] == "可测目标树已生成"
    assert payload["projectId"] == project_id
    assert payload["ref"] == "main"
    assert payload["stats"]["fileCount"] == 2
    # 不可分析的文件在服务层就被过滤掉，不进入统计的目标文件数。
    assert payload["stats"]["targetCount"] > 0
    assert payload["parseErrors"] == []
    assert payload["skipped"] == []
    assert payload["tree"]
    attribution = payload["attribution"]
    # 演示契约里的 /api/products/{id} 应被归属到 read_product
    assert "app/main.py::read_product" in {
        target_id
        for ids in attribution["byEndpoint"].values()
        for target_id in ids
    }

    fetched = client.get(f"/api/v1/projects/{project_id}/target-tree")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["data"]["analyzedAt"] == payload["analyzedAt"]


def test_target_tree_api_handles_unreadable_file(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client)
    project_id = _project(client, "目标树跳过文件")

    def broken_fetch(owner: str, repo: str, ref: str, path: str) -> str:
        if path.endswith("health.py"):
            raise AppError(422, "VALIDATION_ERROR", "文件不是 UTF-8 文本")
        return REPO_SOURCES[path]

    monkeypatch.setattr(github_service, "repo_meta", lambda owner, repo: {"defaultBranch": "main"})
    monkeypatch.setattr(github_service, "repo_tree", lambda owner, repo, ref: list(REPO_SOURCES))
    monkeypatch.setattr(github_service, "fetch_file", broken_fetch)
    built = client.post(
        f"/api/v1/projects/{project_id}/target-tree",
        json={"repoUrl": "https://github.com/demo/pets"},
    )
    assert built.status_code == 200, built.text
    payload = built.json()["data"]
    # 单文件失败不整体失败，只进 skipped
    assert payload["skipped"] == [{"path": "app/health.py", "reason": "AppError: 文件不是 UTF-8 文本"}]
    assert payload["stats"]["fileCount"] == 1


def test_target_tree_api_not_generated_and_cross_project(
    client: TestClient, db_session: Session, fake_github: None
) -> None:
    project_id = _project(client, "目标树归属")
    missing = client.get(f"/api/v1/projects/{project_id}/target-tree")
    assert missing.status_code == 404
    assert missing.json()["message"] == "尚未生成可测目标树"

    client.post(
        f"/api/v1/projects/{project_id}/target-tree",
        json={"repoUrl": "https://github.com/demo/pets"},
    )
    now = datetime.now(timezone.utc)
    db_session.add(
        User(
            username="tree-alice",
            password_hash=hash_password("Alice_Pass_123"),
            display_name="Alice",
            role="member",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()
    client.cookies.clear()
    assert login(client, "tree-alice", "Alice_Pass_123").status_code == 200
    # 跨项目（别人的项目）一律 404
    assert client.get(f"/api/v1/projects/{project_id}/target-tree").status_code == 404
    assert (
        client.post(
            f"/api/v1/projects/{project_id}/target-tree",
            json={"repoUrl": "https://github.com/demo/pets"},
        ).status_code
        == 404
    )
    assert uuid.UUID(project_id)


def test_target_tree_stops_on_rate_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """匿名限流后必须立即止损：不再逐个文件空转请求，并在返回体里说清原因。"""

    login(client)
    project_id = _project(client, "限流止损")
    paths = [f"app/mod_{index:02d}.py" for index in range(60)]
    monkeypatch.setattr(github_service, "repo_meta", lambda owner, repo: {"defaultBranch": "main"})
    monkeypatch.setattr(github_service, "repo_tree", lambda owner, repo, ref: list(paths))

    calls: list[str] = []

    def fetch(owner: str, repo: str, ref: str, path: str) -> str:
        calls.append(path)
        if len(calls) <= 2:
            return "def fetched():\n    return 1\n"
        raise AppError(429, "RATE_LIMITED", "GitHub API 限流")

    monkeypatch.setattr(github_service, "fetch_file", fetch)
    response = client.post(
        f"/api/v1/projects/{project_id}/target-tree",
        json={"repoUrl": "https://github.com/demo/big"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["warning"] is not None
    assert "限流" in data["warning"]
    assert "ZHITEST_GITHUB_TOKEN" in data["warning"]
    # 只分析了前 2 个文件，第 3 次请求就止损，后面的 57 个不再发
    assert data["stats"]["fileCount"] == 2
    assert len(calls) == 3
    assert {item["path"] for item in data["targets"]} == set(paths[:2])
    assert data["skipped"][-1] == {"path": paths[2], "reason": "GitHub API 限流，已停止继续拉取"}


def test_target_tree_caps_files_without_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未配 token 时单次最多分析 50 个文件，避免一上来就把 60 次/小时配额耗光。"""

    login(client)
    project_id = _project(client, "匿名上限")
    # 配置有缓存，直接改当前生效的 settings 实例，避免影响其它用例。
    monkeypatch.setattr(get_settings(), "github_token", "", raising=False)
    paths = [f"app/file_{index:03d}.py" for index in range(80)]
    monkeypatch.setattr(github_service, "repo_meta", lambda owner, repo: {"defaultBranch": "main"})
    monkeypatch.setattr(github_service, "repo_tree", lambda owner, repo, ref: list(paths))

    calls: list[str] = []

    def fetch(owner: str, repo: str, ref: str, path: str) -> str:
        calls.append(path)
        return "def fetched():\n    return 1\n"

    monkeypatch.setattr(github_service, "fetch_file", fetch)
    response = client.post(
        f"/api/v1/projects/{project_id}/target-tree",
        json={"repoUrl": "https://github.com/demo/many"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(calls) == 50
    assert data["stats"]["fileCount"] == 50
    # 没触发限流时 warning 依然存在但为 None
    assert data["warning"] is None
