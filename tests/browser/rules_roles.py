"""Exercise rule role groups and edits over the browser WebSocket contract."""

import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from side_panels import QuietHandler, mock_chat_routes


def check_rule_roles(page, url):
    sockets = []
    received = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda frame: received.append(json.loads(frame)))
        socket.send(json.dumps({"type": "history_complete", "has_more": False}))

    def send(kind, data, **fields):
        sockets[-1].send(json.dumps({"type": kind, "data": data, **fields}))

    def roster(*names):
        send("agents", {name: {"label": name, "color": "#888"} for name in names})

    mock_chat_routes(page, connect)
    page.goto(url)
    page.wait_for_function("ws.readyState === WebSocket.OPEN")

    legacy = {"id": 10, "text": "Legacy rule", "status": "active"}
    multi = {"id": 8, "text": "Shared rule", "status": "active", "roles": ["Leader", "Reviewer"]}
    draft = {"id": 3, "text": "Draft rule", "status": "draft", "roles": ["Builder"]}
    archived = {"id": 4, "text": "Archived rule", "status": "archived", "roles": ["Archivist"]}
    roster("one")
    send("status", {"one": {"available": True, "role": "Worker"}})
    send("rules", [legacy, multi, draft, archived])
    page.get_by_role("button", name="Rules", exact=True).click()
    panel = page.locator("#rules-panel")
    expanded = panel.locator('.rules-group-header[aria-expanded="true"]')
    headings = panel.locator(".rules-group-header.active")
    draft_group = panel.locator(".rules-group-header.draft")
    archive_group = panel.locator(".rules-group-header.archived")
    active_count = panel.locator("#rules-counter")

    def groups(*labels):
        expect(headings).to_have_text([re.compile(rf"^active\s*\|\s*{label}$", re.I) for label in labels])

    groups(r"All\s*\(1\)", "Archivist", "Builder", r"Leader\s*\(1\)", r"Reviewer\s*\(1\)", "Worker")
    expect(active_count).to_have_text("2 active")
    legacy_prefix = panel.locator('.rule-card[data-id="10"] .rule-id-prefix')
    expect(legacy_prefix).to_have_text("1.")
    expect(legacy_prefix).to_have_attribute("title", "Rule ID #10")
    expect(draft_group).to_have_text("DRAFTS (1)")
    expect(expanded).to_have_count(0)
    expect(panel.locator(".rules-group-items[inert]")).to_have_count(8)
    draft_group.press("Enter")
    expect(expanded).to_have_text("DRAFTS (1)")
    expect(panel.get_by_text("Draft rule", exact=True)).to_be_in_viewport()
    expect(panel.locator('.rule-card[data-id="3"] .rule-id-prefix')).to_have_count(0)
    archive_group.click()
    expect(expanded).to_have_text("ARCHIVE (1)")
    expect(panel.get_by_text("Archived rule", exact=True)).to_be_in_viewport()
    expect(panel.locator('.rule-card[data-id="4"] .rule-id-prefix')).to_have_count(0)
    expect(draft_group).to_have_attribute("aria-expanded", "false")
    archive_group.click()
    expect(expanded).to_have_count(0)

    rules_toggle = page.get_by_role("button", name="Rules", exact=True)
    draft_group.click()
    draft_card = panel.locator('.rule-card[data-id="3"]')
    expect(draft_card).to_be_in_viewport()
    draft_card.drag_to(headings.first)
    expect(headings.first).to_have_attribute("aria-expanded", "false")
    expect(expanded).to_have_text("DRAFTS (1)")
    send("rule", {**draft, "status": "active"}, action="activate")
    expect(active_count).to_have_text("3 active")
    expect(expanded).to_have_text("DRAFTS")
    expect(panel.locator('.rule-card[data-id="3"] .rule-id-prefix')).to_have_text("3.")
    assert any(frame.get("type") == "rule_activate" and frame.get("id") == 3 for frame in received)
    send("rule", draft, action="activate")
    expect(active_count).to_have_text("2 active")
    rules_toggle.click()
    rules_toggle.click()
    expect(expanded).to_have_count(0)

    send("status", {"one": {"available": True, "role": "  leader  "}})
    groups(r"All\s*\(1\)", "Archivist", "Builder", r"Leader\s*\(1\)", r"Reviewer\s*\(1\)")
    roster("one", "two")
    send("status", {"one": {"available": True, "role": "Leader"}, "two": {"available": True, "role": "Analyst"}})
    groups(r"All\s*\(1\)", "Analyst", "Archivist", "Builder", r"Leader\s*\(1\)", r"Reviewer\s*\(1\)")
    roster("one")
    groups(r"All\s*\(1\)", "Archivist", "Builder", r"Leader\s*\(1\)", r"Reviewer\s*\(1\)")

    copies = panel.locator('.rule-card[data-id="8"]')
    expect(copies).to_have_count(2)
    headings.filter(has_text="Reviewer").click()
    expect(expanded).to_contain_text("Reviewer")
    expect(copies.locator(".rule-id-prefix")).to_have_text(["2.", "2."])
    for copy in copies.all():
        expect(copy.locator(".rule-id-prefix")).to_have_attribute("title", "Rule ID #8")
    copies.nth(1).get_by_text("2. Shared rule", exact=True).click()
    expect(copies.nth(0).locator(".rule-edit-area")).to_have_count(0)
    editor = copies.nth(1).locator(".rule-edit-area")
    expect(editor).to_be_visible()
    expect(editor.locator(".rule-edit-field")).to_have_value("Shared rule")
    editor.locator(".rule-edit-field").fill("Updated rule")
    send("status", {"one": {"available": True, "role": "WWWWWWWWWWWWWWWWWWWW"}})
    long_heading = headings.last
    long_label = long_heading.locator(".rule-heading-role")
    expect(long_label).to_have_attribute("title", "WWWWWWWWWWWWWWWWWWWW")
    long_heading.evaluate("heading => heading.style.width = '125px'")
    expect(long_label).to_have_css("text-overflow", "ellipsis")
    assert long_label.evaluate("label => label.scrollWidth > label.clientWidth")
    expect(editor.locator(".rule-edit-field")).to_have_value("Updated rule")
    expect(expanded).to_contain_text("Reviewer")
    send("status", {"one": {"available": True, "role": "Leader"}})
    editor.get_by_role("button", name="Save", exact=True).click()
    send("rule", {**multi, "text": "Updated rule"}, action="edit")
    expect(copies.get_by_text("2. Updated rule", exact=True)).to_have_count(2)
    expect(copies.locator(".rule-id-prefix")).to_have_text(["2.", "2."])
    assert any(frame.get("type") == "rule_edit" and frame.get("id") == 8
               and frame.get("text") == "Updated rule" for frame in received)

    copies.nth(1).get_by_text("2. Updated rule", exact=True).click()
    expect(editor.locator(".rule-edit-field")).to_have_value("Updated rule")
    editor.get_by_role("button", name="Remove Leader").click()
    editor.get_by_role("button", name="Remove Reviewer").click()
    editor.get_by_role("button", name="Save", exact=True).click()
    send("rule", {**multi, "text": "Updated rule", "roles": []}, action="edit")
    groups(r"All\s*\(2\)", "Archivist", "Builder", "Leader")
    expect(copies).to_have_count(1)
    expect(active_count).to_have_text("2 active")
    assert any(frame.get("type") == "rule_edit" and frame.get("id") == 8
               and frame.get("roles") == [] for frame in received)

    panel.get_by_role("button", name="Add Rule").click()
    form = panel.locator(".job-create-form")
    role_input = form.get_by_role("textbox", name="Rule role")
    form.locator(".rule-create-text").fill("New rule with tags")
    send("status", {"one": {"available": True, "role": "Analyst"}})
    expect(headings.filter(has_text="Analyst")).to_have_count(1)
    expect(form.locator(".rule-create-text")).to_have_value("New rule with tags")
    form.get_by_role("button", name="Add Builder").click()
    role_input.fill(" builder ")
    role_input.press("Enter")
    expect(form.get_by_role("button", name="Remove Builder")).to_have_count(1)
    role_input.fill("ALL")
    role_input.press("Enter")
    expect(form.get_by_text("Leave empty for All")).to_be_visible()
    role_input.fill("x" * 21)
    role_input.press("Enter")
    expect(form.get_by_text("Use up to 20 characters on one line.")).to_be_visible()
    for i in range(19):
        role_input.fill(f"Role {i}")
        role_input.press("," if i == 0 else "Enter")
    role_input.fill("Excess")
    role_input.press("Enter")
    expect(form.get_by_text("Add up to 20 roles.")).to_be_visible()
    role_input.fill("")
    role_input.press("Backspace")
    role_input.fill("A custom role")
    form.get_by_role("button", name="Draft", exact=True).click()
    expect(form).to_have_count(0)
    page.wait_for_function("ws.readyState === WebSocket.OPEN")
    proposal = next(frame for frame in received if frame.get("type") == "rule_propose")
    assert proposal["roles"] == ["Builder", *(f"Role {i}" for i in range(18)), "A custom role"]
    assert proposal["initial_status"] == "draft"
    assert not errors, errors


