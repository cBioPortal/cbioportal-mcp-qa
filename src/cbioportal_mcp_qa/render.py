"""Open cBioPortal links in headless Chromium and record what the page shows, for the judge and the report."""

import asyncio
import hashlib
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .persist import write_screenshot
from .redact import describe_error

NAV_END = "Login\n"
TEXT_CHARS = 1500
# The single-page app goes network-idle before it draws anything below the site header, so wait for page text
# past the header instead.
CONTENT_READY_JS = """() => {
    const text = document.body.innerText;
    const i = text.indexOf('Login\\n');
    return i >= 0 && text.slice(i + 6).trim().length > 200;
}"""
LOADING_SELECTOR = ".loadingIndicator, [data-test='LoadingIndicator'], .fa-spinner"
# Cloudflare challenges headless browsers on cbioportal.org; its skip rule lets e2e traffic through when the request
# carries this cookie (the same one cbioportal-frontend's remote e2e sends).
E2E_COOKIE_ENV = "CBIOPORTAL_E2E_COOKIE"


def e2e_cookies() -> list[dict]:
    value = os.environ.get(E2E_COOKIE_ENV)
    if not value:
        return []
    return [
        {"name": "cbioportal_e2e", "value": value, "domain": ".cbioportal.org", "path": "/", "secure": True}
    ]


@dataclass
class Render:
    url: str
    ok: bool
    text: str
    error: str | None
    screenshot: str | None
    seconds: float

    def to_dict(self) -> dict:
        return asdict(self)


def screenshot_name(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:12] + ".jpg"


def visible_text(body: str) -> str:
    """Page text after the site's top navigation bar, truncated."""
    return body.split(NAV_END, 1)[-1].strip()[:TEXT_CHARS]


async def _render_one(context, url: str, shots_dir: Path, rel_dir: str, screenshots: bool = True) -> Render:
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    page = await context.new_page()
    started = time.monotonic()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            await page.wait_for_function(CONTENT_READY_JS, timeout=60_000)
        except PlaywrightTimeout:
            shot = await _screenshot(page, url, shots_dir, rel_dir) if screenshots else None
            return Render(
                url, False, "", "page content did not render within 60s", shot, time.monotonic() - started
            )
        try:
            await page.wait_for_load_state("networkidle", timeout=30_000)
            await page.locator(LOADING_SELECTOR).first.wait_for(state="hidden", timeout=30_000)
        except PlaywrightTimeout:
            pass
        text = visible_text(await page.inner_text("body"))
        shot = await _screenshot(page, url, shots_dir, rel_dir) if screenshots else None
        return Render(url, True, text, None, shot, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - a page that fails to load is a result, not a crash
        return Render(url, False, "", describe_error(exc, 300), None, time.monotonic() - started)
    finally:
        await page.close()


async def _screenshot(page, url: str, shots_dir: Path, rel_dir: str) -> str:
    name = screenshot_name(url)
    await write_screenshot(page, shots_dir / name)
    return f"{rel_dir}/{name}"


async def browser_user_agent(browser) -> str:
    """Chromium's own user agent without "Headless": www.cbioportal.org serves headless clients from a different
    backend than browsers, so a headless user agent renders a page users never see."""
    page = await browser.new_page()
    try:
        return (await page.evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
    finally:
        await page.close()


async def render_links(
    urls: list[str],
    shots_dir: Path,
    rel_dir: str,
    executable: str | None = None,
    concurrency: int = 3,
    screenshots: bool = True,
) -> dict[str, Render]:
    from playwright.async_api import async_playwright

    shots_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        context = await browser.new_context(
            viewport={"width": 1400, "height": 900}, user_agent=await browser_user_agent(browser)
        )
        if cookies := e2e_cookies():
            await context.add_cookies(cookies)

        async def one(url: str) -> Render:
            async with sem:
                return await _render_one(context, url, shots_dir, rel_dir, screenshots)

        try:
            results = await asyncio.gather(*(one(u) for u in urls))
        finally:
            await browser.close()
    return {r.url: r for r in results}
