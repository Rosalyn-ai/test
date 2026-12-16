"""Published contract discovery and distinct functional coverage."""

import json

import httpx

from app.modules.ai.mock_provider import MockGenerationProvider
from app.modules.ai.openapi_parser import parse_openapi_document
from app.modules.site.service import detect_site
from app.modules.testing.service import complete_llm_drafts, partition_generated_cases


def _document():
    operation = {
        "parameters": [
            {"in": "query", "name": "category", "required": True,
             "schema": {"type": "string", "enum": ["books", "music", "games", "art"]}},
            {"in": "query", "name": "limit", "required": True,
             "schema": {"type": "integer", "minimum": 1, "maximum": 10}},
        ],
        "responses": {"200": {"description": "OK"}},
    }
    return {
        "openapi": "3.0.3", "info": {"title": "Sample", "version": "1"},
        "paths": {f"/items/{index}": {"get": operation} for index in range(20)},
    }


def test_url_can_discover_twenty_real_contract_operations():
    def reply(request):
        if request.url.path == "/contracts/catalog.yaml":
            return httpx.Response(200, json=_document())
        return httpx.Response(404)

    result = detect_site("http://127.0.0.1:8001/contracts/catalog.yaml", httpx.MockTransport(reply))
    assert result["specCandidates"][0]["parseOk"]
    assert result["specCandidates"][0]["endpointCount"] == 20


def test_rich_contract_produces_twenty_distinct_valid_drafts():
    contract = parse_openapi_document(json.dumps(_document()))["endpoints"][0]
    drafts = MockGenerationProvider().generate(project_name="Sample", contract=contract)
    duplicate = {**drafts[0], "name": "same request and assertions"}
    bad_status = {**drafts[0], "assertions": [{"type": "statusCode", "expected": 404}]}
    accepted, errors = partition_generated_cases([bad_status, duplicate, *drafts], contract)
    assert len(accepted) == 20
    assert len({tuple(sorted(draft["query"].items())) for draft in accepted}) == 20
    assert "未在契约声明" in errors[0]
    mixed = complete_llm_drafts([{**accepted[0], "origin": "llm"}], contract, "Sample")
    assert len(mixed) == 20
    assert {case["origin"] for case in mixed} == {"llm", "mock"}


def test_parameterless_get_is_not_padded_to_twenty():
    contract = {"method": "GET", "path": "/health", "responses": {"200": {}}}
    drafts = MockGenerationProvider().generate(project_name="Sample", contract=contract)
    assert len(drafts) == 1
