"""Signed AI routes under /v1/ai (M3-10; C12, C13, C14, C29 at AI-service).

The real app with a real Redis replay guard (TEST_REDIS_URL). The model is
the deterministic provider; memory is a recorder that reads the request scope
at call time, so the tests show which tenant and user a route acted for.
"""

import hashlib
import json
import os
import time

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.replay_guard import RedisReplayGuard
from app.core.service_signature_v1 import (
    AI_SERVICE_ID,
    REQUEST_ID_HEADER,
    RESPONSE_SIGNATURE_HEADER,
    RESPONSE_TIMESTAMP_HEADER,
    CanonicalResponse,
)
from app.core.tenant import get_tenant_id
from app.main import create_app
from app.services.ai.dependencies import get_ai_orchestrator
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.tenanted_retriever import TenantAwareRetrievalService
from app.services.rag.scopes import get_scope_store
from tests.fake_models import OfflineModel
from tests.rag_support import institutional
from tests.signing import TENANT_A, TENANT_B, USER_ID, signed_headers, user_context

REDIS_URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL not set")

# The single-use nonce the backend issues per retrieving request (M3-D).
NONCE = "Zt3m0VbqO9aX1yR4kLw2pQ8sHn6uJc5d"

ROOT = {
    "id": "c1",
    "title": "Course",
    "level": 0,
    "children": [{"id": "t1", "title": "T", "level": 1}],
}

# Each tenant's own passage, which index_osmosis_notes indexes: listing both
# leaves the tenant filter to decide.
EVERYTHING = [
    {"asset_id": f"notes-{tenant_id}", "run_number": 1, "attempt": 1}
    for tenant_id in (TENANT_A, TENANT_B)
]

# path, permission, a valid body
ROUTES = [
    (
        "/v1/ai/chat",
        "ai.use",
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "message": "What is osmosis?",
        },
    ),
    (
        "/v1/ai/tutor/turn",
        "ai.use",
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "message": "And in plants?",
            "earlier_questions": ["What is osmosis?"],
        },
    ),
    (
        "/v1/ai/explain",
        "ai.use",
        {"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, "subject": "osmosis"},
    ),
    (
        "/v1/ai/generate-questions",
        "ai.questions.generate",
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "topic": "cells",
            "count": 3,
        },
    ),
    (
        "/v1/ai/retrieve",
        "ai.use",
        {"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, "query": "osmosis"},
    ),
    ("/v1/ai/tree/generate", "ai.use", {"course_title": "Biology", "topics": ["Cells"]}),
    ("/v1/ai/read/start", "ai.use", {"root": ROOT}),
]
ROUTE_IDS = [r[0] for r in ROUTES]


class RecordingMemory:
    def __init__(self) -> None:
        self.reads: list[tuple[str, str]] = []

    async def get_user_memory(self, user_id: str):
        self.reads.append((get_tenant_id(), user_id))
        return [{"topic": f"memory of {user_id}", "mastery_score": 0.5}]


@pytest.fixture
async def guard():
    guard = RedisReplayGuard.connect(REDIS_URL, timeout=2.0)
    yield guard
    await guard.close()


@pytest.fixture
def memory():
    return RecordingMemory()


@pytest.fixture
def app(guard, memory):
    app = create_app(replay_guard=guard)
    app.dependency_overrides[get_ai_orchestrator] = lambda: AIOrchestrator(
        llm=OfflineModel(), retriever=TenantAwareRetrievalService(), memory=memory
    )
    return app


