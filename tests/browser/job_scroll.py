"""Exercise Job scroll restoration in headless Chromium."""

import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def check(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))

    def message(message_id, image=None):
        result = {"id": message_id, "sender": "user", "text": f"Message {message_id}"}
        if image:
            result["attachments"] = [{"kind": "image", "url": f"/uploads/{image}.svg"}]
        return result

    threads = {
        41: [message(i, "while-reading" if i == 2 else None) for i in range(1, 61)],
        42: [message(101)],
        43: [message(i) for i in range(201, 261)],
        44: [message(i) for i in range(301, 361)],
    }
    held_images = {}
    released_images = set()
    held_loads = []
    hold_loads = set()
    image_body = '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>'

    def api(route):
        path = route.request.url.split("/api/", 1)[1]
        if match := re.fullmatch(r"jobs/(\d+)/messages", path):
            job_id = int(match[1])
            if job_id in hold_loads:
                held_loads.append(route)
                return
            return route.fulfill(json=threads[job_id])
        if route.request.method == "DELETE" and path.startswith("jobs/"):
            return route.fulfill(json={})
        route.fulfill(json=[] if path.endswith("messages") or path == "roles" else {})

    page.route("**/api/**", api)

    def image(route):
        name = Path(route.request.url).stem
        if name in released_images:
            route.fulfill(content_type="image/svg+xml", body=image_body)
        else:
            held_images[name] = route

    page.route("**/uploads/*.svg", image)
    page.goto(url, wait_until="domcontentloaded")
    page.evaluate("""() => {
        agentConfig = {c1: {label: 'Worker One'}, c2: {label: 'Worker Two'}};
        Hub.emit('jobs', {data: [
            {id: 41, title: 'Long', status: 'open', messages: [{id: 1}], assignee: 'c2'},
            {id: 42, title: 'Short', status: 'open'},
            {id: 43, title: 'Other long', status: 'open'},
            {id: 44, title: 'Archived', status: 'archived'},
        ]});
    }""")
    page.locator("#jobs-toggle").click()
    viewport = page.locator("#jobs-conv-messages")
    composer = page.locator("#jobs-conv-input-text")

    def open_job(job_id, first_id):
        page.evaluate("(id) => openJobConversation(id)", job_id)
        expect(viewport.locator(".job-msg").first).to_have_attribute("data-msg-id", str(first_id))

    def set_anchor(message_id, offset):
        viewport.evaluate("""(el, [id, offset]) => {
            const anchor = el.querySelector(`[data-msg-id="${id}"]`);
            el.scrollTop += anchor.getBoundingClientRect().top - el.getBoundingClientRect().top - offset;
        }""", arg=[message_id, offset])

    def expect_anchor(message_id, offset):
        page.wait_for_function("""([id, offset]) => {
            const el = document.getElementById('jobs-conv-messages');
            const anchor = el.querySelector(`[data-msg-id="${id}"]`);
            return anchor && Math.abs(anchor.getBoundingClientRect().top
                - el.getBoundingClientRect().top - offset) <= 1;
        }""", arg=[message_id, offset])

    def emit(action, data):
        page.evaluate("([action, data]) => Hub.emit('job', {action, data})", [action, data])

    def release_image(name):
        released_images.add(name)
        held_images.pop(name).fulfill(content_type="image/svg+xml", body=image_body)
        expect(viewport.locator(f'img[src="/uploads/{name}.svg"]')).to_have_js_property("complete", True)

    def expect_bottom():
        page.wait_for_function("""() => {
            const el = document.getElementById('jobs-conv-messages');
            return el.scrollHeight - el.clientHeight - el.scrollTop <= 1;
        }""")

    open_job(41, 1)
    assert viewport.evaluate("(el) => el.scrollTop") == 0
    viewport.evaluate("(el) => { el.scrollTop = el.scrollHeight - el.clientHeight - 24; }")
    open_job(42, 101)
    assert viewport.evaluate("(el) => el.scrollTop") == 0
    open_job(41, 1)
    expect_bottom()

    set_anchor(20, -8)
    expect_anchor(20, -8)
    height_before_image = viewport.evaluate("(el) => el.scrollHeight")
    release_image("while-reading")
    assert viewport.evaluate("(el) => el.scrollHeight") > height_before_image
    expect_anchor(20, -8)
    live = message(61)
    threads[41].append(live)
    emit("message", {"job_id": 41, "message": live})
    expect(viewport.locator("[data-msg-id='61']")).to_be_visible()
    expect_anchor(20, -8)

    page.get_by_role("button", name="Back to Jobs").click()
    page.locator('.job-card[data-id="41"] .job-mention-chip[data-mention-target="c2"]').click()
    expect(composer).to_have_value("@c2 ")
    expect(composer).to_be_focused()
    expect_anchor(20, -8)
    page.get_by_role("button", name="Close Jobs").click()
    page.locator("#jobs-toggle").click()
    open_job(41, 1)
    expect_anchor(20, -8)

    hold_loads.update([41, 43])
    for job_id in [41, 43, 41]:
        with page.expect_request(f"**/api/jobs/{job_id}/messages"):
            page.evaluate("(id) => { openJobConversation(id); }", job_id)
    live = message(62)
    emit("message", {"job_id": 41, "message": live})
    oldest, other, latest = held_loads
    latest.fulfill(json=threads[41])
    expect(viewport.locator("[data-msg-id='62']")).to_have_count(1)
    other.fulfill(json=threads[43])
    oldest.fulfill(json=[message(999)])
    held_loads.clear()
    hold_loads.clear()
    expect(viewport.locator("[data-msg-id='201']")).to_have_count(0)
    expect(viewport.locator("[data-msg-id='999']")).to_have_count(0)
    expect_anchor(20, -8)
    threads[41].append(live)

    open_job(43, 201)
    set_anchor(220, -8)
    stored_top = viewport.evaluate("(el) => el.scrollTop")
    open_job(42, 101)
    threads[43] = [item for item in threads[43] if item["id"] != 220]
    open_job(43, 201)
    assert viewport.evaluate("(el) => el.scrollTop") == stored_top
    open_job(42, 101)
    threads[43] = threads[43][:17]
    open_job(43, 201)
    assert viewport.evaluate("(el) => el.scrollTop") < stored_top
    expect_bottom()

    open_job(41, 1)
    viewport.evaluate("(el) => { el.scrollTop = el.scrollHeight; }")
    live = message(63, "while-pinned")
    emit("message", {"job_id": 41, "message": live})
    expect_bottom()
    height_before_image = viewport.evaluate("(el) => el.scrollHeight")
    release_image("while-pinned")
    assert viewport.evaluate("(el) => el.scrollHeight") > height_before_image
    expect_bottom()

    threads[41].append(live)
    emit("update", {"id": 41, "title": "Long", "status": "archived"})
    open_job(44, 301)
    set_anchor(320, -8)
    page.get_by_role("button", name="Back to Jobs").click()
    assert page.evaluate("() => [jobScrollPositions.has(41), jobScrollPositions.has(44)]") == [True, True]
    open_job(41, 1)
    expect_bottom()
    emit("update", {"id": 41, "title": "Long", "status": "done"})
    open_job(42, 101)
    open_job(41, 1)
    expect_bottom()
    emit("delete", {"id": 41})
    expect(viewport).to_be_hidden()
    assert page.evaluate("() => !jobScrollPositions.has(41)")
    page.evaluate("""() => deleteArchiveIds([44], document.createElement('div'))""")
    assert page.evaluate("() => !jobScrollPositions.has(44)")
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"),
            )
            page = browser.new_page(viewport={"width": 1280, "height": 760})
            page.set_default_timeout(8000)
            check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: Job scroll restoration, live updates, late images, races and permanent deletion")


if __name__ == "__main__":
    main()
