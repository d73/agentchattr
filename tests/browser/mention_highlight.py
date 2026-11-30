"""Exercise the Mention alerts setting through both bubble renderers in Chromium."""

import argparse
import json
import os
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def message(id_, text, sender="Claude"):
    return {
        "id": id_, "type": "chat", "text": text, "sender": sender,
        "channel": "general", "time": "17:12:00",
    }


def check_highlights(page, url, screenshots):
    sockets = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    job = {"id": 42, "title": "Release review", "status": "open", "messages": []}
    job_history = [
        {k: v for k, v in message(10, "Could you review the changes, @DEREK?").items() if k != "type"},
        message(11, "@all the build is ready."),
    ]

    def connect(socket):
        sockets.append(socket)
        socket.send(json.dumps({"type": "settings", "data": {"username": "Derek"}}))
        socket.send(json.dumps({"type": "jobs", "data": [job]}))
        socket.send(json.dumps({"type": "history", "messages": [
            message(1, "@Derek please review the release notes."),
            message(2, "@all the review is scheduled."),
            message(3, "@Derek this is my own note.", sender="DEREK"),
            message(4, "@Derek-bot is running the checks."),
        ]}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    def send(kind, data, **fields):
        sockets[-1].send(json.dumps({"type": kind, "data": data, **fields}))

    mock_chat_routes(page, connect)
    page.route("**/api/jobs/42/messages", lambda route: route.fulfill(json=job_history))
    page.add_init_script("""(() => {
        const key = 'agentchattr-mention-alerts';
        if (localStorage.getItem(key) === null) localStorage.setItem(key, 'browser');
        window.sounds = [];
        window.notificationCalls = 0;
        window.Notification = class {
            static permission = 'denied';
            static requestPermission() { window.notificationCalls++; }
            constructor() { window.notificationCalls++; }
        };
        window.Audio = class {
            constructor(url) { this.url = url; }
            play() { window.sounds.push(this.url); return Promise.resolve(); }
        };
        document.hasFocus = () => false;
    })();""")
    page.goto(url)
    page.wait_for_function("soundEnabled")
    root = page.locator("html")
    before_title = page.title()
    settings_toggle = page.locator("#settings-toggle")
    jobs_toggle = page.locator("#jobs-toggle")
    mention = page.get_by_role("radiogroup", name="Mention alerts")
    off = mention.get_by_role("radio", name="Off")
    highlight = mention.get_by_role("radio", name="Highlight")
    chat = page.locator("#message-1 .chat-bubble")
    job_bubble = page.locator("#jobs-conv-messages .job-msg[data-msg-id='10']")

    def open_settings():
        settings_toggle.click()
        page.locator('[data-section="alerts"] summary').click()

    def open_job():
        jobs_toggle.click()
        page.locator("#jobs-list").get_by_text(job["title"], exact=True).click()

    def storage():
        return page.evaluate("localStorage.getItem('agentchattr-mention-alerts')")

    def badge(container):
        return container.get_by_role("img", name="Directly mentions you")

    open_settings()
    expect(highlight).to_be_checked()
    expect(highlight).to_be_enabled()
    assert storage() == "browser"
    expect(badge(chat)).to_be_visible()
    for id_ in (2, 3, 4):
        expect(page.locator(f"#message-{id_} .direct-mention-badge")).to_have_count(0)

    off.check()
    expect(root).to_have_attribute("data-mention-alerts", "off")
    expect(badge(chat)).to_be_hidden()
    assert storage() == "off"
    open_job()
    expect(job_bubble).to_be_visible()
    expect(badge(job_bubble)).to_be_hidden()
    assert page.evaluate("sounds") == []

    send("message", message(5, "Main chat live: @Derek"))
    job_history.append(message(12, "Job live: @Derek"))
    send("job", {"job_id": job["id"], "message": job_history[-1]}, action="message")
    expect(page.locator("#message-5")).to_be_visible()
    live_job = page.locator("#jobs-conv-messages .job-msg[data-msg-id='12']")
    expect(live_job).to_be_visible()
    expect(badge(live_job)).to_be_hidden()
    assert len(page.evaluate("sounds")) == 2

    open_settings()
    highlight.check()
    expect(root).to_have_attribute("data-mention-alerts", "highlight")
    expect(badge(chat)).to_have_attribute("title", "Directly mentions you")
    expect(badge(page.locator("#message-5"))).to_be_visible()
    assert storage() == "highlight"
    expect(job_bubble.locator(".direct-mention-badge")).to_have_css("display", "grid")
    expect(live_job.locator(".direct-mention-badge")).to_have_css("display", "grid")
    open_job()
    expect(badge(job_bubble)).to_be_visible()
    expect(badge(live_job)).to_be_visible()

    send("message", message(6, "Main chat with Highlight enabled: @Derek"))
    expect(badge(page.locator("#message-6"))).to_be_visible()
    job_history.append(message(13, "Job with Highlight enabled: @Derek"))
    send("job", {"job_id": job["id"], "message": job_history[-1]}, action="message")
    expect(badge(page.locator("#jobs-conv-messages .job-msg[data-msg-id='13']"))).to_be_visible()
    assert len(page.evaluate("sounds")) == 4
    page.evaluate("soundPrefs.default = 'none'")
    send("message", message(7, "Main chat with sound set to Silent: @Derek"))
    expect(badge(page.locator("#message-7"))).to_be_visible()
    assert len(page.evaluate("sounds")) == 4
    assert page.evaluate("notificationCalls") == 0
    assert page.title() == before_title

    if screenshots:
        for theme in ("dark", "light"):
            send("settings", {"theme_mode": theme})
            expect(root).to_have_attribute("data-theme", theme)
            expect(chat).to_have_css("border-left-width", "4px")
            expect(job_bubble).to_have_css("border-left-width", "4px")
            page.screenshot(path=screenshots / f"mention-bubbles-{theme}.png", animations="disabled")
            open_settings()
            page.screenshot(path=screenshots / f"mention-settings-{theme}.png", animations="disabled")
            open_job()

    send("settings", {"username": "Reviewer"})
    expect(badge(chat)).to_be_hidden()
    expect(badge(job_bubble)).to_be_hidden()
    send("settings", {"username": "Derek"})
    expect(badge(chat)).to_be_visible()
    expect(badge(job_bubble)).to_be_visible()

    page.reload()
    page.wait_for_function("soundEnabled")
    open_settings()
    expect(highlight).to_be_checked()
    expect(badge(chat)).to_be_visible()
    assert storage() == "highlight"
    assert page.evaluate("sounds") == []
    assert page.evaluate("notificationCalls") == 0
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"),
            )
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            check_highlights(page, f"http://127.0.0.1:{server.server_port}/static/index.html", args.screenshots)
            browser.close()
        print("PASS: Mention highlight migration, loaded and live bubbles, toggles, and independent sound")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
