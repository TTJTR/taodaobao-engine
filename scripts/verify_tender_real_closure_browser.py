"""Verify the actual matrix and click the protected claim in the actual solution UI."""

import asyncio
import hashlib
import json
import os
import uuid
from pathlib import Path

from playwright.async_api import async_playwright, expect

BASE = "http://127.0.0.1:18760"
OUT = Path("artifacts/e2e_screenshots/final_tender_closure")


async def main():
    run = json.loads(Path("artifacts/final_tender_closure/run.json").read_text(encoding="utf8"))
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(viewport={"width": 1480, "height": 1000})
        login = await context.request.post(
            BASE + "/api/v1/auth/local/login", headers={"Idempotency-Key": uuid.uuid4().hex},
            data={"username": os.environ["APP_LOCAL_ADMIN_USERNAME"],
                  "password": os.environ["APP_LOCAL_ADMIN_PASSWORD"]},
        )
        assert login.ok, await login.text()
        page = await context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        try:
            await page.goto(BASE + "/index.html")
            await page.locator('nav [data-view="intelligence"]').click()
            await page.get_by_role("tab", name="招标响应").click()
            frame = page.frame_locator("iframe.integrated-frame")
            await frame.locator("#tender").select_option(run["tender"])
            await expect(frame.locator("#summary")).to_contain_text("2 个证据缺口")
            cards = frame.locator("#items [data-item]")
            await expect(cards).to_have_count(3)
            await expect(cards.nth(0)).to_contain_text("有依据")
            await expect(cards.nth(0)).to_contain_text("已通过")
            await expect(cards.nth(1)).to_contain_text("相关但不足")
            await expect(cards.nth(2)).to_contain_text("无证据")
            await cards.nth(0).click()
            await expect(frame.locator(".internal-evidence")).to_contain_text("dr-secondary-cluster.md")
            await page.screenshot(path=OUT / "01_three_verdicts.png")
            await page.locator('nav [data-view="quick"]').click()
            await page.locator(f'[data-action="select-session"][data-id="{run["chat"]}"]').click()
            control = page.locator("details summary").filter(has_text=run["quote"])
            await expect(control).to_be_visible()
            await control.click()
            details = control.locator("..")
            quote = details.locator("blockquote")
            await expect(quote).to_be_visible()
            assert await quote.inner_text() == run["quote"]
            assert hashlib.sha256((await quote.inner_text()).encode()).hexdigest() == run["quote_sha256"]
            await expect(details).to_contain_text("dr-secondary-cluster.md")
            await expect(details).to_contain_text(run["quote_sha256"])
            await expect(details).to_contain_text("来源 v1")
            await page.screenshot(path=OUT / "02_numeric_trace_open.png")
            assert not errors, errors
            print("PASS: 3 verdicts, 2 gaps, protected number, original quote and SHA-256; no browser errors")
        finally:
            (OUT / "browser_errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf8")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
