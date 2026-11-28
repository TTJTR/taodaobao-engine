import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.errors import AppError, ErrorCode
from app.integrations.protocols import (
    FeishuBitable,
    FeishuCollaborator,
    FeishuCreatedDocument,
    FeishuCreatedGroup,
    FeishuDocument,
    FeishuResource,
    FeishuTokenInfo,
    FeishuUserInfo,
)


class MockFeishuAdapter:
    def __init__(self, public_base_url: str) -> None:
        self.public_base_url = public_base_url.rstrip("/")

    def get_authorization_url(self, state: str, redirect_uri: str) -> str:
        query = urlencode({"code": "mock-code", "state": state})
        return f"{redirect_uri}?{query}"

    async def exchange_code(self, code: str, redirect_uri: str) -> FeishuUserInfo:
        del redirect_uri
        if code != "mock-code":
            raise ValueError("invalid mock authorization code")
        return FeishuUserInfo(
            feishu_user_id="mock_user_001",
            name="演示售前顾问",
            avatar=None,
        )

    async def refresh_access_token(self, refresh_token: str) -> FeishuTokenInfo:
        del refresh_token
        return FeishuTokenInfo(
            access_token="mock-access-token",
            refresh_token="mock-refresh-token",
            expires_at=datetime.now(UTC) + timedelta(hours=2),
        )

    async def fetch_document(self, url: str, access_token: str | None = None) -> FeishuDocument:
        del access_token
        return FeishuDocument(
            title="A 客户智能质检项目会议纪要",
            content=(
                "# 客户背景\n"
                "A 客户是一家快消零售企业。\n\n"
                "# 当前问题\n"
                "客户希望两周内上线不依赖专用硬件的门店质检方案。\n\n"
                "# 约束\n"
                "现有摄像头需要复用，试点阶段预算有限，结果需要人工复核。"
            ),
            author="演示方案团队",
            source_url=url,
            source_updated_at="2026-08-06T00:00:00Z",
        )

    async def create_document(
        self, title: str, content: dict[str, Any], access_token: str | None
    ) -> FeishuCreatedDocument:
        del content, access_token
        document_id = f"mock-doc-{uuid.uuid4()}"
        return FeishuCreatedDocument(
            document_id=document_id,
            url=f"{self.public_base_url}/mock/feishu/documents/{document_id}",
        )

    async def list_resources(
        self,
        resource_type: str,
        access_token: str | None,
        page_token: str | None = None,
    ) -> tuple[list[FeishuResource], str | None]:
        del access_token, page_token
        token = "mock-minute-001" if resource_type == "minute" else "mock-doc-001"
        url_kind = "minutes" if resource_type == "minute" else "docx"
        return (
            [
                FeishuResource(
                    token=token,
                    title="模拟妙记" if resource_type == "minute" else "模拟飞书文档",
                    resource_type=resource_type,
                    url=f"https://example.feishu.cn/{url_kind}/{token}",
                    owner_name="演示售前顾问",
                    updated_at=datetime.now(UTC),
                )
            ],
            None,
        )

    async def create_group(
        self,
        name: str,
        member_ids: list[str],
        access_token: str | None,
        idempotency_key: str | None = None,
    ) -> FeishuCreatedGroup:
        del name, member_ids, access_token, idempotency_key
        return FeishuCreatedGroup(chat_id=f"mock-chat-{uuid.uuid4()}")

    async def send_group_message(
        self,
        chat_id: str,
        content: dict[str, Any],
        access_token: str | None,
        idempotency_key: str | None = None,
    ) -> str:
        del chat_id, content, access_token, idempotency_key
        return f"mock-message-{uuid.uuid4()}"

    async def create_bitable(
        self, name: str, access_token: str | None
    ) -> FeishuBitable:
        del name, access_token
        token = f"mock-base-{uuid.uuid4()}"
        return FeishuBitable(token, "mock-table", f"{self.public_base_url}/mock/{token}")

    async def append_bitable_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        access_token: str | None,
    ) -> int:
        del app_token, table_id, access_token
        return len(records)


class FeishuRefreshRejected(RuntimeError):
    pass


