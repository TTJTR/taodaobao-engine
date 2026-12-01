import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import deps
from app.api.v1.routes import feishu_resources
from app.core import token_crypto
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.db.models import User
from app.integrations.feishu import LiveFeishuAdapter
from app.main import app
from app.services import feishu_credentials


@pytest.fixture
def feishu_stub(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr(token_crypto, "get_token_cipher", lambda: cipher)
    state = {"refreshes": 0, "requests": 0, "user_tokens": [], "responses": [], "invalid": False}

    class Handler(BaseHTTPRequestHandler):
        def respond(self, code, payload, headers=None):
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            state["refreshes"] += 1
            time.sleep(0.04)
            if state["invalid"]:
                return self.respond(400, {"code": 20037})
            return self.respond(
                200, {"access_token": "new", "refresh_token": "rotated", "expires_in": 7200}
            )

        def do_GET(self):
            state["requests"] += 1
            token = self.headers.get("Authorization")
            state["user_tokens"].append(token)
            code = state["responses"].pop(0) if state["responses"] else 200
            if code == "timeout":
                time.sleep(0.3)
                return self.respond(200, {"code": 0})
            if code == 429:
                return self.respond(429, {"code": 0}, {"Retry-After": "1"})
            if token == "Bearer rejected":
                return self.respond(200, {"code": 99991677})
            return self.respond(code, {"code": 0, "data": {"files": []}})

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    adapter = LiveFeishuAdapter("stub", "stub")
    adapter.api_base = f"http://127.0.0.1:{server.server_port}"
    adapter.token_endpoint = adapter.api_base + "/token"
    adapter.request_timeout = 0.15
    try:
        yield adapter, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
async def test_network_recovers_after_timeout_and_rate_limit_and_does_not_retry_400(feishu_stub):
    adapter, state = feishu_stub
    state["responses"] = ["timeout", 429, 200]
    assert (await adapter._request("GET", "/documents", "token"))["code"] == 0
    assert state["requests"] == 3 and not adapter.degraded
    state["responses"] = [400]
    with pytest.raises(httpx.HTTPStatusError):
        await adapter._request("GET", "/documents", "token")
    assert state["requests"] == 4


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="isolated PostgreSQL required")
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["concurrent", "rejected", "revoked", "outage"])
async def test_provider_lifecycle_on_isolated_database(monkeypatch, feishu_stub, mode):
    adapter, state = feishu_stub
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(feishu_credentials, "get_session_factory", lambda: factory)
    async def session_dependency():
        async with factory() as session:
            yield session
    monkeypatch.setitem(app.dependency_overrides, deps.get_db, session_dependency)
    async with factory() as db:
        user = User(workspace_id=uuid.uuid4(), feishu_user_id=uuid.uuid4().hex, name="stub",
                    feishu_access_token="rejected" if mode == "rejected" else "old",
                    feishu_refresh_token="refresh", feishu_token_expires_at=datetime.now(UTC) +
                    timedelta(minutes=1 if mode in {"concurrent", "revoked"} else 30))
        db.add(user)
        await db.commit()
    try:
        if mode == "outage":
            def disabled():
                raise AppError(ErrorCode.PROVIDER_UNAVAILABLE, "disabled", status_code=503)
            monkeypatch.setattr(feishu_resources, "get_feishu_adapter", disabled)
            cookies = {
                settings.session_cookie_name: deps.get_session_codec().encode(
                    user.id, user.workspace_id
                )
            }
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
            ) as client:
                status = await client.get("/api/v1/feishu/bitable/sync-status")
                assert status.status_code == 200 and status.json()["data"]["enabled"] is False
                for route in ("expert-collaborations", "sources", "tenders", "sessions"):
                    assert (await client.get(f"/api/v1/{route}")).status_code == 200
                monkeypatch.setattr(feishu_resources, "get_feishu_adapter", lambda: adapter)
                state["responses"] = [503, 503, 503]
                response = await client.get("/api/v1/feishu/resources?type=document")
                assert response.status_code == 200 and response.json()["data"]["degraded"]
                status = await client.get("/api/v1/feishu/bitable/sync-status")
                assert status.status_code == 200 and status.json()["data"]["degraded"]
                for route in ("expert-collaborations", "sources", "tenders", "sessions"):
                    assert (await client.get(f"/api/v1/{route}")).status_code == 200
            return
        async def call():
            token = feishu_credentials.feishu_user_token(user, adapter)
            return await adapter._request("GET", "/documents", token)
        if mode == "revoked":
            state["invalid"] = True
            for _ in range(2):
                with pytest.raises(AppError) as caught:
                    await call()
                assert caught.value.code == ErrorCode.FEISHU_AUTH_EXPIRED
        else:
            responses = await asyncio.gather(
                *(call() for _ in range(5 if mode == "concurrent" else 1))
            )
            assert all(response["code"] == 0 for response in responses)
            assert state["user_tokens"].count("Bearer new") == len(responses)
        assert state["refreshes"] == 1
        async with factory() as db:
            saved = await db.get(User, user.id)
            assert saved.feishu_refresh_token == (None if mode == "revoked" else "rotated")
            assert saved.feishu_access_token == (None if mode == "revoked" else "new")
            if mode != "revoked":
                assert saved.feishu_token_expires_at > datetime.now(UTC) + timedelta(minutes=5)
        if mode == "revoked":
            monkeypatch.setattr(feishu_resources, "get_feishu_adapter", lambda: adapter)
            cookies = {
                settings.session_cookie_name: deps.get_session_codec().encode(
                    user.id, user.workspace_id
                )
            }
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
            ) as client:
                response = await client.get("/api/v1/feishu/resources?type=document")
                assert (
                    response.status_code == 200
                    and response.json()["data"]["status"] == "reauth_required"
                )
                assert (await client.get("/api/v1/me")).status_code == 200
            assert state["refreshes"] == 1
    finally:
        await engine.dispose()