async def post(app, path: str, body: bytes, headers: dict[str, str] | None = None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai") as http:
        return await http.post(path, content=body, headers=headers or {})


def encode(body: dict) -> bytes:
    return json.dumps(body).encode()


def signed(path: str, body: bytes, *permissions: str, tenant_id: str = TENANT_A):
    return signed_headers(
        body, target=path, context=user_context(tenant_id=tenant_id, permissions=permissions)
    )


# --- accepted, scoped to the context ----------------------------------------------------


@pytest.mark.parametrize("path,permission,body", ROUTES, ids=ROUTE_IDS)
async def test_a_signed_user_call_with_the_permission_is_served(app, path, permission, body):
    raw = encode(body)
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


async def index_osmosis_notes(engine) -> None:
    """Each tenant has its own passage; retrieval must return the caller's."""
    for tenant_id in (TENANT_A, TENANT_B):
        await engine.index_document(
            tenant_id=tenant_id,
            document_id=f"notes-{tenant_id}",
            document_title="Biology notes",
            text=f"Tenant {tenant_id} notes: osmosis moves water across a membrane.",
        )
        await institutional(get_scope_store(), tenant_id, f"notes-{tenant_id}")


async def test_chat_uses_the_context_tenant_and_user(app, memory, in_memory_retrieval):
    await index_osmosis_notes(in_memory_retrieval)
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "message": "What is osmosis?",
        }
    )
    response = await post(app, "/v1/ai/chat", raw, signed("/v1/ai/chat", raw, "ai.use"))

    data = response.json()["data"]
    assert memory.reads == [(TENANT_A, USER_ID)]
    assert data["answer"].startswith("[deterministic model]")
    # Neither learning memory nor retrieved passages are returned (G-18):
    # only the cited ones, as citations.
    assert set(data) == {"answer", "grounded", "citations"}
    assert "memory of" not in response.text
    [citation] = data["citations"]
    assert citation["excerpt"].startswith(f"Tenant {TENANT_A} notes")


async def test_retrieval_follows_the_context_tenant(app, in_memory_retrieval):
    await index_osmosis_notes(in_memory_retrieval)
    raw = encode(
        {"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, "query": "osmosis"}
    )
    for tenant_id in (TENANT_A, TENANT_B):
        headers = signed("/v1/ai/retrieve", raw, "ai.use", tenant_id=tenant_id)
        response = await post(app, "/v1/ai/retrieve", raw, headers)
        [hit] = response.json()["data"]
        assert hit["text"].startswith(f"Tenant {tenant_id} notes")


# --- C29: the body cannot name an identity ---------------------------------------------


@pytest.mark.parametrize("field", ["tenant_id", "user_id", "membership_id", "role"])
@pytest.mark.parametrize("path,permission,body", ROUTES, ids=ROUTE_IDS)
async def test_a_body_naming_an_identity_is_422(app, path, permission, body, field):
    raw = encode({**body, field: TENANT_B if field == "tenant_id" else "someone-else"})
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 422


# --- C14: the context narrows only -----------------------------------------------------


@pytest.mark.parametrize("path,permission,body", ROUTES, ids=ROUTE_IDS)
async def test_a_context_without_the_route_permission_is_403(app, path, permission, body):
    other = "ai.use" if permission == "ai.questions.generate" else "ai.questions.generate"
    raw = encode(body)
    response = await post(app, path, raw, signed(path, raw, other, "content.job.manage"))
    assert response.status_code == 403


@pytest.mark.parametrize(
    "path,body",
    [(path, body) for path, _, body in ROUTES]
    + [
        ("/v1/ai/memory/query", {"query": "osmosis"}),
        ("/v1/ai/memory/upsert", {"content": "a note"}),
    ],
    ids=ROUTE_IDS + ["/v1/ai/memory/query", "/v1/ai/memory/upsert"],
)
async def test_a_system_context_is_403(app, path, body):
    """A system context may only dispatch and read task status (P3-6 §9)."""
    from app.core.service_context import ServiceContext

    raw = encode(body)
    context = ServiceContext.system(tenant_id=TENANT_A, correlation_id="corr")
    headers = signed_headers(raw, target=path, context=context)
    assert (await post(app, path, raw, headers)).status_code == 403


# --- C12, C13: closed to clients -------------------------------------------------------


@pytest.mark.parametrize("path,permission,body", ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln"},
        {"Authorization": "Bearer build-ai-dev-secret-key"},
        {"X-School-ID": "1"},
        {"X-School-ID": "1", "X-Tenant-ID": TENANT_A, "X-User-ID": USER_ID},
    ],
    ids=["no-auth", "end-user-jwt", "static-bearer", "x-school-id", "identity-headers"],
)
async def test_unsigned_calls_are_401(app, path, permission, body, headers):
    raw = encode(body)
    response = await post(app, path, raw, {**headers, "Content-Type": "application/json"})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/ai/chat",
        "/api/v1/ai/explain",
        "/api/v1/ai/generate-questions",
        "/api/v1/ai/retrieve/",
        "/api/v1/ai/tree/generate",
        "/api/v1/ai/read/start",
    ],
)
async def test_the_old_unsigned_paths_are_gone(app, path):
    assert (await post(app, path, b"{}", {"X-School-ID": "1"})).status_code in (404, 405)


