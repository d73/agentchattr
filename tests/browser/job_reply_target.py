"""Exercise the Job reply target in headless Chromium with mocked network responses."""

import argparse
import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


def check_reply_target(page, url, screenshot):
    sent = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(
        "https://cdn.jsdelivr.net/**",
        lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"),
    )
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)

    messages = [
        {"id": 1, "sender": "user", "text": "You have been assigned this Job.", "recipient_identity": "c1-id"},
        {"id": 2, "sender": "user", "text": "Review the changes.", "recipient": "c1"},
        {"id": 3, "sender": "user", "text": "@C1 Already addressed.", "recipient": "c1"},
        {"id": 4, "sender": "user", "text": "Unaddressed update."},
    ]

    def api(route):
        if route.request.method == "POST" and route.request.url.endswith("/api/jobs/42/messages"):
            sent.append(route.request.post_data_json["text"])
        if route.request.method == "GET" and route.request.url.endswith("/api/jobs/42/messages"):
            return route.fulfill(json=messages)
        route.fulfill(json=[] if route.request.url.endswith(("/messages", "/roles")) else {})

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""() => {
        agentConfig = {
            claude: {label: 'Claude', color: '#da7756'},
            c1: {label: 'c1', color: '#60a5fa'},
            agy: {label: 'Agy', color: '#34d399'},
            unavailable: {label: 'Unavailable', state: 'pending'}
        };
        Hub.emit('jobs', {data: [{id: 42, title: 'Review', status: 'open', messages: [],
            assignment: {assignee_identity_id: 'c1-id', assignee_name: 'c1'}}]});
    }""")
    page.locator("#jobs-toggle").click()
    page.locator('#jobs-list .job-title[title="Review"]').click()

    thread = page.locator("#jobs-conv-messages")
    expect(thread.locator(".job-msg-text")).to_have_text([
        "@c1 You have been assigned this Job.", "@c1 Review the changes.",
        "@C1 Already addressed.", "Unaddressed update.",
    ])
    expect(thread.locator(".job-msg-text .mention")).to_have_text(["@c1", "@c1", "@C1"])
    page.evaluate("""() => Hub.emit('job', {action: 'message', data: {job_id: 42, message: {
        id: 5, sender: 'user', type: 'suggestion', text: 'Live addressed suggestion.', recipient: 'c1'
    }}})""")
    expect(thread.locator('.job-suggestion .job-msg-text')).to_have_text("@c1 Live addressed suggestion.")
    expect(thread.locator('.job-suggestion .mention')).to_have_text("@c1")

    page.evaluate("""() => {
        const saved = agentConfig;
        try {
            agentConfig = undefined;
            appendJobMessage({
                id: 6, sender: 'user', sender_kind: 'human', recipient_identity: 'unresolved-id',
                text: 'Message before the agent list is available.'
            });
        } finally {
            agentConfig = saved;
        }
    }""")
    expect(thread.locator('[data-msg-id="6"] .job-msg-text')).to_have_text(
        "Message before the agent list is available."
    )
    expect(thread.locator('[data-msg-id="6"] .mention')).to_have_count(0)

    pill = page.locator("#job-reply-target-btn")
    composer = page.locator(".job-message-box")
    draft = composer.locator("textarea")
    menu = page.locator("#job-mention-menu")
    expect(pill).to_contain_text("none")
    expect(composer.locator("#job-reply-target-btn")).to_be_visible()
    assert page.locator("#job-reply-target-clear").count() == 0
    draft.fill("Please review the changes.")
    pill_bounds = pill.bounding_box()
    draft_bounds = draft.bounding_box()
    assert abs(pill_bounds["y"] - draft_bounds["y"]) <= 4
    assert draft_bounds["x"] >= pill_bounds["x"] + pill_bounds["width"]

    offset = 30
    pill.click(position={"x": offset, "y": 9})
    expect(menu).to_be_visible()
    expect(pill).to_have_attribute("aria-expanded", "true")
    pill_bounds = pill.bounding_box()
    bounds = menu.bounding_box()
    assert abs(bounds["x"] - pill_bounds["x"] - offset) <= 2
    assert abs(bounds["y"] + bounds["height"] - pill_bounds["y"] + 4) <= 2
    assert bounds["width"] <= 224
    assert menu.get_by_role("option").all_text_contents() == ["Agy", "c1", "Claude"]
    menu.press("ArrowDown")
    menu.press("Enter")
    expect(pill).to_contain_text("c1")
    expect(draft).to_have_value("Please review the changes.")
    expect(draft).to_be_focused()
    assert not sent

    pill.press("ArrowDown")
    expect(menu.get_by_role("option", name="c1")).to_have_attribute("aria-selected", "true")
    if screenshot:
        panel = page.locator("#jobs-panel").bounding_box()
        top = menu.bounding_box()["y"] - 12
        page.screenshot(path=screenshot, clip={
            "x": panel["x"], "y": top, "width": panel["width"], "height": panel["y"] + panel["height"] - top,
        })
    menu.press("Escape")
    expect(menu).to_be_hidden()
    expect(pill).to_be_focused()
    expect(pill).to_contain_text("c1")
    expect(draft).to_have_value("Please review the changes.")
    pill.click()
    menu.get_by_role("option", name="Claude").click()
    draft.press("Enter")
    expect(draft).to_have_value("")
    assert sent == ["@claude Please review the changes."]

    draft.fill("Review @c")
    expect(menu.get_by_role("option", name="c1")).to_be_visible()
    menu.get_by_role("option", name="c1").click()
    expect(draft).to_have_value("Review @c1 ")
    expect(pill).to_contain_text("Claude")
    assert len(sent) == 1

    page.set_viewport_size({"width": 520, "height": 660})
    pill.click()
    panel_bounds = page.locator("#jobs-panel").bounding_box()
    bounds = menu.bounding_box()
    assert bounds["x"] >= panel_bounds["x"]
    assert bounds["x"] + bounds["width"] <= panel_bounds["x"] + panel_bounds["width"]
    draft.click()
    expect(menu).to_be_hidden()
    check_escape_shortcut(page)
    assert not errors, errors


def check_escape_shortcut(page):
    page.set_viewport_size({"width": 1280, "height": 760})
    conversation = page.locator("#jobs-conversation-view")
    jobs_list = page.locator("#jobs-list")
    job_row = jobs_list.locator('.job-card[data-id="42"] .job-open')
    other_row = jobs_list.locator('.job-card[data-id="43"] .job-open')
    draft = conversation.get_by_role("textbox", name="Job message")
    back = conversation.get_by_role("button", name="Back to Jobs")
    recipient = conversation.locator("#job-reply-target-btn")
    picker = conversation.locator("#job-mention-menu")
    expect(back).to_have_attribute("title", "Back to Jobs (Esc)")
    expect(back.locator("kbd")).to_have_text("Esc")

    draft.fill("  Draft for Job #42\nSecond line  ")
    recipient.click()
    expect(picker).to_be_visible()
    page.keyboard.press("Escape")
    expect(picker).to_be_hidden()
    expect(conversation).to_be_visible()
    expect(recipient).to_be_focused()
    page.keyboard.press("Escape")
    expect(conversation).to_be_hidden()
    expect(job_row).to_be_focused()

    page.evaluate("""() => Hub.emit('job', {action: 'create',
        data: {id: 43, title: 'Other Job', status: 'open', messages: []}})""")
    other_row.click()
    expect(draft).to_have_value("")
    draft.fill("Draft for Job #43")
    back.click()
    expect(other_row).to_be_focused()
    job_row.press("Enter")
    expect(draft).to_have_value("  Draft for Job #42\nSecond line  ")

    title = conversation.locator("#jobs-conv-title")
    title.click()
    title.locator("input").fill("Discard this title")
    page.keyboard.press("Escape")
    expect(title).to_have_text("Review")
    expect(conversation).to_be_visible()
    first_message = conversation.locator(".job-msg").first
    first_message.hover()
    first_message.get_by_role("button", name="DEL", exact=True).click()
    expect(first_message.get_by_role("button", name="No")).to_be_visible()
    page.keyboard.press("Escape")
    expect(first_message.get_by_role("button", name="No")).to_have_count(0)
    expect(conversation).to_be_visible()

    page.evaluate("""() => {
        const originalFetch = window.fetch;
        window.fetch = (url, options) => {
            if (url !== '/api/jobs/42/messages' || options?.method !== 'POST') {
                return originalFetch(url, options);
            }
            return new Promise(resolve => {
                window.finishJobTestSend = () => resolve(new Response('{}'));
            });
        };
    }""")
    draft.press("Enter")
    page.keyboard.press("Escape")
    other_row.click()
    expect(draft).to_have_value("Draft for Job #43")
    page.evaluate("window.finishJobTestSend()")
    page.wait_for_function("!jobDrafts.has(42)")
    expect(draft).to_have_value("Draft for Job #43")
    back.click()
    job_row.click()
    expect(draft).to_have_value("")

    page.evaluate("""() => Hub.emit('job', {action: 'update', data: {
        id: 43, title: 'Other Job', status: 'archived', messages: [],
        lifecycle: {core_id: 'core.closed', close_outcome: 'completed', version: 2}
    }})""")
    page.evaluate("openJobFromBreadcrumb(43)")
    reopen = conversation.get_by_role("button", name="Request reopen")
    reopen.click()
    form = conversation.locator("#job-reopen-form")
    expect(form).to_be_visible()
    page.keyboard.press("Escape")
    expect(form).to_be_hidden()
    expect(reopen).to_be_focused()
    expect(conversation).to_be_visible()

    page.evaluate("openJobFromBreadcrumb(42)")
    page.evaluate("""() => {
        registerJobPresentation('test', {});
        selectedJobStatuses.delete('scoping');
    }""")
    page.keyboard.press("Escape")
    expect(conversation).to_be_hidden()
    expect(job_row).to_have_count(0)
    expect(jobs_list).to_be_focused()


def check_assignment_pills(page, url):
    opened = []
    sent = []
    errors = []
    attachment = {"kind": "file", "name": "notes.txt", "url": "/uploads/notes.txt", "size": 5}
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(
        "https://cdn.jsdelivr.net/**",
        lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"),
    )
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)

    def api(route):
        request = route.request
        job = re.search(r"/api/jobs/(\d+)/messages$", request.url)
        if job and request.method == "GET":
            opened.append(int(job[1]))
            messages = [{"id": 1, "sender": "prime", "text": "Previous reply"}] if job[1] == "42" else []
            return route.fulfill(json=messages)
        if job and request.method == "POST":
            sent.append(request.post_data_json)
            return route.fulfill(json={})
        if request.url.endswith("/api/upload"):
            return route.fulfill(json=attachment)
        route.fulfill(json=[] if request.url.endswith(("/messages", "/roles")) else {})

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""() => {
        agentConfig = { c2: {label: 'Build worker'}, c1: {label: 'Review worker'},
            prime: {label: 'Prime'}, claude: {label: 'Claude'} };
        Hub.emit('jobs', {data: [
            {id: 42, title: 'Both pills', status: 'done', messages: [],
                assignee: 'c2', waiting_on: 'c1', lifecycle: {core_id: 'core.active'}},
            {id: 43, title: 'Human dependency', status: 'done', messages: [],
                waiting_on: 'Derek', lifecycle: {core_id: 'core.active'}}
        ]});
    }""")
    page.locator("#jobs-toggle").click()
    row = page.locator('.job-card[data-id="42"]')
    other_row = page.locator('.job-card[data-id="43"]')
    assigned = row.get_by_role("button", name="Assigned: Build worker")
    waiting = row.get_by_role("button", name="Waiting on: Review worker")
    plain = row.locator(".job-open")
    composer = page.get_by_role("textbox", name="Job message")
    back = page.get_by_role("button", name="Back to Jobs")
    recipient = page.locator("#job-reply-target-name")
    preview = page.locator("#job-attachments .attachment-preview")
    expect(other_row.get_by_text("Waiting on: Derek")).to_be_visible()
    expect(other_row.get_by_text("Waiting for worker")).to_be_visible()
    expect(other_row.get_by_role("button")).to_have_count(1)

    assigned.hover()
    assert "Open Job and mention c2" in assigned.evaluate(
        "(button) => getComputedStyle(button, '::after').content"
    )
    row.locator(".job-status-dot").click()
    expect(composer).to_have_value("@prime start this job")
    expect(recipient).to_have_text("Prime")
    assert opened == [42]
    composer.click()
    composer.fill("Please check with @claude.\nSecond line.")
    page.evaluate("uploadJobImage(new File(['notes'], 'notes.txt'))")
    expect(preview).to_contain_text("notes.txt")
    back.click()

    assigned.click()
    expect(composer).to_be_focused()
    expect(composer).to_have_value("@c2 Please check with @claude.\nSecond line.")
    expect(recipient).to_have_text("Build worker")
    expect(preview).to_have_count(1)
    assert opened == [42, 42]

    back.click()
    expect(plain).to_be_focused()
    page.keyboard.press("Tab")
    expect(assigned).to_be_focused()
    assert "Open Job and mention c2" in assigned.evaluate(
        "(button) => getComputedStyle(button, '::after').content"
    )
    page.keyboard.press("Enter")
    expect(composer).to_have_value("@c2 Please check with @claude.\nSecond line.")
    expect(composer).to_be_focused()
    composer.press("Control+Home")
    page.keyboard.insert_text("Hi. ")
    assert opened == [42, 42, 42]

    back.click()
    other_row.locator(".job-open").click()
    expect(composer).to_have_value("")
    expect(preview).to_have_count(0)
    composer.fill("Other draft")
    back.click()
    waiting.press("Space")
    expect(composer).to_be_focused()
    expect(composer).to_have_value("@c1 Hi. Please check with @claude.\nSecond line.")
    expect(recipient).to_have_text("Review worker")
    expect(preview).to_contain_text("notes.txt")
    assert opened == [42, 42, 42, 43, 42]
    assert not sent

    composer.press("Enter")
    expect(composer).to_have_value("")
    expect(preview).to_have_count(0)
    assert sent[0]["text"] == "@c1 Hi. Please check with @claude.\nSecond line."
    assert sent[0]["attachments"] == [attachment]

    composer.fill("Existing explicit mention: @C2")
    back.click()
    assigned.click()
    expect(composer).to_be_focused()
    expect(composer).to_have_value("Existing explicit mention: @C2")
    back.click()
    waiting.click()
    expect(composer).to_have_value("@c1 Existing explicit mention: @C2")
    expect(composer).to_be_focused()
    assert len(sent) == 1
    composer.press("Enter")
    expect(composer).to_have_value("")
    assert sent[1]["text"] == "@c1 Existing explicit mention: @C2"
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshot")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"),
            )
            page = browser.new_page(viewport={"width": 1280, "height": 760}, reduced_motion="reduce")
            url = f"http://127.0.0.1:{server.server_port}/static/index.html"
            check_reply_target(page, url, args.screenshot)
            check_assignment_pills(browser.new_page(viewport={"width": 1280, "height": 760}), url)
            browser.close()
        print("PASS: Job recipient picker, reply routing, Escape navigation, drafts and focus")
        print("PASS: Job assignment pills, keyboard and pointer activation, attachments and outgoing mentions")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
