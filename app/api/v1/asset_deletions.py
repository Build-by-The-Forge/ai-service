"""Signed deletion of a document's index (M3-D, G-32), mounted at /v1/ingest.

Only the backend asks, on its own authority (a system context), after it has
deleted the document. The chunks go and the asset's fence closes for good, so
no attempt still running can index it again. Repeating the call succeeds.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.rag.errors import VectorStoreError
from app.core.service_call import signed_system_call
from app.core.service_signature_v1 import VerifiedCall
from app.schemas.ingest import AssetDeletionRequest, AssetDeletionResponse
from app.services.rag.index_fence import IndexFencePort, get_index_fence
from app.services.rag.scopes import AssetHeldByAnotherTenantError

logger = logging.getLogger(__name__)
router = APIRouter()


async def asset_index() -> IndexFencePort:
    return get_index_fence()


@router.post(
    "/asset-deletions",
    response_model=AssetDeletionResponse,
    summary="Delete a document's index",
    description=(
        "Signed backend-only. Removes the asset's chunks and refuses every later index write "
        "for it. 409 if another tenant holds the asset."
    ),
)
async def delete_asset(
    body: AssetDeletionRequest,
    call: VerifiedCall = Depends(signed_system_call),
    index: IndexFencePort = Depends(asset_index),
) -> AssetDeletionResponse:
    try:
        removed = await index.retire_asset(tenant_id=call.context.tenant_id, asset_id=body.asset_id)
    except AssetHeldByAnotherTenantError as exc:
        logger.warning(
            "deletion refused: asset held by another tenant tenant=%s asset=%s",
            call.context.tenant_id,
            body.asset_id,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="asset belongs to another tenant"
        ) from exc
    except VectorStoreError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="service temporarily unavailable",
        ) from exc
    logger.info(
        "asset index deleted tenant=%s asset=%s chunks=%d",
        call.context.tenant_id,
        body.asset_id,
        removed,
    )
    return AssetDeletionResponse(asset_id=body.asset_id, removed_chunks=removed)