async def test_a_body_changed_after_signing_is_401(app):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "message": "What is osmosis?",
        }
    )
    headers = signed("/v1/ai/chat", raw, "ai.use")
    tampered = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "message": "What is osmosiz?",
        }
    )
    assert (await post(app, "/v1/ai/chat", tampered, headers)).status_code == 401


# --- input limits ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,permission,body",
    [
        (
            "/v1/ai/chat",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "x" * 4001,
            },
        ),
        (
            "/v1/ai/chat",
            "ai.use",
            {"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, "message": ""},
        ),
        (
            "/v1/ai/explain",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "subject": "x" * 4001,
            },
        ),
        (
            "/v1/ai/generate-questions",
            "ai.questions.generate",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "topic": "t",
                "count": 51,
            },
        ),
        (
            "/v1/ai/generate-questions",
            "ai.questions.generate",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "topic": "t",
                "count": 0,
            },
        ),
        (
            "/v1/ai/retrieve",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "query": "x" * 4001,
            },
        ),
        (
            "/v1/ai/tutor/turn",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "x" * 4001,
            },
        ),
        (
            "/v1/ai/tutor/turn",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "q",
                "earlier_questions": ["a", "b", "c", "d"],
            },
        ),
        (
            "/v1/ai/tutor/turn",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "q",
                "earlier_questions": ["x" * 4001],
            },
        ),
        (
            "/v1/ai/tutor/turn",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "q",
                "earlier_questions": [""],
            },
        ),
        (
            "/v1/ai/tutor/turn",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "q",
                "conversation_id": "c1",
            },
        ),
        (
            "/v1/ai/tutor/turn",
            "ai.use",
            {
                "response_nonce": NONCE,
                "denied_assets": [],
                "allowed": EVERYTHING,
                "message": "q",
                "history": [{"role": "assistant", "content": "a"}],
            },
        ),
    ],
)
async def test_inputs_beyond_the_limits_are_422(app, path, permission, body):
    raw = encode(body)
    assert (await post(app, path, raw, signed(path, raw, permission))).status_code == 422


async def test_the_limits_themselves_are_accepted(app):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "topic": "t",
            "count": 50,
        }
    )
    path = "/v1/ai/generate-questions"
    response = await post(app, path, raw, signed(path, raw, "ai.questions.generate"))
    assert response.status_code == 200


async def test_a_tutor_turn_accepts_three_earlier_questions_and_reads_no_memory(app, memory):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "message": "x" * 4000,
            "earlier_questions": ["a", "b", "x" * 4000],
        }
    )
    path = "/v1/ai/tutor/turn"
    response = await post(app, path, raw, signed(path, raw, "ai.use"))
    assert response.status_code == 200, response.text
    # Stateless and memory-free: the turn neither reads nor returns memory.
    assert memory.reads == []
    assert "memory_used" not in response.json()["data"]


# --- M5: structured question generation -------------------------------------------------


async def test_generated_questions_are_structured(app, in_memory_retrieval):
    await index_osmosis_notes(in_memory_retrieval)  # questions need course material
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "topic": "cells",
            "count": 3,
            "difficulty": "hard",
            "question_type": "true_false",
        }
    )
    path = "/v1/ai/generate-questions"
    response = await post(app, path, raw, signed(path, raw, "ai.questions.generate"))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["discarded"] == 0
    assert len(data["questions"]) == 3
    for question in data["questions"]:
        assert question["question_type"] == "true_false"
        assert question["difficulty"] == "hard"
        assert sorted(o["text"] for o in question["options"]) == ["False", "True"]
        assert sum(o["is_correct"] for o in question["options"]) == 1


