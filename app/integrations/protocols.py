from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from app.schemas.intelligence_provider import (
    EnrichmentJobAccepted,
    EnrichmentJobRequest,
    EnrichmentJobResult,
    EnrichmentJobStatus,
)
from app.schemas.search_provider import SearchDiscoveryResult

DocumentLocation = dict[str, Any]


@dataclass(frozen=True, slots=True)
class DocumentNode:
    text: str
    node_type: Literal["paragraph", "table", "heading"]
    location: DocumentLocation


@dataclass(frozen=True, slots=True)
class DocumentIR:
    nodes: tuple[DocumentNode, ...]
    parser_name: str
    parser_version: str
    schema_version: str = "document-ir-v1"
    warnings: tuple[str, ...] = ()
    unreadable_pages: tuple[int, ...] = ()
    page_count: int | None = None
    image_pages: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "parser_name": self.parser_name,
            "parser_version": self.parser_version,
            "warnings": list(self.warnings),
            "unreadable_pages": list(self.unreadable_pages),
            "page_count": self.page_count,
            "image_pages": list(self.image_pages),
            "nodes": [
                {"text": node.text, "node_type": node.node_type, "location": node.location}
                for node in self.nodes
            ],
        }


@runtime_checkable
class DocumentParserAdapter(Protocol):
    parser_name: str
    parser_version: str

    def parse(
        self,
        source: bytes | Path,
        mime_type: str,
        *,
        filename: str | None = None,
    ) -> DocumentIR: ...


@runtime_checkable
class IntelligenceProvider(Protocol):
    provider_name: str

    async def submit_job(self, request: EnrichmentJobRequest) -> EnrichmentJobAccepted: ...

    async def get_job_status(self, provider_job_id: str) -> EnrichmentJobStatus: ...

    async def fetch_results(self, provider_job_id: str) -> EnrichmentJobResult: ...

    async def cancel_job(self, provider_job_id: str) -> None: ...


@runtime_checkable
class SearchProvider(Protocol):
    provider_name: str

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        language: str = "zh-CN",
        country: str | None = "CN",
    ) -> SearchDiscoveryResult: ...


@dataclass(frozen=True, slots=True)
class FeishuUserInfo:
    feishu_user_id: str
    name: str
    avatar: str | None = None
    tenant_key: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FeishuCollaborator:
    feishu_user_id: str
    name: str
    permission: str | None = None
    is_owner: bool = False


@dataclass(frozen=True, slots=True)
class FeishuDocument:
    title: str
    content: str
    author: str
    source_url: str
    source_updated_at: str | None = None
    collaborators: tuple[FeishuCollaborator, ...] = ()


@dataclass(frozen=True, slots=True)
class FeishuCreatedDocument:
    document_id: str
    url: str


@dataclass(frozen=True, slots=True)
class FeishuCreatedGroup:
    chat_id: str


@dataclass(frozen=True, slots=True)
class FeishuBitable:
    app_token: str
    table_id: str
    url: str


@dataclass(frozen=True, slots=True)
class FeishuResource:
    token: str
    title: str
    resource_type: str
    url: str
    owner_name: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FeishuTokenInfo:
    access_token: str
    refresh_token: str | None
    expires_at: datetime


@runtime_checkable
class FeishuAdapter(Protocol):
    def get_authorization_url(self, state: str, redirect_uri: str) -> str: ...

    async def exchange_code(self, code: str, redirect_uri: str) -> FeishuUserInfo: ...

    async def refresh_access_token(self, refresh_token: str) -> FeishuTokenInfo: ...

    async def fetch_document(self, url: str, access_token: str | None = None) -> FeishuDocument: ...

    async def list_resources(
        self,
        resource_type: str,
        access_token: str | None,
        page_token: str | None = None,
    ) -> tuple[list[FeishuResource], str | None]: ...

    async def create_document(
        self, title: str, content: dict[str, Any], access_token: str | None
    ) -> FeishuCreatedDocument: ...

    async def create_group(
        self,
        name: str,
        member_ids: list[str],
        access_token: str | None,
        idempotency_key: str | None = None,
    ) -> FeishuCreatedGroup: ...

    async def send_group_message(
        self,
        chat_id: str,
        content: dict[str, Any],
        access_token: str | None,
        idempotency_key: str | None = None,
    ) -> str: ...

    async def create_bitable(
        self, name: str, access_token: str | None
    ) -> FeishuBitable: ...

    async def append_bitable_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        access_token: str | None,
    ) -> int: ...


@runtime_checkable
class LLMAdapter(Protocol):
    async def complete_json(
        self,
        messages: list[dict[str, str]],
        response_schema: dict[str, Any],
    ) -> dict[str, Any]: ...
