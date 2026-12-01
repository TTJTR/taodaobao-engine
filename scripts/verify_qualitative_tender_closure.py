"""Approve a manually verified public row and exercise real solution provenance in Chrome."""

import argparse
import asyncio
import hashlib
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, expect

from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import ResponseMatrix, SolutionRun
from app.services.durable_worker import run_worker
from app.services.fact_ledger_service import FactLedgerService
from app.services.session_service import SessionService

BASE = "http://127.0.0.1:18762"
RESULTS = Path("artifacts/qualitative_tender_eval")
SCREENSHOTS = Path("artifacts/e2e_screenshots/qualitative_tender_eval")


async def main(number):
    db_url = urlsplit(settings.database_url or "")
    assert db_url.hostname == "127.0.0.1" and db_url.path.startswith("/atomic_eval_")
    data = json.loads((RESULTS / "matrix.json").read_text(encoding="utf8"))
    row = next(row for row in data["rows"] if row["number"] == number)
    assert row["verification"]["state"] == "supported" and row["verification"]["capability_checks"]
    origin = next(item for item in row["verification"]["evidence"] if item["outcome"] == "met")
    approved_line = {"text": origin["quote"], "boundary": "enterprise_capability",
                     "asset_id": origin["asset_id"], "source_id": origin["source_id"]}
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(viewport={"width": 1540, "height": 1080})
        login = await context.request.post(BASE + "/api/v1/auth/local/login", headers={"Idempotency-Key": uuid.uuid4().hex},
            data={"username": os.environ["APP_LOCAL_ADMIN_USERNAME"], "password": os.environ["APP_LOCAL_ADMIN_PASSWORD"]})
        assert login.ok, login.status
        review = await context.request.post(f'{BASE}/api/v1/response-matrices/{data["matrix"]}/items/{row["id"]}/review',
            headers={"Idempotency-Key": uuid.uuid4().hex}, data={"action": "approve", "expected_version": row["version"],
               "current_answer": origin["quote"], "note": "逐点核对公开 TiDB 原文和适用范围"})
        assert review.ok, await review.text()
        workspace = uuid.UUID(data["workspace"])
        async with get_session_factory()() as session:
            matrix = await session.get(ResponseMatrix, uuid.UUID(data["matrix"]))
            service = SessionService(session, workspace, matrix.created_by_id)
            chat = await service.create(uuid.UUID(data["profile"]), f"公开数据库标准 #{number} · 正式核对")
            _, solution = await service.create_turn(chat.id,
                "生成正式产品功能核对方案，只使用经审核的公开技术证据。把以下 JSON 对象放进 capability_composition 数组，"
                "text 完全按原文字段，不加标点和介绍语，不改写。区分产品公开能力与履约承诺。\n"
                + json.dumps(approved_line, ensure_ascii=False), response_matrix_id=matrix.id)
        await run_worker(once=True)
        async with get_session_factory()() as session:
            run = await session.get(SolutionRun, solution.id)
            ledger = await FactLedgerService(session, workspace).build_ledger(run.id)
            out = {"item": number, "matrix": data["matrix"], "chat": str(chat.id), "solution": str(run.id),
                   "status": run.status.value, "error": run.error_code,
                   "usage": (run.retrieval_snapshot or {}).get("resource_usage"),
                   "facts": [item.model_dump(mode="json") for item in ledger.facts]}
            (RESULTS / "closure.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf8")
            assert run.status.value == "completed", out
            fact = next(item for item in ledger.facts if item.verbatim_text == origin["quote"])
            assert fact.matrix_origin["slice"]["quote_sha256"] == origin["quote_sha256"]
        page = await context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda event: errors.append(event.text) if event.type == "error" else None)
        page.on("response", lambda reply: errors.append([reply.status, reply.url]) if reply.status >= 400 else None)
        try:
            await page.goto(BASE + "/index.html")
            await page.locator('nav [data-view="intelligence"]').click()
            await page.get_by_role("tab", name="招标响应").click()
            frame = page.frame_locator("iframe.integrated-frame")
            await frame.locator("#tender").select_option(data["tender"])
            await expect(frame.locator("#items [data-item]")).to_have_count(20)
            await frame.locator(f'[data-item="{row["id"]}"]').click()
            await expect(frame.locator("#detail")).to_contain_text("功能逐点核对")
            await expect(frame.locator("#detail table")).to_contain_text("有原文依据")
            await page.screenshot(path=SCREENSHOTS / "01_capability_checks.png")
            await page.locator('nav [data-view="quick"]').click()
            await page.locator(f'[data-action="select-session"][data-id="{chat.id}"]').click()
            control = page.locator("details summary").filter(has_text=origin["quote"]).first
            await expect(control).to_be_visible()
            await control.click()
            details = control.locator("..")
            quote = details.locator("blockquote")
            await expect(quote).to_be_visible()
            assert hashlib.sha256((await quote.inner_text()).encode()).hexdigest() == origin["quote_sha256"]
            await expect(details).to_contain_text(origin["quote_sha256"])
            await expect(details).to_contain_text(row["sources"][origin["source_id"]])
            await page.screenshot(path=SCREENSHOTS / "02_solution_original_quote.png")
            assert not errors, errors
            print("PASS", number, out["status"], len(out["facts"]), "no browser errors", flush=True)
        finally:
            (SCREENSHOTS / "browser_errors.json").write_text(json.dumps(errors, ensure_ascii=False), encoding="utf8")
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int, help="row manually verified against its original source")
    asyncio.run(main(parser.parse_args().number))
