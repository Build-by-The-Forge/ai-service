from app.core.rag.contracts import AllowList
from app.services.rag.evidence import Evidence
from app.services.rag.retrieval import Retrieved, RetrievalService


class TenantAwareRetrievalService(RetrievalService):
    def __init__(self, retriever: RetrievalService | None = None):
        self.retriever = retriever or RetrievalService()

    async def retrieve(
        self, query: str, denied_assets: frozenset[str], allowed: AllowList = None
    ) -> Retrieved:
        # Delegate to RetrievalService, which scopes search to the verified request tenant.
        return await self.retriever.retrieve(query, denied_assets, allowed=allowed)

    async def evidence(
        self, query: str, denied_assets: frozenset[str], allowed: AllowList = None
    ) -> Evidence:
        return await self.retriever.evidence(query, denied_assets, allowed=allowed)
