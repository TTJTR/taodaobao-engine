import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from app.db.models import (
    JobType,
    ProcessStatus,
    SourceFreshness,
    SourcePurpose,
    SourceStatus,
    SourceType,
)


class ImportLinkRequest(BaseModel):
    url: HttpUrl
    purpose: SourcePurpose
    customer_profile_id: uuid.UUID | None = None


class ImportTextRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=50_000)
    content_type: Literal["plain_text", "chat_record", "meeting_transcript"]
    purpose: SourcePurpose
    customer_profile_id: uuid.UUID | None = None


class UpdateSourceRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    purpose: SourcePurpose | None = None
    tags: list[str] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def at_least_one_field(self) -> "UpdateSourceRequest":
        if self.title is None and self.purpose is None and self.tags is None:
            raise ValueError("at least one source field is required")
        return self


class SourceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    customer_profile_id: uuid.UUID | None
    previous_version_id: uuid.UUID | None
    type: SourceType
    purpose: SourcePurpose
    title: str
    content: str | None
    source_url: str | None
    author: str | None
    source_updated_at: datetime | None
    synced_at: datetime | None
    tags: list[str]
    status: SourceStatus
    is_demo: bool
    freshness_status: SourceFreshness
    content_version: int
    created_at: datetime
    updated_at: datetime
    is_deleted: bool
    file_info: dict | None = None

    @field_validator("file_info")
    @classmethod
    def public_file_metadata(cls, value):
        return {k: v for k, v in value.items() if k != "_docling_chunks"} if value else value


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: JobType
    target_id: uuid.UUID
    status: ProcessStatus
    stage: str
    error_code: str | None
    error_summary: str | None
    retry_count: int
    created_at: datetime
    updated_at: datetime
    is_deleted: bool
    finished_at: datetime | None
