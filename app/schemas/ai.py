"""Request bodies of the signed AI routes under /v1/ai (design B.4, B.5).

None of them has a tenant, user, membership or role field: identity reaches
AI-service only in the signed context. Unknown fields are rejected (422), so a
body that tries to name a tenant or user fails instead of being ignored (C29).
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.rag.contracts import AllowList
from app.core.service_signature_v1 import RESPONSE_NONCE_PATTERN
from app.schemas.ingest import ASSET_ID_PATTERN
from app.schemas.tree import TreeNode

MAX_MESSAGE_CHARS = 4000
MAX_QUESTION_COUNT = 50
MAX_TITLE_CHARS = 300
MAX_TREE_TOPICS = 200
MAX_MEMORY_TOPIC_CHARS = 255
MAX_MEMORY_QUERY_TOPICS = 50
MAX_MEMORY_OBSERVATIONS = 200
# The backend refuses a tenant's retrieving calls when its list passes the
# configured size, starting at 1,000 (M3-D), so a longer list never arrives.
MAX_DENIED_ASSETS = 1000
# The most versions one request may allow (M4), the backend's MAX_ALLOWED. It
# refuses a longer list rather than cut it short, so a longer one never arrives.
MAX_ALLOWED = 5000
# A tutor turn sees at most this many of the student's earlier questions (M3-F T1).
MAX_EARLIER_QUESTIONS = 3
# The largest run or attempt the index's columns hold.
MAX_INDEX_NUMBER = 2**31 - 1


class SignedAIRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


DeniedAssetId = Annotated[str, Field(pattern=ASSET_ID_PATTERN)]


class AllowedVersion(SignedAIRequest):
    """One document version the backend lets this request use."""

    asset_id: str = Field(pattern=ASSET_ID_PATTERN)
    run_number: int = Field(ge=1, le=MAX_INDEX_NUMBER)
    attempt: int = Field(ge=1, le=MAX_INDEX_NUMBER)


class RetrievingRequest(SignedAIRequest):
    """A call that retrieves course material (M3-D immediate denial).

    ``denied_assets`` lists the documents the backend has lowered and the
    AI service hasn't acknowledged yet; they are excluded before ranking,
    whatever their stored scope. Absence never means none, so the field
    is required and an empty list must be sent explicitly.

    ``allowed`` (M4) narrows retrieval to exactly these versions, and with it
    a personal document can be returned; an empty list returns nothing. It is
    optional until the backend sends it on every call.

    ``response_nonce`` is the single-use nonce the backend issued for this
    request. The response signature covers it, and the backend accepts one
    response per nonce, once."""

    denied_assets: list[DeniedAssetId] = Field(..., max_length=MAX_DENIED_ASSETS)
    response_nonce: str = Field(..., pattern=RESPONSE_NONCE_PATTERN)
    allowed: list[AllowedVersion] | None = Field(default=None, max_length=MAX_ALLOWED)

    @property
    def allow_list(self) -> AllowList:
        if self.allowed is None:
            return None
        return frozenset((v.asset_id, v.run_number, v.attempt) for v in self.allowed)


class ChatRequest(RetrievingRequest):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


Question = Annotated[str, Field(min_length=1, max_length=MAX_MESSAGE_CHARS)]


class TutorTurnRequest(RetrievingRequest):
    """One turn of an AI Tutor conversation (M3-F). The backend owns the
    conversation: no conversation, turn or idempotency field exists here.

    ``earlier_questions`` are the student's own earlier questions in the
    conversation, oldest first, never earlier answers: an answer is
    source-derived, and carrying one into a new turn would let a document
    shape it without being in its ``sources_used``. They reach the prompt
    only; retrieval runs on ``message`` alone."""

    message: Question
    earlier_questions: list[Question] = Field(
        default_factory=list, max_length=MAX_EARLIER_QUESTIONS
    )


class ExplainRequest(RetrievingRequest):
    subject: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


Difficulty = Literal["easy", "medium", "hard"]
QuestionType = Literal["mcq", "true_false"]


class GenerateQuestionsRequest(RetrievingRequest):
    topic: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    count: int = Field(default=5, ge=1, le=MAX_QUESTION_COUNT)
    difficulty: Difficulty = "medium"
    question_type: QuestionType = "mcq"


class RetrieveRequest(RetrievingRequest):
    query: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class TreeGenerateRequest(SignedAIRequest):
    course_title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    topics: list[str] = Field(max_length=MAX_TREE_TOPICS)


class ReadStartRequest(SignedAIRequest):
    root: TreeNode


MemoryTopic = Annotated[str, Field(min_length=1, max_length=MAX_MEMORY_TOPIC_CHARS)]


class MemoryQueryRequest(SignedAIRequest):
    topics: list[MemoryTopic] | None = Field(default=None, max_length=MAX_MEMORY_QUERY_TOPICS)


class MemoryObservation(SignedAIRequest):
    topic: MemoryTopic
    correct: bool


class MemorySource(SignedAIRequest):
    kind: str = Field(min_length=1, max_length=50)
    id: str = Field(min_length=1, max_length=255)


class MemoryUpsertRequest(SignedAIRequest):
    observations: list[MemoryObservation] = Field(min_length=1, max_length=MAX_MEMORY_OBSERVATIONS)
    # With an ID, a repeat changes nothing. Without one, each call counts.
    event_id: str | None = Field(default=None, min_length=1, max_length=255)
    source: MemorySource | None = None


# --- Responses (M5): the `data` of each route, so OpenAPI is the contract --------------


class Citation(BaseModel):
    """A course passage an answer cites as [number] (P3-5)."""

    number: int
    chunk_id: str
    document_id: str
    page_start: int | None = None
    page_end: int | None = None
    # M3-F: the cited passage's text, and the document version it came from.
    excerpt: str
    run_number: int
    attempt: int


class ChatData(BaseModel):
    answer: str
    # False when the course material does not cover the question: the answer
    # is then the fixed "not covered" reply, never an ungrounded claim.
    grounded: bool = False
    # Only the passages the answer cites, as citations (G-18). Retrieved
    # passages it did not cite, and learning memory, are never returned.
    citations: list[Citation] = Field(default_factory=list)


class TutorTurnData(BaseModel):
    """A turn's answer. Only the passages the answer cites are returned, as
    structured citations; the answer text carries their [n] markers and
    nothing else of them. No uncited passage and no memory is returned."""

    answer: str
    # False: the fixed "not covered" reply, with no citations.
    grounded: bool
    citations: list[Citation]


class ExplainData(BaseModel):
    explanation: str
    grounded: bool = False
    citations: list[Citation] = Field(default_factory=list)


class GeneratedOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)
    is_correct: bool


class GeneratedQuestion(BaseModel):
    """One generated question in the backend's question shape (M5 design §3).
    Anything the model returns that breaks these rules is discarded."""

    model_config = ConfigDict(extra="forbid")

    question_type: QuestionType
    prompt: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    options: list[GeneratedOption]
    explanation: str | None = Field(default=None, max_length=MAX_MESSAGE_CHARS)
    difficulty: Difficulty
    # The numbered course passages the question comes from (P3-5); a
    # question without valid sources is discarded (question_checks).
    sources: list[int] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def _options_fit_the_type(self) -> "GeneratedQuestion":
        if sum(option.is_correct for option in self.options) != 1:
            raise ValueError("exactly one option must be correct")
        if self.question_type == "true_false":
            if sorted(option.text for option in self.options) != ["False", "True"]:
                raise ValueError("true_false options must be exactly True and False")
        elif not 2 <= len(self.options) <= 6:
            raise ValueError("mcq needs 2 to 6 options")
        if len({option.text.strip().lower() for option in self.options}) != len(self.options):
            raise ValueError("options must be distinct")
        return self


class GeneratedQuestionsData(BaseModel):
    questions: list[GeneratedQuestion]
    discarded: int
    # False when the course material has nothing on the topic (no questions).
    grounded: bool = True
    # Of the discarded, those rejected by the support checks, by reason.
    rejected: dict[str, int] = Field(default_factory=dict)


class _Envelope(BaseModel):
    success: bool = True
    message: str = ""


class SourceUsedItem(BaseModel):
    """One document version retrieval returned for the request (M3-D)."""

    asset_id: str
    run_number: int
    attempt: int


class _SourcedEnvelope(_Envelope):
    """A response with generated or retrieved content. ``sources_used`` is
    every document version retrieval returned for it, cited or not, built
    by the retrieval recorder and never by the model. Required: the
    backend treats a response without it as failed."""

    sources_used: list[SourceUsedItem]


class ChatResponse(_SourcedEnvelope):
    data: ChatData


class TutorTurnResponse(_SourcedEnvelope):
    data: TutorTurnData


class ExplainResponse(_SourcedEnvelope):
    data: ExplainData


class GeneratedQuestionsResponse(_SourcedEnvelope):
    data: GeneratedQuestionsData


class MemoryItem(BaseModel):
    topic: str
    mastery_score: float
    attempts: int


class MemoryData(BaseModel):
    items: list[MemoryItem]


class MemoryResponse(_Envelope):
    data: MemoryData


class RetrievedItem(BaseModel):
    text: str
    chunk_id: str | None = None
    document_title: str | None = None
    course_code: str | None = None
    hybrid_score: float | None = None
    rank: int | None = None
    provenance: dict | None = None


class RetrieveResponse(_SourcedEnvelope):
    data: list[RetrievedItem]


class TreeResponse(_Envelope):
    data: TreeNode


class ReadPathResponse(_Envelope):
    data: list[TreeNode]
