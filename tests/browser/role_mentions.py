"""Exercise role selection and message routing in an isolated browser session."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, post, server


def check_browser(page, directory, screenshot):
    with server(directory, free_ports()) as url:
        agents = {
            name: post(url, "/api/register", {"base": "codex", "name": name, "role": role})
            for name, role in (
                ("lead-a", "Leader"), ("lead-b", "LEADERS"),
                ("worker-a", "Worker"), ("review-a", "Release Review"),
            )
        }
        page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            content_type="text/javascript",
            body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        page.goto(url)
        page.wait_for_function("() => ws?.readyState === WebSocket.OPEN && historyReceived")

        row = page.locator("#mention-toggles")
        all_agents = row.locator("#mention-all-toggle")
        leaders = row.get_by_role("button", name="Leaders", exact=True)
        workers = row.get_by_role("button", name="Workers", exact=True)
        review = row.get_by_role("button", name="Release Review", exact=True)
        expect(row.locator(":scope > button").nth(0)).to_have_text("@all")
        expect(row.locator(":scope > button").nth(1)).to_have_text("Leaders")
        expect(row.locator(":scope > button").nth(2)).to_have_text("Workers")
        expect(row.locator(":scope > button").nth(3)).to_have_text("Release Review")
        expect(review).to_have_attribute("title", "Release Review: @review-a")
        expect(leaders).to_have_attribute("title", "Leaders: @lead-a, @lead-b")
        assert leaders.evaluate("button => button.classList.contains('mention-all-toggle')")
        page.evaluate("order => applyAgentPillOrder(order)",
                      [agents[name]["identity_id"] for name in reversed(agents)])
        expect(row.locator(":scope > button").nth(3)).to_have_text("Release Review")
        expect(row.locator(".mention-toggle").first).to_have_attribute("data-agent", "review-a")

        first_lead = row.locator('[data-agent="lead-a"]')
        second_lead = row.locator('[data-agent="lead-b"]')
        first_lead.click()
        expect(leaders).to_have_attribute("aria-pressed", "false")
        leaders.click()
        expect(leaders).to_have_attribute("aria-pressed", "true")
        expect(second_lead).to_have_class("mention-toggle active")
        expect(workers).to_have_attribute("aria-pressed", "false")
        if screenshot:
            row.screenshot(path=str(screenshot))
        leaders.click()
        expect(leaders).to_have_attribute("aria-pressed", "false")
        expect(first_lead).to_have_class("mention-toggle")
        all_agents.click()
        expect(leaders).to_have_attribute("aria-pressed", "true")
        expect(workers).to_have_attribute("aria-pressed", "true")
        all_agents.click()

        def wakes(name, text):
            queue = directory / "data" / "identity_triggers" / agents[name]["identity_id"]
            return [entry for path in queue.glob("*.json")
                    if text in (entry := json.loads(path.read_text(encoding="utf-8")))["text"]]

        input_box = page.locator("#input")
        for text, targets in (
            ("@LeAdErS leader test", {"lead-a", "lead-b"}),
            ("@wOrKeRs worker test", {"worker-a"}),
            ("@RELEASE-REVIEW review test", {"review-a"}),
        ):
            input_box.fill(text)
            input_box.press("Enter")
            expect(input_box).to_have_value("")
            deadline = time.monotonic() + 4
            while not all(wakes(name, text) for name in targets):
                assert time.monotonic() < deadline, (text, targets)
                page.wait_for_timeout(50)
            assert {name for name in agents if wakes(name, text)} == targets

        response = page.request.post(f"{url}/api/roles/review-a", data={"role": ""},
                                     headers={"X-Session-Token": page.evaluate("SESSION_TOKEN")})
        assert response.ok
        expect(review).to_have_count(0)
        expect(leaders).to_have_count(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="role-mentions-", dir=args.work_dir) as work_dir, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"),
        )
        check_browser(browser.new_page(viewport={"width": 1200, "height": 800}), Path(work_dir), args.screenshot)
        browser.close()
    print("PASS: role pill order, tooltips, binary selection, typed routing, and role removal")


if __name__ == "__main__":
    main()
