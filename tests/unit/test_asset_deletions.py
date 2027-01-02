"""Signed deletion of a document's index (M3-D): only the backend's system
context deletes, only its own tenant's assets, and repeating it is harmless."""

import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.rag.errors import VectorStoreError
from app.core.replay_guard import RedisReplayGuard
from app.core.service_context import ServiceContext
from app.main import create_app
from app.services.rag.index_fence import RETIRED, InMemoryIndexFence, set_index_fence
from tests.signing import TENANT_A, TENANT_B, signed_headers, user_context

REDIS_URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL not set")
PATH = "/v1/ingest/asset-deletions"


@pytest.fixture
async def app():
    guard = RedisReplayGuard.connect(REDIS_URL, timeout=2.0)
    yield create_app(replay_guard=guard)
    await guard.close()


@pytest.fixture
def index():
    fence = InMemoryIndexFence()
    set_index_fence(fence)
    yield fence
    set_index_fence(None)


def system(tenant_id: str = TENANT_A) -> ServiceContext:
    return ServiceContext.system(tenant_id=tenant_id, correlation_id="delete-1")


async def delete(app, body: dict, context: ServiceContext | None = None, signed: bool = True):
    raw = json.dumps(body).encode()
    headers = (
        signed_headers(raw, context=context or system(), target=PATH)
        if signed
        else {"Content-Type": "application/json"}
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai-service") as http:
        return await http.post(PATH, content=raw, headers=headers)


async def test_the_backend_deletes_a_documents_index_and_may_repeat_it(app, index):
    for _ in range(2):
        response = await delete(app, {"asset_id": "asset-1"})
        assert response.status_code == 200, response.text
        assert response.json() == {"asset_id": "asset-1", "removed_chunks": 0}
    assert index.fences == {(TENANT_A, "asset-1"): RETIRED}


async def test_another_tenants_asset_is_refused(app, index):
    await index.raise_fence(tenant_id=TENANT_A, asset_id="asset-1", run_number=1, attempt=1)

    response = await delete(app, {"asset_id": "asset-1"}, context=system(TENANT_B))

    assert response.status_code == 409
    assert index.fences == {(TENANT_A, "asset-1"): (1, 1)}


async def test_a_user_context_cannot_delete_an_index(app, index):
    response = await delete(app, {"asset_id": "asset-1"}, context=user_context())

    assert response.status_code == 403
    assert index.fences == {}


async def test_an_unsigned_request_is_401(app, index):
    assert (await delete(app, {"asset_id": "asset-1"}, signed=False)).status_code == 401
    assert index.fences == {}


@pytest.mark.parametrize("body", [{}, {"asset_id": "a b"}, {"asset_id": "asset-1", "x": 1}])
async def test_a_malformed_request_is_422(app, index, body):
    assert (await delete(app, body)).status_code == 422
    assert index.fences == {}


async def test_an_index_that_cannot_be_written_is_503(app, index, monkeypatch):
    async def down(**_):
        raise VectorStoreError("down", store_type="pgvector")

    monkeypatch.setattr(index, "retire_asset", down)

    assert (await delete(app, {"asset_id": "asset-1"})).status_code == 503