class ManagedFeishuToken(str):
    def __new__(cls, token, resolve):
        value = super().__new__(cls, token)
        value.resolve = resolve
        return value


class LiveFeishuAdapter:
    authorization_endpoint = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
    token_endpoint = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
    user_info_endpoint = "https://open.feishu.cn/open-apis/authen/v1/user_info"
    api_base = "https://open.feishu.cn/open-apis"

    tenant_token_endpoint = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    request_timeout = 15.0

    def __init__(
        self, app_id: str, app_secret: str, *, scopes: list[str] | None = None
    ) -> None:
        if not app_id or not app_secret:
            raise ValueError("Feishu app_id and app_secret are required in live mode")
        self.app_id = app_id
        self.app_secret = app_secret
        self.scopes = list(dict.fromkeys(scopes or ["offline_access"]))
        self.degraded = False
        self._tenant_access_token: str | None = None
        self._tenant_token_expires_at: datetime | None = None

    def get_authorization_url(self, state: str, redirect_uri: str) -> str:
        query = urlencode(
            {
                "client_id": self.app_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": " ".join(self.scopes),
                "state": state,
            }
        )
        return f"{self.authorization_endpoint}?{query}"

    async def exchange_code(self, code: str, redirect_uri: str) -> FeishuUserInfo:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token_response = await self._send(client, 'POST', self.token_endpoint,
                json={
                    "grant_type": "authorization_code",
                    "client_id": self.app_id,
                    "client_secret": self.app_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
            )
            token_response.raise_for_status()
            token_payload: dict[str, Any] = token_response.json()
            self._raise_oauth_error(token_payload)
            access_token = token_payload.get("access_token") or token_payload.get("data", {}).get(
                "access_token"
            )
            if not access_token:
                raise RuntimeError("Feishu token response did not include access_token")

            user_response = await self._send(client, 'GET', self.user_info_endpoint,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            user_response.raise_for_status()
            payload: dict[str, Any] = user_response.json()
            self._raise_api_error(payload)
            user_data = payload.get("data", payload)

        feishu_user_id = user_data.get("open_id") or user_data.get("user_id")
        if not feishu_user_id or not user_data.get("name"):
            raise RuntimeError("Feishu user response was missing required fields")
        return FeishuUserInfo(
            feishu_user_id=str(feishu_user_id),
            name=str(user_data["name"]),
            avatar=user_data.get("avatar_url") or user_data.get("avatar_big"),
            tenant_key=user_data.get("tenant_key"),
            access_token=str(access_token),
            refresh_token=token_payload.get("refresh_token")
            or token_payload.get("data", {}).get("refresh_token"),
            expires_at=datetime.now(UTC)
            + timedelta(
                seconds=int(
                    token_payload.get("expires_in")
                    or token_payload.get("data", {}).get("expires_in")
                    or 7200
                )
            ),
        )

    async def refresh_access_token(self, refresh_token: str) -> FeishuTokenInfo:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await self._send(client, 'POST', self.token_endpoint,
                json={
                    "grant_type": "refresh_token",
                    "client_id": self.app_id,
                    "client_secret": self.app_secret,
                    "refresh_token": refresh_token,
                },
            )
            try:
                payload: dict[str, Any] = response.json()
            except ValueError:
                response.raise_for_status()
                raise
            if (
                str(payload.get("code")) in {"20010", "20026", "20037", "20073"}
                or payload.get("error") == "invalid_grant"
            ):
                raise FeishuRefreshRejected("飞书授权已失效，请重新授权")
            response.raise_for_status()
            self._raise_oauth_error(payload)
        data = payload.get("data", payload)
        access_token = data.get("access_token")
        if not access_token and not isinstance(access_token, ManagedFeishuToken):
            raise RuntimeError("Feishu refresh response omitted access_token")
        return FeishuTokenInfo(
            access_token=str(access_token),
            refresh_token=data.get("refresh_token") or refresh_token,
            expires_at=datetime.now(UTC) + timedelta(seconds=int(data.get("expires_in") or 7200)),
        )

    async def fetch_document(self, url: str, access_token: str | None = None) -> FeishuDocument:
        token = self._require_access_token(access_token)
        minute_id = self._minute_id(url)
        if minute_id:
            return await self._fetch_minute(url, minute_id, token)
        wiki_node_token = self._wiki_node_token(url)
        document_id = (
            await self._resolve_wiki_document_id(wiki_node_token, token)
            if wiki_node_token
            else self._document_id(url)
        )
        metadata_payload = await self._request(
            "GET",
            f"/docx/v1/documents/{document_id}",
            token,
        )
        content_payload = await self._request(
            "GET",
            f"/docx/v1/documents/{document_id}/raw_content",
            token,
        )
        document = metadata_payload.get("data", {}).get("document", {})
        data = content_payload.get("data", {})
        collaborators = await self._document_collaborators(document_id, token)
        owners = [item.name for item in collaborators if item.is_owner]
        visible_authors = owners or [item.name for item in collaborators]
        return FeishuDocument(
            title=str(document.get("title") or f"Feishu document {document_id}"),
            content=str(data.get("content") or ""),
            author="、".join(dict.fromkeys(visible_authors)) or "飞书文档",
            source_url=url,
            source_updated_at=None,
            collaborators=collaborators,
        )

    async def _document_collaborators(
        self, document_id: str, access_token: str
    ) -> tuple[FeishuCollaborator, ...]:
        """Read visible human collaborators without making document import depend on it.

        Feishu allows a document owner to hide the collaborator list. In that case the
        document remains importable and the expert workflow falls back to the requester.
        """
        try:
            payload = await self._request(
                "GET",
                f"/drive/v1/permissions/{document_id}/members",
                access_token,
                params={"type": "docx", "fields": "name,type,avatar"},
            )
        except (httpx.HTTPError, RuntimeError):
            return ()
        data = payload.get("data", {})
        raw_items = data.get("items") or data.get("members") or []
        current_user_id: str | None = None
        current_user_name: str | None = None
        if any(not str(item.get("name") or "").strip() for item in raw_items):
            current_user_id, current_user_name = await self._current_user_identity(access_token)
        result: list[FeishuCollaborator] = []
        seen: set[str] = set()
        restricted_name_index = 0
        for item in raw_items:
            member_type = str(item.get("member_type") or item.get("type") or "")
            member_id = str(
                item.get("member_id")
                or item.get("open_id")
                or item.get("user_id")
                or ""
            )
            name = str(item.get("name") or "").strip()
            if member_type not in {"openid", "user", ""} or not member_id:
                continue
            if member_id in seen:
                continue
            seen.add(member_id)
            if not name and member_id == current_user_id and current_user_name:
                name = f"{current_user_name}（当前授权用户）"
            elif not name:
                restricted_name_index += 1
                name = f"文档协作者{restricted_name_index}（姓名受限）"
            permission = str(item.get("perm") or item.get("permission") or "") or None
            result.append(
                FeishuCollaborator(
                    feishu_user_id=member_id,
                    name=name,
                    permission=permission,
                    is_owner=bool(item.get("is_owner") or permission == "full_access"),
                )
            )
        return tuple(result)

    async def _current_user_identity(
        self, access_token: str
    ) -> tuple[str | None, str | None]:
        """Resolve the signed-in user without requiring contact-directory scopes."""
        try:
            payload = await self._request(
                "GET",
                "/authen/v1/user_info",
                access_token,
            )
        except (httpx.HTTPError, RuntimeError):
            return None, None
        data = payload.get("data", payload)
        user_id = data.get("open_id") or data.get("user_id")
        name = str(data.get("name") or "").strip()
        return (str(user_id) if user_id else None, name or None)

    async def list_resources(
        self,
        resource_type: str,
        access_token: str | None,
        page_token: str | None = None,
    ) -> tuple[list[FeishuResource], str | None]:
        token = self._require_access_token(access_token)
        if resource_type == "minute":
            request_params = {"page_size": "30"}
            if page_token:
                request_params["page_token"] = page_token
            payload = await self._request(
                "POST",
                "/minutes/v1/minutes/search",
                token,
                json_body={"query": ""},
                params=request_params,
            )
            data = payload.get("data", {})
            raw_items = data.get("minute_list") or data.get("items") or []
            items = [
                FeishuResource(
                    token=str(item.get("minute_token") or item.get("token") or ""),
                    title=str(item.get("title") or "未命名妙记"),
                    resource_type="minute",
                    url=str(
                        item.get("url")
                        or "https://feishu.cn/minutes/"
                        f"{item.get('minute_token') or item.get('token')}"
                    ),
                    owner_name=item.get("owner_name"),
                    updated_at=self._optional_datetime(item.get("update_time")),
                )
                for item in raw_items
                if item.get("minute_token") or item.get("token")
            ]
        elif resource_type == "document":
            request_params = {"page_size": "50"}
            if page_token:
                request_params["page_token"] = page_token
            payload = await self._request("GET", "/drive/v1/files", token, params=request_params)
            data = payload.get("data", {})
            raw_items = data.get("files") or data.get("items") or []
            items = [
                FeishuResource(
                    token=str(item.get("token") or ""),
                    title=str(item.get("name") or item.get("title") or "未命名文档"),
                    resource_type="document",
                    url=str(item.get("url") or f"https://feishu.cn/docx/{item.get('token')}"),
                    owner_name=item.get("owner_name"),
                    updated_at=self._optional_datetime(item.get("modified_time")),
                )
                for item in raw_items
                if item.get("token") and item.get("type") in {None, "docx", "doc"}
            ]
        else:
            raise ValueError("resource_type must be document or minute")
        next_page_token = data.get("page_token") if data.get("has_more") else None
        return items, data.get("next_page_token") or next_page_token

    async def create_document(
        self, title: str, content: dict[str, Any], access_token: str | None
    ) -> FeishuCreatedDocument:
        token = self._require_access_token(access_token)
        created = await self._request(
            "POST", "/docx/v1/documents", token, json_body={"title": title}
        )
        document = created.get("data", {}).get("document", {})
        document_id = str(document.get("document_id") or "")
        if not document_id:
            raise RuntimeError("Feishu create document response omitted document_id")
        blocks = self._document_blocks(content)
        if blocks:
            await self._request(
                "POST",
                f"/docx/v1/documents/{document_id}/blocks/{document_id}/children",
                token,
                json_body={"children": blocks, "index": -1},
            )
        return FeishuCreatedDocument(
            document_id=document_id,
            url=f"https://feishu.cn/docx/{document_id}",
        )

    async def create_group(
        self,
        name: str,
        member_ids: list[str],
        access_token: str | None,
        idempotency_key: str | None = None,
    ) -> FeishuCreatedGroup:
        del access_token
        token = await self._get_tenant_access_token()
        payload = await self._request(
            "POST",
            "/im/v1/chats",
            token,
            json_body={
                "name": name,
                "user_id_list": member_ids,
                "chat_mode": "group",
                "chat_type": "private",
                **({"uuid": idempotency_key} if idempotency_key else {}),
            },
            params={"user_id_type": "open_id"},
        )
        chat_id = str(payload.get("data", {}).get("chat_id") or "")
        if not chat_id:
            raise RuntimeError("Feishu create group response omitted chat_id")
        return FeishuCreatedGroup(chat_id=chat_id)

    async def send_group_message(
        self,
        chat_id: str,
        content: dict[str, Any],
        access_token: str | None,
        idempotency_key: str | None = None,
    ) -> str:
        del access_token
        token = await self._get_tenant_access_token()
        is_text = set(content) == {"text"}
        payload = await self._request(
            "POST",
            "/im/v1/messages",
            token,
            json_body={
                "receive_id": chat_id,
                "msg_type": "text" if is_text else "interactive",
                "content": json.dumps(content, ensure_ascii=False),
                **({"uuid": idempotency_key} if idempotency_key else {}),
            },
            params={"receive_id_type": "chat_id"},
        )
        return str(payload.get("data", {}).get("message_id") or "")

    async def create_bitable(
        self, name: str, access_token: str | None
    ) -> FeishuBitable:
        token = self._require_access_token(access_token)
        created = await self._request(
            "POST",
            "/bitable/v1/apps",
            token,
            json_body={"name": name, "time_zone": "Asia/Shanghai"},
        )
        app = created.get("data", {}).get("app", {})
        app_token = str(app.get("app_token") or "")
        url = str(app.get("url") or "")
        if not app_token:
            raise RuntimeError("Feishu create bitable response omitted app_token")
        table_payload = await self._request(
            "POST",
            f"/bitable/v1/apps/{app_token}/tables",
            token,
            json_body={
                "table": {
                    "name": "今日战情",
                    "default_view_name": "全部",
                    "fields": [
                        {"field_name": "主题", "type": 1},
                        {"field_name": "类型", "type": 1},
                        {"field_name": "状态", "type": 1},
                        {"field_name": "摘要", "type": 1},
                        {"field_name": "来源ID", "type": 1},
                        {"field_name": "更新时间", "type": 1},
                    ],
                }
            },
        )
        table_data = table_payload.get("data", {})
        table = table_data.get("table", {})
        # The current Feishu API returns data.table_id. Older fixtures and
        # some SDK-shaped responses wrap it in data.table.table_id.
        table_id = str(table_data.get("table_id") or table.get("table_id") or "")
        if not table_id:
            raise RuntimeError("Feishu create table response omitted table_id")
        return FeishuBitable(
            app_token=app_token,
            table_id=table_id,
            url=url or f"https://feishu.cn/base/{app_token}",
        )

    async def append_bitable_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        access_token: str | None,
    ) -> int:
        if not records:
            return 0
        token = self._require_access_token(access_token)
        total = 0
        for offset in range(0, len(records), 100):
            batch = records[offset : offset + 100]
            payload = await self._request(
                "POST",
                f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
                token,
                json_body={"records": [{"fields": item} for item in batch]},
            )
            items = payload.get("data", {}).get("records") or []
            total += len(items) if items else len(batch)
        return total

    async def _get_tenant_access_token(self) -> str:
        now = datetime.now(UTC)
        if (
            self._tenant_access_token
            and self._tenant_token_expires_at
            and self._tenant_token_expires_at > now + timedelta(seconds=60)
        ):
            return self._tenant_access_token
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await self._send(client, 'POST', self.tenant_token_endpoint,
                json={"app_id": self.app_id, "app_secret": self.app_secret},
            )
            response.raise_for_status()
            payload: dict[str, Any] = response.json()
        self._raise_api_error(payload)
        token = payload.get("tenant_access_token")
        if not token:
            raise RuntimeError("Feishu tenant token response omitted tenant_access_token")
        self._tenant_access_token = str(token)
        self._tenant_token_expires_at = now + timedelta(seconds=int(payload.get("expire") or 7200))
        return self._tenant_access_token

    async def _request(
        self,
        method: str,
        path: str,
        access_token: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response = await self._authorized_request(
            method, path, access_token, json=json_body, params=params
        )
        payload = response.json()
        self._raise_api_error(payload)
        return payload

    async def _send(self, client, method, url, **kwargs):
        for attempt in range(3):
            try:
                response = await client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                if attempt == 2:
                    self.degraded = True
                    raise
                delay = 0.25 * 2**attempt
            else:
                retryable = response.status_code == 429 or response.status_code >= 500
                self.degraded = retryable
                if not retryable or attempt == 2:
                    return response
                delay = 0.25 * 2**attempt
                header = response.headers.get("Retry-After")
                if header:
                    try:
                        delay = max(delay, float(header))
                    except ValueError:
                        try:
                            delay = max(
                                delay,
                                (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds(),
                            )
                        except (ValueError, TypeError, OverflowError):
                            pass
                    if delay > 5.0:
                        return response
            await asyncio.sleep(min(delay, 5.0))

    async def _authorized_request(self, method, path, credential, **kwargs):
        managed = isinstance(credential, ManagedFeishuToken)
        token = await credential.resolve() if managed else credential
        request_id = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            for replay in range(2 if managed else 1):
                response = await self._send(client, method, f"{self.api_base}{path}", headers={
                    "Authorization": f"Bearer {token}", "X-Request-ID": request_id,
                }, **kwargs)
                try:
                    body = response.json()
                    code = str(body.get("code") or "") if isinstance(body, dict) else ""
                except ValueError:
                    code = ""
                expired = code in {"20005", "20006", "99991677"} or (
                    code == "99991668" and "token invalid" in str(body.get("msg", "")).lower()
                ) or response.status_code == 401 and code in {"", "99991663"}
                if managed and expired:
                    if replay:
                        raise AppError(
                            ErrorCode.FEISHU_AUTH_EXPIRED,
                            "飞书授权无法恢复，请重新授权",
                            status_code=401,
                        )
                    token = await credential.resolve(token)
                    continue
                response.raise_for_status()
                return response

    @staticmethod
    def _require_access_token(access_token: str | None) -> str:
        if not access_token and not isinstance(access_token, ManagedFeishuToken):
            raise RuntimeError("Feishu user access token is unavailable; re-authorize first")
        return access_token

    @staticmethod
    def _document_id(url: str) -> str:
        match = re.search(r"/(?:docx|docs)/([A-Za-z0-9_-]+)", url)
        if not match:
            raise ValueError("unsupported Feishu document URL")
        return match.group(1)

    @staticmethod
    def _wiki_node_token(url: str) -> str | None:
        match = re.search(r"/wiki/([A-Za-z0-9_-]+)", url)
        return match.group(1) if match else None

    async def _resolve_wiki_document_id(self, node_token: str, access_token: str) -> str:
        payload = await self._request(
            "GET",
            "/wiki/v2/spaces/get_node",
            access_token,
            params={"token": node_token},
        )
        node = payload.get("data", {}).get("node", {})
        object_type = str(node.get("obj_type") or "")
        object_token = str(node.get("obj_token") or "")
        if object_type != "docx" or not object_token:
            raise ValueError(
                f"unsupported Feishu wiki object type: {object_type or 'unknown'}"
            )
        return object_token

    @staticmethod
    def _minute_id(url: str) -> str | None:
        match = re.search(r"/(?:minutes|minutedetail)/([A-Za-z0-9_-]+)", url)
        return match.group(1) if match else None

    async def _fetch_minute(self, url: str, minute_id: str, access_token: str) -> FeishuDocument:
        info = await self._request("GET", f"/minutes/v1/minutes/{minute_id}", access_token)
        data = info.get("data", {}).get("minute", info.get("data", {}))
        content = await self._request_text(
            f"/minutes/v1/minutes/{minute_id}/transcript",
            access_token,
            params={"file_format": "txt", "need_speaker": "true"},
        )
        return FeishuDocument(
            title=str(data.get("title") or "未命名妙记"),
            content=str(content),
            author=str(data.get("owner_name") or "Feishu Minutes"),
            source_url=url,
            source_updated_at=data.get("update_time"),
        )

    async def _request_text(
        self, path: str, access_token: str, *, params: dict[str, str] | None = None
    ) -> str:
        response = await self._authorized_request("GET", path, access_token, params=params)
        if "application/json" in response.headers.get("Content-Type", ""):
            self._raise_api_error(response.json())
        return response.content.decode("utf-8-sig")

    @staticmethod
    def _raise_oauth_error(payload: dict[str, Any]) -> None:
        code = payload.get("code", 0)
        if code not in {0, "0", None} or payload.get("error"):
            detail = payload.get("error_description") or payload.get("msg") or payload.get("error")
            raise RuntimeError(f"Feishu OAuth failed: {code} {detail or ''}".strip())

    @staticmethod
    def _raise_api_error(payload: dict[str, Any]) -> None:
        if payload.get("code", 0) not in {0, "0", None}:
            raise RuntimeError(f"Feishu API failed: {payload.get('code')} {payload.get('msg', '')}")

    @staticmethod
    def _optional_datetime(value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, int | float):
            divisor = 1000 if value > 10_000_000_000 else 1
            return datetime.fromtimestamp(value / divisor, tz=UTC)
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None

    @staticmethod
    def _document_blocks(content: dict[str, Any]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for section in content.get("sections", []):
            title = str(section.get("title") or "").strip()
            if title:
                blocks.append(
                    {
                        "block_type": 3,
                        "heading1": {"elements": [{"text_run": {"content": title}}]},
                    }
                )
            for item in section.get("items", []):
                text_value = str(item.get("text") or "").strip()
                if text_value:
                    blocks.append(
                        {
                            "block_type": 2,
                            "text": {"elements": [{"text_run": {"content": text_value}}]},
                        }
                    )
        return blocks
