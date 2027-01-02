"""M5-1: every signed /v1/ai route publishes a typed contract in OpenAPI.

The request body and the response `data` are named models, never `Any`, so
the backend (and any later consumer) can rely on the document.
"""

import pytest

from app.main import create_app

SPEC = create_app().openapi()
AI_PATHS = sorted(p for p in SPEC["paths"] if p.startswith("/v1/ai/"))
EXPECTED = {
    "/v1/ai/chat",
    "/v1/ai/explain",
    "/v1/ai/generate-questions",
    "/v1/ai/memory/query",
    "/v1/ai/memory/upsert",
    "/v1/ai/read/start",
    "/v1/ai/retrieve",
    "/v1/ai/tree/generate",
    "/v1/ai/tutor/turn",
}


def schema(ref: dict) -> dict:
    name = ref["$ref"].rsplit("/", 1)[-1]
    return SPEC["components"]["schemas"][name]


def test_the_ai_routes_are_exactly_the_contracted_ones():
    assert set(AI_PATHS) == EXPECTED


@pytest.mark.parametrize("path", AI_PATHS)
def test_request_and_response_data_are_typed(path):
    operation = SPEC["paths"][path]["post"]
    request = schema(operation["requestBody"]["content"]["application/json"]["schema"])
    assert request.get("additionalProperties") is False, "request bodies forbid extra fields"
    assert not {"tenant_id", "user_id", "membership_id", "role"} & set(request["properties"])

    response = schema(operation["responses"]["200"]["content"]["application/json"]["schema"])
    data = response["properties"]["data"]
    # A named model, or a list of one; never an untyped `Any`.
    assert "$ref" in data or "$ref" in data.get("items", {}), data
    assert "data" in response.get("required", [])


RETRIEVING_PATHS = [
    "/v1/ai/chat",
    "/v1/ai/explain",
    "/v1/ai/generate-questions",
    "/v1/ai/retrieve",
    "/v1/ai/tutor/turn",
]


@pytest.mark.parametrize("path", RETRIEVING_PATHS)
def test_retrieving_routes_publish_the_shared_denial_limit_and_the_envelope(path):
    """M3-D: the denial list and the response nonce are required, and the
    1,000-entry limit is part of the published contract. It is shared with
    the backend: a change moves in both repositories, tested together."""
    operation = SPEC["paths"][path]["post"]
    request = schema(operation["requestBody"]["content"]["application/json"]["schema"])
    assert {"denied_assets", "response_nonce"} <= set(request["required"])
    assert request["properties"]["denied_assets"]["maxItems"] == 1000
    # M4: the allow-list and its limit, also shared with the backend.
    [allowed, _absent] = request["properties"]["allowed"]["anyOf"]
    assert allowed["maxItems"] == 5000
    response = schema(operation["responses"]["200"]["content"]["application/json"]["schema"])
    assert "sources_used" in response["required"]


def test_the_tutor_turn_contract_is_the_frozen_one():
    """M3-F (docs/m3-f-tutor-turn.md): the request and response fields are
    exactly these, so a change to either is a contract change the backend's
    boundary gate must see."""
    operation = SPEC["paths"]["/v1/ai/tutor/turn"]["post"]
    request = schema(operation["requestBody"]["content"]["application/json"]["schema"])
    assert set(request["properties"]) == {
        "message",
        "earlier_questions",
        "denied_assets",
        "response_nonce",
        "allowed",
    }
    assert set(request["required"]) == {"message", "denied_assets", "response_nonce"}
    earlier = request["properties"]["earlier_questions"]
    assert earlier["maxItems"] == 3
    assert (earlier["items"]["minLength"], earlier["items"]["maxLength"]) == (1, 4000)

    response = schema(operation["responses"]["200"]["content"]["application/json"]["schema"])
    data = schema(response["properties"]["data"])
    # No uncited passage and no memory is part of a turn's answer (G-18).
    assert set(data["properties"]) == {"answer", "grounded", "citations"}
    assert set(data["required"]) == {"answer", "grounded", "citations"}
    citation = schema(data["properties"]["citations"]["items"])
    assert set(citation["required"]) == {
        "number",
        "chunk_id",
        "document_id",
        "excerpt",
        "run_number",
        "attempt",
    }


def test_chat_returns_only_cited_passages_and_no_memory():
    """G-18: the chat answer's data is the answer, whether it is grounded and
    the cited passages as citations. Retrieved passages the answer did not
    cite and learning memory are not part of the contract."""
    operation = SPEC["paths"]["/v1/ai/chat"]["post"]
    response = schema(operation["responses"]["200"]["content"]["application/json"]["schema"])
    data = schema(response["properties"]["data"])
    assert set(data["properties"]) == {"answer", "grounded", "citations"}