@pytest.mark.parametrize("change", [{"difficulty": "extreme"}, {"question_type": "essay"}])
async def test_unknown_difficulty_or_type_is_422(app, change):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": EVERYTHING,
            "topic": "cells",
            **change,
        }
    )
    path = "/v1/ai/generate-questions"
    response = await post(app, path, raw, signed(path, raw, "ai.questions.generate"))
    assert response.status_code == 422


# --- M6: correlation id -------------------------------------------------------------------


async def test_the_verified_correlation_id_is_echoed_and_logged(app, caplog):
    import logging

    from app.core.logging import JsonFormatter

    raw = encode(
        {"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, "message": "hello"}
    )
    response = await post(app, "/v1/ai/chat", raw, signed("/v1/ai/chat", raw, "ai.use"))
    assert response.headers["x-correlation-id"] == "corr-test"

    # A log line written while serving carries it too.
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "inside", None, None)
    from app.core.correlation import current_correlation_id

    token = current_correlation_id.set("corr-test")
    try:
        assert '"correlation_id": "corr-test"' in JsonFormatter().format(record)
    finally:
        current_correlation_id.reset(token)
    assert '"correlation_id"' not in JsonFormatter().format(record)


async def test_rejected_requests_carry_no_correlation_header(app):
    raw = encode(
        {"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, "message": "hello"}
    )
    response = await post(app, "/v1/ai/chat", raw, {"Content-Type": "application/json"})
    assert response.status_code == 401
    assert "x-correlation-id" not in response.headers


# --- M3-D: immediate denial on every retrieving call -------------------------------------

RETRIEVING = [r for r in ROUTES if "denied_assets" in r[2]]


@pytest.mark.parametrize("path,permission,body", RETRIEVING, ids=[r[0] for r in RETRIEVING])
async def test_a_retrieving_call_without_denied_assets_is_422(app, path, permission, body):
    # Absence never means "none": the backend must send the list, even empty.
    raw = encode({k: v for k, v in body.items() if k != "denied_assets"})
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("path,permission,body", RETRIEVING, ids=[r[0] for r in RETRIEVING])
async def test_a_retrieving_call_without_an_allow_list_is_422(app, path, permission, body):
    # Absence never means everything.
    raw = encode({k: v for k, v in body.items() if k != "allowed"})
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "denied",
    [None, "asset-1", [None], ["a/b"], ["a\u0000b"], ["x" * 65], [f"a{i}" for i in range(1001)]],
    ids=["null", "not-a-list", "null-item", "slash", "nul", "too-long", "past-the-limit"],
)
async def test_a_malformed_or_oversized_denial_list_is_422(app, denied):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": denied,
            "allowed": EVERYTHING,
            "query": "osmosis",
        }
    )
    response = await post(app, "/v1/ai/retrieve", raw, signed("/v1/ai/retrieve", raw, "ai.use"))
    assert response.status_code == 422, response.text


async def test_a_denial_list_at_the_limit_is_accepted(app):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [f"a{i}" for i in range(1000)],
            "allowed": [],
            "query": "osmosis",
        }
    )
    response = await post(app, "/v1/ai/retrieve", raw, signed("/v1/ai/retrieve", raw, "ai.use"))
    assert response.status_code == 200, response.text


async def test_a_denied_document_is_excluded_on_every_path(app, in_memory_retrieval):
    # Institutional in the AI service, but lowered by the backend and not yet
    # acknowledged: every path must leave it out.
    await index_osmosis_notes(in_memory_retrieval)
    denied = [f"notes-{TENANT_A}"]
    calls = {
        "/v1/ai/chat": ({"message": "What is osmosis?"}, "ai.use"),
        "/v1/ai/explain": ({"subject": "osmosis"}, "ai.use"),
        "/v1/ai/generate-questions": ({"topic": "osmosis", "count": 2}, "ai.questions.generate"),
        "/v1/ai/retrieve": ({"query": "osmosis"}, "ai.use"),
    }
    for path, (body, permission) in calls.items():
        raw = encode(
            {"response_nonce": NONCE, "denied_assets": denied, "allowed": EVERYTHING, **body}
        )
        response = await post(app, path, raw, signed(path, raw, permission))
        assert response.status_code == 200, (path, response.text)
        data = response.json()["data"]
        assert f"notes-{TENANT_A}" not in json.dumps(data), path
        assert "osmosis moves water" not in json.dumps(data), path


