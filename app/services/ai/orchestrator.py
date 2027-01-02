from app.core.rag.contracts import AllowList
from app.core.learning_memory_gate import LearningMemoryDisabled
from app.core.models.contracts import ModelInvocationContext
from app.core.prompt_builder import PromptBuilder
from app.services.ai.gateway_llm import ModelCaller
from app.services.generation.structured_questions import StructuredQuestionGenerator
from app.services.memory.memory_service import MemoryService
from app.services.rag.evidence import Evidence, GroundedAnswer, check_grounded
from app.services.rag.retrieval import RetrievalService


class AIOrchestrator:
    def __init__(self, llm: ModelCaller, retriever: RetrievalService, memory: MemoryService):
        self.llm = llm
        self.retriever = retriever
        self.memory = memory
        self.prompts = PromptBuilder()

    async def chat(
        self,
        user_id: str,
        question: str,
        denied_assets: frozenset[str],
        invocation: ModelInvocationContext | None = None,
        allowed: AllowList = None,
    ):
        try:
            user_memory = await self.memory.get_user_memory(user_id)
        except LearningMemoryDisabled:
            # Expected while the gate is closed: chat continues without memory.
            user_memory = []

        memory_items = []
        for memory in user_memory:
            if hasattr(memory, "topic") and hasattr(memory, "mastery_score"):
                memory_items.append(f"{memory.topic}: mastery={memory.mastery_score}")
            elif isinstance(memory, dict):
                topic = memory.get("topic", "unknown")
                mastery_score = memory.get("mastery_score", 0.0)
                memory_items.append(f"{topic}: mastery={mastery_score}")

        memory_text = "\n".join(memory_items)

        evidence = await self.retriever.evidence(question, denied_assets, allowed=allowed)
        answer = await self._grounded(
            evidence,
            "chat_tutor",
            capability="chat",
            invocation=invocation,
            context=evidence.prompt_block(),
            question=question,
            memory=memory_text,
        )

        return {
            "answer": answer.text,
            "grounded": answer.grounded,
            "citations": answer.citations,
            "sources_used": [s.as_dict() for s in evidence.sources_used],
        }

    async def tutor_turn(
        self,
        question: str,
        earlier_questions: list[str],
        denied_assets: frozenset[str],
        invocation: ModelInvocationContext | None = None,
        allowed: AllowList = None,
    ):
        """One AI Tutor conversation turn (M3-F). Stateless: nothing of the
        turn is kept, and learning memory is neither read nor written.
        Retrieval runs on the question alone; the earlier questions reach
        the prompt only. Only cited passages are returned, as citations."""
        evidence = await self.retriever.evidence(question, denied_assets, allowed=allowed)
        answer = await self._grounded(
            evidence,
            "tutor_turn",
            capability="chat",
            invocation=invocation,
            # No document identifier reaches the model, so none reaches the answer.
            context=evidence.anonymous_prompt_block(),
            question=question,
            earlier_questions=earlier_questions,
        )
        return {
            "answer": answer.text,
            "grounded": answer.grounded,
            "citations": answer.citations,
            "sources_used": [s.as_dict() for s in evidence.sources_used],
        }

    async def explain(
        self,
        subject: str,
        denied_assets: frozenset[str],
        invocation: ModelInvocationContext | None = None,
        allowed: AllowList = None,
    ):
        evidence = await self.retriever.evidence(subject, denied_assets, allowed=allowed)
        answer = await self._grounded(
            evidence,
            "explain",
            capability="explain",
            invocation=invocation,
            context=evidence.prompt_block(),
            subject=subject,
        )
        return {
            "explanation": answer.text,
            "grounded": answer.grounded,
            "citations": answer.citations,
            "sources_used": [s.as_dict() for s in evidence.sources_used],
        }

    async def _grounded(
        self,
        evidence: Evidence,
        template: str,
        *,
        capability: str,
        invocation: ModelInvocationContext | None,
        **fields,
    ) -> GroundedAnswer:
        """The model answers from the evidence, or not at all: with no
        passages it is not asked, and an answer that does not cite the
        passages it was given is replaced (check_grounded)."""
        if not evidence.passages:
            return check_grounded("", evidence)
        prompt = self.prompts.build(name=template, **fields)
        with self.llm.for_capability(capability, invocation) as llm:
            text = await llm.generate(prompt["system"] + "\n" + prompt["user"])
        return check_grounded(text, evidence)

    async def generate_questions(
        self,
        topic: str,
        denied_assets: frozenset[str],
        count: int = 5,
        difficulty: str = "medium",
        question_type: str = "mcq",
        invocation: ModelInvocationContext | None = None,
        allowed: AllowList = None,
    ):
        with self.llm.for_capability("generate_questions", invocation) as llm:
            result = await StructuredQuestionGenerator(llm, self.retriever).generate(
                topic,
                denied_assets=denied_assets,
                allowed=allowed,
                count=count,
                difficulty=difficulty,
                question_type=question_type,
            )
        return {
            "questions": [q.model_dump() for q in result.questions],
            "discarded": result.discarded,
            "grounded": result.grounded,
            "rejected": result.rejected,
            "sources_used": [s.as_dict() for s in result.sources_used],
        }
