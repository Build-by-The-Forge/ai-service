from fastapi import APIRouter, Depends

from app.core.service_call import signed_user_call_with
from app.core.signed_response import signed_response
from app.core.service_signature_v1 import VerifiedCall
from app.schemas.ai import GeneratedQuestionsResponse, GenerateQuestionsRequest
from app.services.ai.dependencies import get_ai_orchestrator
from app.services.ai.gateway_llm import invocation_context
from app.services.ai.orchestrator import AIOrchestrator

router = APIRouter()


@router.post("/generate-questions", response_model=GeneratedQuestionsResponse)
async def generate_questions(
    body: GenerateQuestionsRequest,
    call: VerifiedCall = Depends(signed_user_call_with("ai.questions.generate")),
    orchestrator: AIOrchestrator = Depends(get_ai_orchestrator),
):
    result = await orchestrator.generate_questions(
        body.topic,
        frozenset(body.denied_assets),
        allowed=body.allow_list,
        count=body.count,
        difficulty=body.difficulty,
        question_type=body.question_type,
        invocation=invocation_context(call, "generate_questions"),
    )

    sources_used = result.pop("sources_used")
    payload = GeneratedQuestionsResponse(
        data=result, message="Questions generated", sources_used=sources_used
    )
    return signed_response(call, body.response_nonce, payload)
