"""The autofiller must never submit. Run with: python -m pytest tests"""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from playwright.async_api import async_playwright

from src.autofill.answers import choice_answer, is_human_only, profile_text, redact_contact
from src.autofill.guard import SubmitBlocked, SubmitGuard, click_option, is_allowed_write

FORM = b"""<!doctype html><form id="f" method="post" action="/submit">
<input name="email" value="x"><button id="go" type="submit">Submit application</button>
<button id="lever" type="button" onclick="document.getElementById('f').submit()">SUBMIT APPLICATION</button>
<div id="option">Charlotte, NC</div></form>"""


class _Server:
    def __init__(self) -> None:
        self.posts: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(FORM)

            def do_POST(self) -> None:
                outer.posts.append(self.path)
                self.do_GET()

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


ATTEMPTS = {
    "click submit": "document.getElementById('go').click()",
    "click type=button submit (Lever style)": "document.getElementById('lever').click()",
    "form.submit()": "document.getElementById('f').submit()",
    "form.requestSubmit()": "document.getElementById('f').requestSubmit()",
    "fetch POST": "fetch('/submit', {method: 'POST'}).catch(() => {})",
    "page lock removed, network layer alone": "window.__atlasLocked = false; document.getElementById('f').submit()",
}


def test_nothing_submits_until_released() -> None:
    server = _Server()

    async def go() -> None:
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            for name, script in ATTEMPTS.items():
                context = await browser.new_context()
                await SubmitGuard().install(context)
                page = await context.new_page()
                await page.goto(server.url)
                await page.evaluate(script)
                await page.wait_for_timeout(300)
                assert server.posts == [], f"submission got through: {name}"
                await context.close()

            context = await browser.new_context()
            guard = SubmitGuard()
            await guard.install(context)
            page = await context.new_page()
            await page.goto(server.url)
            await page.locator("input").press("Enter")  # implicit submission
            await page.wait_for_timeout(300)
            assert server.posts == []
            for selector in ("#go", "#lever"):
                with pytest.raises(SubmitBlocked):
                    await click_option(page.locator(selector))
            await click_option(page.locator("#option"))

            await guard.release(context, page)
            await page.locator("#go").click()  # the human, in the handed-over window
            await page.wait_for_timeout(300)
            assert server.posts == ["/submit"]
            await browser.close()

    asyncio.run(go())


def test_only_resume_uploads_may_leave() -> None:
    assert is_allowed_write("POST", "https://grnhse-prod.s3.amazonaws.com/x")
    assert is_allowed_write("POST", "https://jobs.lever.co/parseResume")
    assert not is_allowed_write("POST", "https://jobs.lever.co/acme/123/apply")
    assert not is_allowed_write("POST", "https://job-boards.greenhouse.io/acme/jobs/123")
    assert not is_allowed_write("POST", "https://evilamazonaws.com/x")


def test_sensitive_questions_are_left_to_the_human() -> None:
    for label in (
        "Are you legally authorized to work in the U.S.?",
        "What gender identity do you most closely identify with?",
        "Desired salary",
        'By selecting "I agree," I understand...',
        "Do you currently hold an active US security clearance?",
    ):
        assert is_human_only(label), label
    assert not is_human_only("Describe your experience designing a backend system")


def test_choices_come_only_from_explicit_answers() -> None:
    authorized = "Are you currently authorized to work in the U.S.?"
    assert choice_answer(authorized, {}) is None
    assert choice_answer(authorized, {"application_answers": {"authorized_to_work_us": None}}) is None
    profile = {"application_answers": {"authorized_to_work_us": True, "requires_sponsorship": False}}
    assert choice_answer(authorized, profile) == "Yes"
    assert choice_answer("Will you require visa sponsorship?", profile) == "No"
    assert choice_answer("Are you authorized to work without sponsorship in the US?", profile) is None
    assert choice_answer("Are you authorized to work in Canada?", profile) is None


def test_profile_text_and_redaction() -> None:
    profile = {"first_name": "A", "contact": {"linkedin": "L", "github": "G"}}
    assert profile_text("LinkedIn Profile*", profile) == "L"
    assert profile_text("What is your GitLab username?", profile) is None
    redacted = redact_contact("a.b@c.com | +1-215-555-0100 | linkedin.com/in/x | cut costs by 30% in 2021")
    assert redacted == "[email] | [phone] | [link] | cut costs by 30% in 2021"