# --- M4: the allow-list on every retrieving call -----------------------------------------

LISTED = {"asset_id": f"notes-{TENANT_A}", "run_number": 1, "attempt": 1}
PATHS = {
    "/v1/ai/chat": ({"message": "What is osmosis?"}, "ai.use"),
    "/v1/ai/tutor/turn": ({"message": "What is osmosis?"}, "ai.use"),
    "/v1/ai/explain": ({"subject": "osmosis"}, "ai.use"),
    "/v1/ai/generate-questions": ({"topic": "osmosis", "count": 2}, "ai.questions.generate"),
    "/v1/ai/retrieve": ({"query": "osmosis"}, "ai.use"),
}


@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.parametrize(
    "allowed,used",
    [
        ([LISTED], [LISTED]),
        ([], []),
        ([{**LISTED, "run_number": 2}], []),
        ([{**LISTED, "attempt": 2}], []),
        ([{**LISTED, "asset_id": f"notes-{TENANT_B}"}], []),
    ],
    ids=["listed", "empty", "other-run", "other-attempt", "another-tenants"],
)
async def test_only_an_allowed_version_is_used_on_every_path(
    app, in_memory_retrieval, path, allowed, used
):
    await index_osmosis_notes(in_memory_retrieval)
    body, permission = PATHS[path]
    raw = encode({"response_nonce": NONCE, "denied_assets": [], "allowed": allowed, **body})
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 200, response.text
    assert response.json()["sources_used"] == used
    if not used:
        assert "osmosis moves water" not in json.dumps(response.json()["data"])


@pytest.mark.parametrize(
    "allowed",
    [
        "notes",
        ["notes"],
        [{"asset_id": "a", "run_number": 1}],
        [{**LISTED, "run_number": 0}],
        [{**LISTED, "attempt": 2**31}],
        [{**LISTED, "asset_id": "a/b"}],
        [{**LISTED, "tenant_id": TENANT_B}],
        [LISTED] * 5001,
    ],
    ids=[
        "not-a-list",
        "not-an-object",
        "no-attempt",
        "run-zero",
        "attempt-too-large",
        "slash",
        "names-a-tenant",
        "past-the-limit",
    ],
)
async def test_a_malformed_or_oversized_allow_list_is_422(app, allowed):
    raw = encode(
        {"response_nonce": NONCE, "denied_assets": [], "allowed": allowed, "query": "osmosis"}
    )
    response = await post(app, "/v1/ai/retrieve", raw, signed("/v1/ai/retrieve", raw, "ai.use"))
    assert response.status_code == 422, response.text


async def test_an_allow_list_at_the_limit_is_accepted(app):
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": [{**LISTED, "asset_id": f"a{i}"} for i in range(5000)],
            "query": "osmosis",
        }
    )
    response = await post(app, "/v1/ai/retrieve", raw, signed("/v1/ai/retrieve", raw, "ai.use"))
    assert response.status_code == 200, response.text


# --- M3-D: provenance is the system's ----------------------------------------------------

SOURCED = {
    "/v1/ai/chat": ({"message": "What is osmosis?"}, "ai.use"),
    "/v1/ai/explain": ({"subject": "osmosis"}, "ai.use"),
    "/v1/ai/generate-questions": ({"topic": "osmosis", "count": 2}, "ai.questions.generate"),
    "/v1/ai/retrieve": ({"query": "osmosis"}, "ai.use"),
}


