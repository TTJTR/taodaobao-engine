"""Verify the warning with a real queued upload and a separately started Worker."""

import asyncio
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, expect

from tests.test_tender_parse_worker import mixed_pdf_bytes


async def main():
    database = urlsplit(os.environ["APP_DATABASE_URL"])
    assert database.hostname == "127.0.0.1" and database.path.startswith("/worker_hint_")
    base = "http://127.0.0.1:18759"
    output = Path("artifacts/e2e_screenshots/worker_hint")
    output.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(viewport={"width": 1480, "height": 1000})
        login = await context.request.post(
            base + "/api/v1/auth/local/login", headers={"Idempotency-Key": uuid.uuid4().hex},
            data={"username": os.environ["APP_LOCAL_ADMIN_USERNAME"],
                  "password": os.environ["APP_LOCAL_ADMIN_PASSWORD"]},
        )
        assert login.ok
        page = await context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        page.on("response", lambda response: errors.append(response.status) if response.status >= 400 else None)
        await page.goto(base + "/index.html")
        await page.locator('nav [data-view="intelligence"]').click()
        await page.get_by_role("tab", name="招标响应").click()
        await page.get_by_role("button", name="上传招标文件").click()
        await page.locator("#v2-t-title").fill("Worker 等待验收 " + uuid.uuid4().hex[:6])
        await page.locator("#v2-t-file").set_input_files({
            "name": "mixed.pdf", "mimeType": "application/pdf", "buffer": mixed_pdf_bytes(),
        })
        async with page.expect_response(lambda response: "/tenders/file-uploads" in response.url) as upload:
            await page.locator('[data-v2-action="submit-tender-create"]').click()
        response = await upload.value
        assert response.status == 202, await response.text()
        started = time.monotonic()
        warning = page.locator("#v2-t-worker-warning")
        await expect(page.locator("#v2-t-progress")).to_contain_text("等待解析")
        await expect(warning).to_be_hidden()
        await expect(warning).to_contain_text("未检测到在线后台 Worker，请先启动 Worker 进程", timeout=17000)
        elapsed = time.monotonic() - started
        assert elapsed >= 9.7, elapsed
        await expect(page.locator("#v2-t-progress")).to_contain_text("0%")
        await page.screenshot(path=output / "10s_without_worker.png")
        print(f"WARNING after {elapsed:.2f}s; start the Worker using the same isolated environment.", flush=True)
        frame = page.frame_locator("iframe.integrated-frame")
        await expect(frame.locator("#parse-coverage-text")).to_contain_text("第 2 页未提取到文本", timeout=120000)
        await expect(warning).to_be_hidden()
        assert not errors, errors
        await page.screenshot(path=output / "worker_resumed.png")
        print("PASS: the existing upload completed after the Worker started, without re-upload or browser errors.", flush=True)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
