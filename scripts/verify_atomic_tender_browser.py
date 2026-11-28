"""Drive the embedded tender workbench against the isolated real-provider run."""

import asyncio
import json
import os
import uuid
from pathlib import Path

from playwright.async_api import async_playwright, expect

BASE = "http://127.0.0.1:18761"
OUT = Path("artifacts/e2e_screenshots/atomic_tender_eval")


async def main():
    run = json.loads(Path("artifacts/atomic_tender_eval/database.json").read_text(encoding="utf8"))
    items = {item["location"]["table_row"]: item for item in run["rows"]}
    OUT.mkdir(parents=True, exist_ok=True)
    errors = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(viewport={"width": 1740, "height": 1200})
        login = await context.request.post(BASE + "/api/v1/auth/local/login",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            data={"username": os.environ["APP_LOCAL_ADMIN_USERNAME"],
                  "password": os.environ["APP_LOCAL_ADMIN_PASSWORD"]})
        assert login.ok, login.status
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.on("response", lambda response: errors.append([response.status, response.url])
                if response.status >= 400 else None)
        try:
            await page.goto(BASE + "/index.html")
            await page.locator('nav [data-view="intelligence"]').click()
            await page.get_by_role("tab", name="招标响应").click()
            frame = page.frame_locator("iframe.integrated-frame")
            await frame.locator("#tender").select_option(run["tender"])
            await expect(frame.locator("#items [data-item]")).to_have_count(14)
            for item in items.values():
                await expect(frame.locator(f'[data-item="{item["id"]}"]')).to_have_count(1)
            await frame.locator(f'[data-item="{items[83]["id"]}"]').click()
            table = frame.locator("#detail table")
            await expect(table.locator("tr").filter(has_text="RPO").filter(has_text="= 0").first).to_be_visible()
            await expect(table.locator("tr").filter(has_text="RTO").filter(has_text="< 30").first).to_be_visible()
            await page.screenshot(path=OUT / "database_p10_rpo_rto.png")
            await frame.locator(f'[data-item="{items[95]["id"]}"]').click()
            await expect(frame.locator("#detail .fact")).to_contain_text("JDBC规范的数据库接口")
            await expect(frame.locator("#detail .meta").first).to_contain_text("10、11")
            await page.screenshot(path=OUT / "database_p10_11_jdbc.png")
            assert not errors, errors
            print("PASS: 14 atomic requirements, separate RPO and RTO rows, JDBC pages 10–11, no browser errors")
        finally:
            (OUT / "browser_errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf8")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
