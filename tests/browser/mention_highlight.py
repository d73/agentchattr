"""Exercise the Mention alerts setting through both bubble renderers in Chromium."""

import argparse
import json
import os
import re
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
    mention = page.get_by_role("combobox", name="Mention alerts")
    chat = page.locator("#message-1 .chat-bubble")
    job_bubble = page.locator("#jobs-conv-messages .job-msg[data-msg-id='10']")

    def open_settings():
        settings_toggle.click()
        page.locator('[data-section="alerts"] summary').click()

    def open_job():
        jobs_toggle.click()
        card = page.locator(f'#jobs-list .job-card[data-id="{job["id"]}"]')
        card.get_by_role("button", name=job["title"]).click()

    def storage():
        return page.evaluate("localStorage.getItem('agentchattr-mention-alerts')")

    def expect_direct_mention(bubble, direct=True):
        expect(bubble).to_be_visible()
        if direct:
            expect(bubble).to_have_class(re.compile(r"(?:^|\s)direct-mention(?:\s|$)"))
        else:
            expect(bubble).not_to_have_class(re.compile(r"(?:^|\s)direct-mention(?:\s|$)"))
        expect(bubble.locator('[role="img"][aria-label="Directly mentions you"]')).to_have_count(0)

    def expect_mode(mode):
        expect(mention).to_have_value(mode)
        expect(root).to_have_attribute("data-mention-alerts", mode)
        assert storage() == mode

    def dimensions(bubble):
        return bubble.evaluate("el => { const {width, height} = el.getBoundingClientRect(); return [width, height]; }")

    open_settings()
    expect(mention).to_have_value("highlight")
    expect(mention).to_be_enabled()
    assert mention.locator("option").all_text_contents() == ["Off", "Highlight"]
    expect(mention).to_have_attribute("title", "Highlight messages that directly mention you. This setting is saved in this browser.")
    expect(page.get_by_text("Highlight messages that directly mention you.", exact=False)).to_have_count(0)
    assert storage() == "browser"
    expect_direct_mention(chat)
    for id_ in (2, 3, 4):
        expect_direct_mention(page.locator(f"#message-{id_} .chat-bubble"), direct=False)

    mention.press("Home")
    expect_mode("off")
    expect_direct_mention(chat)
    expect(chat).to_have_css("box-shadow", "none")
    settings_toggle.click()
    open_settings()
    expect_mode("off")
    page.reload()
    page.wait_for_function("soundEnabled")
    open_settings()
    expect_mode("off")
    open_job()
    expect_direct_mention(job_bubble)
    assert job_bubble.evaluate("el => getComputedStyle(el, '::before').content") == "none"
    assert page.evaluate("sounds") == []

    send("message", message(5, "Main chat live: @Derek"))
    job_history.append(message(12, "Job live: @Derek"))
    send("job", {"job_id": job["id"], "message": job_history[-1]}, action="message")
    expect(page.locator("#message-5")).to_be_visible()
    live_job = page.locator("#jobs-conv-messages .job-msg[data-msg-id='12']")
    expect(live_job).to_be_visible()
    expect_direct_mention(live_job)
    assert len(page.evaluate("sounds")) == 2

    main_live = page.locator("#message-5 .chat-bubble")
    mentions = (chat, main_live, job_bubble, live_job)
    before = [dimensions(bubble) for bubble in mentions]
    open_settings()
    mention.press("End")
    expect_mode("highlight")
    expect_direct_mention(chat)
    expect_direct_mention(page.locator("#message-5 .chat-bubble"))
    settings_toggle.click()
    open_settings()
    expect_mode("highlight")
    open_job()
    expect_direct_mention(job_bubble)
    expect_direct_mention(live_job)
    assert [dimensions(bubble) for bubble in mentions] == before

    send("message", message(6, "Main chat with Highlight enabled: @Derek"))
    expect_direct_mention(page.locator("#message-6 .chat-bubble"))
    job_history.append(message(13, "Job with Highlight enabled: @Derek"))
    send("job", {"job_id": job["id"], "message": job_history[-1]}, action="message")
    expect_direct_mention(page.locator("#jobs-conv-messages .job-msg[data-msg-id='13']"))
    assert len(page.evaluate("sounds")) == 4
    page.evaluate("soundPrefs.default = 'none'")
    send("message", message(7, "Main chat with sound set to Silent: @Derek"))
    expect_direct_mention(page.locator("#message-7 .chat-bubble"))
    assert len(page.evaluate("sounds")) == 4
    assert page.evaluate("notificationCalls") == 0
    assert page.title() == before_title

    for theme, accent in (("dark", "rgb(245, 158, 11)"), ("light", "rgb(217, 119, 6)")):
        send("settings", {"theme_mode": theme})
        expect(root).to_have_attribute("data-theme", theme)
        shadow = f"{accent} 0px 0px 0px 1.5px inset"
        for bubble in (chat, main_live):
            expect(bubble).to_have_css("box-shadow", shadow)
        for bubble in (job_bubble, live_job):
            assert bubble.evaluate("el => getComputedStyle(el, '::before').boxShadow") == shadow
        expect(page.locator("#message-2 .chat-bubble")).to_have_css("box-shadow", "none")
        ordinary_job = page.locator("#jobs-conv-messages .job-msg[data-msg-id='11']")
        assert ordinary_job.evaluate("el => getComputedStyle(el, '::before').content") == "none"
        if screenshots:
            job_bubble.hover()
            page.screenshot(path=screenshots / f"mention-bubbles-{theme}.png", animations="disabled", scale="css")
            open_settings()
            page.screenshot(path=screenshots / f"mention-settings-{theme}.png", animations="disabled", scale="css")
            open_job()

    send("settings", {"username": "Reviewer"})
    expect_direct_mention(chat, direct=False)
    expect_direct_mention(job_bubble, direct=False)
    send("settings", {"username": "Derek"})
    expect_direct_mention(chat)
    expect_direct_mention(job_bubble)

    page.reload()
    page.wait_for_function("soundEnabled")
    open_settings()
    expect_mode("highlight")
    expect_direct_mention(chat)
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
