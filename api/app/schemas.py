from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import MAX_PROVIDER_KEY_CHARS


class AuthCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=8, max_length=1024)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    created_at: datetime


class ThreadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=100)


class ThreadOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    status: str
    document_count: int
    last_activity_at: datetime
    created_at: datetime
    updated_at: datetime


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    thread_id: UUID
    file_name: str
    file_size: int
    file_type: str
    title: str
    status: str
    embedding_model: str | None
    chunk_count: int
    error_message: str | None
    created_at: datetime
    updated_at: datetime


class MessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=8000)


class SourceOut(BaseModel):
    chunk_id: UUID
    document_id: UUID
    file_name: str
    content: str
    similarity: float


class MessageOut(BaseModel):
    id: UUID
    role: str
    content: str
    created_at: datetime
    sources: list[SourceOut]


class LlmProviderStatus(BaseModel):
    configured: bool


class LlmSettingsOut(BaseModel):
    openai: LlmProviderStatus
    xai: LlmProviderStatus
    anthropic: LlmProviderStatus
    chat_provider: str
    chat_models: dict[str, str]


class LlmSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    openai_api_key: str | None = Field(default=None, max_length=MAX_PROVIDER_KEY_CHARS)
    xai_api_key: str | None = Field(default=None, max_length=MAX_PROVIDER_KEY_CHARS)
    anthropic_api_key: str | None = Field(default=None, max_length=MAX_PROVIDER_KEY_CHARS)
    chat_provider: str | None = None


class CreateMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_message: MessageOut
    assistant_message: MessageOut