def check_saved_roles(page, url):
    page.route(
        "https://cdn.jsdelivr.net/**",
        lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"),
    )
    page.goto(url)
    page.wait_for_function("ws.readyState === WebSocket.OPEN")
    rules_toggle = page.get_by_role("button", name="Rules", exact=True)
    rules_toggle.click()
    panel = page.locator("#rules-panel")
    panel.get_by_role("button", name="Add Rule").click()
    form = panel.locator(".job-create-form")
    form.locator(".rule-create-text").fill("Persisted role rule")
    role_input = form.get_by_role("textbox", name="Rule role")
    for role in ("Leader", "Reviewer"):
        role_input.fill(role)
        role_input.press("Enter")
    form.get_by_role("button", name="Activate").click()
    copies = panel.get_by_text("1. Persisted role rule", exact=True)
    expect(copies).to_have_count(2)
    page.reload()
    rules_toggle.click()
    expect(copies).to_have_count(2)
    panel.locator(".rules-group-header.active").filter(has_text="Reviewer").click()
    copies.nth(1).click()
    editor = panel.locator(".rule-edit-area")
    for role in ("Leader", "Reviewer"):
        editor.get_by_role("button", name=f"Remove {role}").click()
    editor.get_by_role("button", name="Save", exact=True).click()
    expect(panel.locator(".rules-group-header.active")).to_have_text([re.compile(r"All\s*\(1\)", re.I)])
    expect(copies).to_have_count(1)


def main():
    root = Path(__file__).resolve().parents[2]
    assets = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=assets.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"),
            )
            page = browser.new_page(viewport={"width": 900, "height": 740})
            check_rule_roles(page, f"http://127.0.0.1:{assets.server_port}/static/index.html")
            with TemporaryDirectory(prefix="agentchattr-rules-roles-") as directory:
                with server(Path(directory), free_ports()) as url:
                    check_saved_roles(browser.new_page(), url)
            browser.close()
        print("PASS: Rules accordion, rule number prefixes, raw inline edits, drag and drop, and persisted role tags")
    finally:
        assets.shutdown()
        assets.server_close()


if __name__ == "__main__":
    main()
