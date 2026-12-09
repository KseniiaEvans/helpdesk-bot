"""Request and response models of the HTTP API (visible in /docs)."""
import uuid

from pydantic import BaseModel, Field

class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None

class ChatOut(BaseModel):
    request_id: uuid.UUID
    content: str
    tool: str | None = None
    latency_ms: int | None = None
    prompt_version: str | None = None

class PromptOut(BaseModel):
    name: str
    version: str
    active: bool

class RejectIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
