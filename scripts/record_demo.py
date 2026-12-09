"""Record the README demo by driving the dashboard with Playwright against a freshly deployed lab.

sudo lattice serve &            # fresh LATTICE_STATE
python scripts/record_demo.py --url http://127.0.0.1:8080 --out docs/media
"""

import argparse
import asyncio
import shutil
from pathlib import Path

from playwright.async_api import async_playwright


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8080")
    p.add_argument("--out", default="docs/media")
    p.add_argument("--chrome")
    a = p.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        kw = {"executable_path": a.chrome, "args": ["--no-sandbox"]} if a.chrome else {}
        browser = await pw.chromium.launch(**kw)
        ctx = await browser.new_context(
            viewport={"width": 1600, "height": 900}, record_video_dir=str(out / "raw"), record_video_size={"width": 1600, "height": 900}
        )
        page = await ctx.new_page()

        async def shot(name):
            await page.screenshot(path=str(out / f"{name}.png"))

        # 1. Live topology and a path trace
        await page.goto(a.url + "/#topo")
        await page.wait_for_timeout(3000)
        await shot("topology")
        await page.select_option("#src", "pos-yeg")
        await page.select_option("#dst", "db-yyz")
        await page.click("#trace")
        await page.wait_for_timeout(2500)
        await shot("path-trace")

        # 2. Cut the main WAN fibre: routing heals around it
        await page.click('.linkbtn:has-text("WAN-1 fibre")')
        await page.wait_for_timeout(7500)
        await shot("wan-failure")
        await page.click('.linkbtn:has-text("WAN-1 fibre")')
        await page.wait_for_timeout(6000)

        # 3. A planned change: new branch, reviewed diff, approve, watch the pipeline
        await page.click('.rb[data-v="changes"]')
        await page.wait_for_timeout(1200)
        await page.click(".cat:has-text('Vancouver')")
        await page.wait_for_timeout(2500)
        await shot("change-plan")
        await page.click("text=APPROVE & APPLY")
        await page.wait_for_selector(".pill.s-completed >> nth=0", timeout=90000)
        await page.wait_for_timeout(2500)
        await shot("change-completed")

        # 4. The new branch is on the map
        await page.click('.rb[data-v="topo"]')
        await page.wait_for_timeout(1000)
        await page.select_option("#src", "pos-yvr")
        await page.select_option("#dst", "pay-api")
        await page.click("#trace")
        await page.wait_for_timeout(3500)
        await shot("topology-after")

        # 5. A bad change gets caught by post-checks and rolled back
        await page.click('.rb[data-v="changes"]')
        await page.wait_for_timeout(1000)
        await page.click(".cat:has-text('Tighten')")
        await page.wait_for_timeout(2000)
        await page.click("text=APPROVE & APPLY")
        await page.wait_for_selector(".pill.s-rolled-back >> nth=0", timeout=120000)
        await page.wait_for_timeout(2500)
        await shot("change-rollback")

        # 6. Someone edits a router by hand: drift detection and reconcile
        await page.click('.rb[data-v="drift"]')
        await page.wait_for_timeout(2500)
        await page.select_option("#tamper-dev", "yyc-edge")
        await page.click("#tamper")
        await page.wait_for_timeout(3500)
        await shot("drift")
        await page.click("#reconcile")
        await page.wait_for_timeout(3500)

        # 7. Generated configuration
        await page.click('.rb[data-v="config"]')
        await page.wait_for_timeout(1000)
        await page.evaluate("openConfig('yyc-edge')")
        await page.wait_for_timeout(2500)
        await shot("configs")

        video = page.video
        await ctx.close()
        await browser.close()
        shutil.move(await video.path(), out / "demo.webm")
        shutil.rmtree(out / "raw", ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
