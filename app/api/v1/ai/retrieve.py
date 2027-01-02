from fastapi import APIRouter, Depends

from app.core.service_call import signed_user_call_with
from app.core.signed_response import signed_response
from app.core.service_signature_v1 import VerifiedCall
from app.schemas.ai import RetrieveRequest, RetrieveResponse
from app.services.ai.tenanted_retriever import TenantAwareRetrievalService

router = APIRouter()


async def get_tenant_aware_retriever() -> TenantAwareRetrievalService:
    return TenantAwareRetrievalService()


@router.post("/retrieve", response_model=RetrieveResponse)
async def retrieve(
    body: RetrieveRequest,
    call: VerifiedCall = Depends(signed_user_call_with("ai.use")),
    retriever: TenantAwareRetrievalService = Depends(get_tenant_aware_retriever),
):
    # Scoped to the verified tenant only (the request scope).
    found = await retriever.retrieve(
        body.query, frozenset(body.denied_assets), allowed=body.allow_list
    )

    # Validated from the plain items, as the other routes' data is.
    payload = RetrieveResponse.model_validate(
        {
            "data": found.items,
            "message": "Retrieval successful",
            "sources_used": [s.as_dict() for s in found.sources_used],
        }
    )
    return signed_response(call, body.response_nonce, payload)
