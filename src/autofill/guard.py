"""HARD SAFETY STOP: keeps the autofiller from ever submitting an application.

Three independent layers, all active from before the page loads:
  1. Code: fillers have no button-click helper at all. The only click is `click_option`
     (plus focusing a dropdown's text box), and it refuses buttons and submit controls.
  2. Page: a script blocks form submission and clicks on submit/apply controls.
  3. Network: every non-GET request is aborted except resume uploads.

`release()` lifts 2 and 3 only when a visible browser window is handed to the human.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Locator, Page, Route

log = logging.getLogger(__name__)


class SubmitBlocked(RuntimeError):
    """Raised if code ever tries to click something that could submit a form."""


_LOCK_JS = r"""
(() => {
  window.__atlasLocked = true;
  const stop = e => { e.preventDefault(); e.stopImmediatePropagation(); };
  window.addEventListener('submit', e => { if (window.__atlasLocked) stop(e); }, true);
  window.addEventListener('click', e => {
    if (!window.__atlasLocked || !e.target.closest) return;
    const b = e.target.closest('button, input[type=submit], input[type=image], input[type=button], [role=button], a');
    if (!b) return;
    const text = [b.innerText, b.value, b.id, b.getAttribute('aria-label')].join(' ');
    if (b.type === 'submit' || b.type === 'image' || /submit|\bapply\b/i.test(text)) stop(e);
  }, true);
  for (const name of ['submit', 'requestSubmit']) {
    const original = HTMLFormElement.prototype[name];
    HTMLFormElement.prototype[name] = function (...args) {
      if (!window.__atlasLocked) return original.apply(this, args);
    };
  }
})();
"""


def is_allowed_write(method: str, url: str) -> bool:
    """Non-GET requests that may leave the page while locked: resume uploads only."""
    if method in ("GET", "HEAD", "OPTIONS"):
        return True
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host.endswith(".amazonaws.com"):  # Greenhouse uploads attachments straight to S3
        return True
    return host in ("jobs.lever.co", "jobs.eu.lever.co") and parts.path.rstrip("/") == "/parseResume"


class SubmitGuard:
    def __init__(self) -> None:
        self.blocked: list[str] = []

    async def _route(self, route: Route) -> None:
        req = route.request
        if is_allowed_write(req.method, req.url):
            await route.continue_()
            return
        self.blocked.append(f"{req.method} {req.url[:200]}")
        log.debug("Guard blocked %s %s", req.method, req.url[:200])
        await route.abort()

    async def install(self, context: BrowserContext) -> None:
        await context.add_init_script(_LOCK_JS)
        await context.route("**/*", self._route)

    async def release(self, context: BrowserContext, page: Page) -> None:
        """Hand a visible window to the human, who may now submit it themselves."""
        await context.add_init_script("window.__atlasLocked = false;")  # for any later navigation
        for frame in page.frames:
            try:
                await frame.evaluate("window.__atlasLocked = false")
            except Exception:  # detached helper frames
                log.debug("Couldn't unlock frame %s", frame.url)
        await context.unroute("**/*", self._route)


async def click_option(option: Locator) -> None:
    """Click a dropdown option, refusing anything that could be a submit control."""
    danger = await option.evaluate(
        "el => !!el.closest('button, input, a, [role=button]') || !!el.querySelector('button, input, a')"
    )
    text = (await option.inner_text()).strip()
    if danger or re.match(r"(submit|apply)\b", text, re.IGNORECASE):
        raise SubmitBlocked(f"Refused to click {text[:60]!r}")
    await option.click()