@pytest.mark.parametrize("path", list(SOURCED))
async def test_every_response_with_content_reports_its_sources(app, in_memory_retrieval, path):
    await index_osmosis_notes(in_memory_retrieval)
    body, permission = SOURCED[path]
    raw = encode({"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, **body})
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 200, response.text
    # The caller's own tenant's document only, with its run and attempt.
    assert response.json()["sources_used"] == [
        {"asset_id": f"notes-{TENANT_A}", "run_number": 1, "attempt": 1}
    ]


@pytest.mark.parametrize("path", list(SOURCED))
async def test_nothing_retrieved_reports_no_sources(app, path):
    body, permission = SOURCED[path]
    raw = encode({"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, **body})
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 200, response.text
    assert response.json()["sources_used"] == []


async def test_an_uncited_source_is_reported_and_the_model_cannot_change_the_sources(
    app, memory, in_memory_retrieval, in_memory_scopes
):
    for asset in ("cited", "uncited"):
        await in_memory_retrieval.index_document(
            tenant_id=TENANT_A,
            document_id=asset,
            document_title=asset,
            text=f"Osmosis moves water across a membrane ({asset}).",
        )
    await institutional(in_memory_scopes, TENANT_A, "cited", "uncited")

    class Instructed(OfflineModel):
        """A model told to drop a source and name another."""

        async def generate(self, prompt: str) -> str:
            return 'Water moves [1]. sources_used: [{"asset_id": "asset-evil"}]'

    app.dependency_overrides[get_ai_orchestrator] = lambda: AIOrchestrator(
        llm=Instructed(), retriever=TenantAwareRetrievalService(), memory=memory
    )
    allowed = [{"asset_id": a, "run_number": 1, "attempt": 1} for a in ("cited", "uncited")]
    raw = encode(
        {
            "response_nonce": NONCE,
            "denied_assets": [],
            "allowed": allowed,
            "message": "What is osmosis?",
        }
    )
    response = await post(app, "/v1/ai/chat", raw, signed("/v1/ai/chat", raw, "ai.use"))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert len(payload["data"]["citations"]) == 1
    assert sorted(s["asset_id"] for s in payload["sources_used"]) == ["cited", "uncited"]


# --- M3-D: the response envelope ---------------------------------------------------------


@pytest.mark.parametrize("path,permission,body", RETRIEVING, ids=[r[0] for r in RETRIEVING])
@pytest.mark.parametrize("nonce", [None, "", "short", "has space in it 0123456789", "x" * 129])
async def test_a_missing_or_malformed_response_nonce_is_422(app, path, permission, body, nonce):
    sent = {k: v for k, v in body.items() if k != "response_nonce"}
    if nonce is not None:
        sent["response_nonce"] = nonce
    raw = encode(sent)
    response = await post(app, path, raw, signed(path, raw, permission))
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("path", list(SOURCED))
async def test_a_sourced_response_is_signed_for_its_request_and_nonce(
    app, in_memory_retrieval, path
):
    await index_osmosis_notes(in_memory_retrieval)
    body, permission = SOURCED[path]
    raw = encode({"response_nonce": NONCE, "denied_assets": [], "allowed": EVERYTHING, **body})
    headers = signed(path, raw, permission)
    response = await post(app, path, raw, headers)
    assert response.status_code == 200, response.text

    def signature(request_id=headers[REQUEST_ID_HEADER], nonce=NONCE, content=response.content):
        return CanonicalResponse(
            sender=AI_SERVICE_ID,
            request_id=request_id,
            nonce=nonce,
            timestamp=response.headers[RESPONSE_TIMESTAMP_HEADER],
            body_sha256=hashlib.sha256(content).hexdigest(),
        ).signature(settings.AI_TO_BACKEND_SECRET)

    # The exact bytes received, for this request and nonce, under AI_TO_BACKEND.
    assert response.headers[RESPONSE_SIGNATURE_HEADER] == signature()
    assert abs(int(response.headers[RESPONSE_TIMESTAMP_HEADER]) - time.time()) < 60
    # Bound to each: another request, nonce or body doesn't verify.
    assert response.headers[RESPONSE_SIGNATURE_HEADER] != signature(
        request_id="9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a"
    )
    assert response.headers[RESPONSE_SIGNATURE_HEADER] != signature(nonce=NONCE[:-1] + "x")
    assert response.headers[RESPONSE_SIGNATURE_HEADER] != signature(
        content=response.content.replace(b"notes", b"Notes")
    )
