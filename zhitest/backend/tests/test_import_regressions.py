"""契约引用和 GitHub 分支回归，不访问外网。"""

import json
import uuid

import pytest

from app.modules.ai.openapi_parser import parse_openapi_document
from app.modules.github import service as github


def test_ref_cycles_are_local_and_sibling_reuse_is_allowed() -> None:
    shared = {"$ref": "#/components/schemas/Shared"}
    schemas = {
        "Shared": {"type": "string"},
        "A": {"$ref": "#/components/schemas/B"},
        "B": {"$ref": "#/components/schemas/A"},
    }

    def operation(schema):
        return {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}

    raw = json.dumps({
        "openapi": "3.0.3",
        "components": {"schemas": schemas},
        "paths": {
            "/cycle": operation({"$ref": "#/components/schemas/A"}),
            "/good": operation({"properties": {"first": shared, "second": shared}}),
        },
    })
    parsed = parse_openapi_document(raw)
    assert len(parsed["errors"]) == 1
    assert "循环引用" in parsed["errors"][0]["msg"]
    assert parsed["errors"][0]["loc"] == "paths./cycle.post"
    assert set(parsed["endpoints"][0]["body"]["properties"]) == {"first", "second"}


@pytest.mark.parametrize("kind,tail", [
    ("tree", "feature/sprint4-cac177"),
    ("tree", "feature/sprint4-cac177/docs"),
    ("blob", "feature/sprint4-cac177/docs/openapi.yaml?raw=1"),
])
def test_branch_with_slash_used_for_detection_and_import(monkeypatch, kind, tail) -> None:
    from app.modules.platform import service as platform

    url = f"https://github.com/duyiil/test/{kind}/{tail}"
    expected = "feature/sprint4-cac177"
    seen = []
    monkeypatch.setattr(github, "repo_meta", lambda *_: {"defaultBranch": "main"})
    monkeypatch.setattr(github, "_get_json", lambda *_: [
        {"ref": "refs/heads/feature/sprint4"}, {"ref": "refs/heads/" + expected},
    ])
    monkeypatch.setattr(github, "repo_tree", lambda _, __, ref: seen.append(ref) or ["docs/openapi.yaml"])

    def fetch_file(owner, repo, ref, path):
        seen.append(ref)
        return '{"openapi":"3.0.0","paths":{"/p":{"get":{}}}}'

    monkeypatch.setattr(github, "fetch_file", fetch_file)
    monkeypatch.setattr(platform, "confirm_openapi", lambda *_: {"saved": 1})
    assert github.detect_project(url)["ref"] == expected
    github.import_spec(None, None, None, url, "docs/openapi.yaml", None)
    assert seen == [expected] * 3
    assert github.parse_github_url("https://github.com/duyiil/test.git")["repo"] == "test"


def test_queued_task_cannot_add_drafts_after_archive(client, db_session) -> None:
    from app.modules.testing.service import process_generation_task
    from tests.helpers import login

    login(client)
    project = client.post("/api/v1/projects", json={
        "name": "归档期间的生成任务", "description": "回归测试", "baseUrl": "http://127.0.0.1:8001", "envLabel": "测试",
    }).json()["data"]
    root = f"/api/v1/projects/{project['id']}"
    assert client.post(root + "/contract/demo").status_code == 200
    task = client.post(root + "/generation-tasks").json()["data"]
    assert client.post(root + "/archive").status_code == 200
    process_generation_task(db_session, uuid.UUID(task["id"]))
    result = client.get(f"/api/v1/generation-tasks/{task['id']}").json()["data"]
    assert result["status"] == "failed"
    assert result["failedCount"] == task["targetCount"] == 3
    assert client.get(root + "/cases").json()["data"]["items"] == []
