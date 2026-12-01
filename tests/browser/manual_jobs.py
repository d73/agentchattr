"""Exercise manual Jobs in headless Chromium against isolated API fixtures."""

import argparse
import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def check(page, url, screenshots):
    errors, sockets, requests = [], [], {}
    active = {"id": 2, "uid": "active-job", "title": "Check launch behavior", "channel": "general",
              "status": "open", "body": "Verify the normal launch path.", "messages": []}
    closed = {"id": 3, "uid": "closed-job", "title": "Verify the portable build", "channel": "general",
              "status": "archived", "messages": [], "waiting_on": "Derek", "lifecycle": {
                  "core_id": "core.closed", "close_outcome": "completed", "version": 7,
              }}
    long_title = "Verify that the title tooltip still shows every word when a job title is truncated in a narrow Jobs panel"
    project = {"id": 39, "uid": "project-job", "title": long_title, "channel": "d8sleep", "status": "open"}
    legacy = {"id": 41, "uid": "legacy-job", "title": "Imported job", "status": "open"}
    agent_blocked = {"id": 4, "uid": "agent-blocked", "title": "Check process readiness", "channel": "general",
                     "status": "done", "assignee": "codex", "waiting_on": "claude"}
    todo = {"id": 5, "uid": "todo-job", "title": "Compare launch options", "channel": "general",
            "status": "open", "waiting_on": "Derek"}
    unblocked = {"id": 6, "uid": "unblocked-job", "title": "Read startup logs", "channel": "general",
                 "status": "done", "assignee": "codex", "waiting_on": None}
    pending_request = {"id": "review-request", "status": "pending", "job_version": 7}

    def message(number, text, *, kind="chat", metadata=None, sender="Codex"):
        return {"id": number, "type": kind, "text": text, "channel": "general",
                "sender": sender, "sender_kind": "agent", "time": "19:00", "metadata": metadata or {}}

    source = message(101, "Check the launch behavior on a clean setup.")
    proposal = message(102, "Proposed work", kind="job_proposal", metadata={
        "title": active["title"], "body": active["body"], "status": "pending",
    })
    historical = message(103, "Historical decision text", kind="decision", metadata={
        "choices": ["Retired action"], "resolved": False, "legacy_provider": {"id": "a"},
    })
    ordinary = message(104, "Which shell?", kind="decision", metadata={
        "choices": ["PowerShell", "Cmd"], "resolved": False,
    })
    card = message(105, "Job #3 reopen request: Recheck the build.", kind="decision", sender="system", metadata={
        "choices": ["Approve", "Decline", "Needs clarification"],
        "job_reopen": {"job_id": 3, "job_uid": closed["uid"], "expected_version": 7, "request_id": "review-request"},
    })

    def send(event_type, **data):
        sockets[-1].send(json.dumps({"type": event_type, **data}))

    def connect(socket):
        sockets.append(socket)
        send("agents", data={"codex": {"label": "Codex", "base": "codex", "state": "named"}})
        send("jobs", data=[closed, project, legacy, agent_blocked, todo, unblocked])
        send("history", messages=[source, proposal, historical, ordinary])
        send("history_complete", has_more={})

    def api(route):
        request = route.request
        path = urlsplit(request.url).path
        if request.method == "POST":
            requests.setdefault(path, []).append(request.post_data_json)
        if path == "/api/jobs/proposal-requests":
            return route.fulfill(json={"status": "queued"})
        if path == "/api/jobs" and request.method == "POST":
            return route.fulfill(json=active)
        if path == "/api/jobs/2/messages" and request.method == "POST":
            route.fulfill(json={"ok": True})
            send("job", action="message", data={"job_id": 2, "message": {
                "id": 1, "sender": "user", "type": "chat", "time": "19:00",
                "text": request.post_data_json["text"],
            }})
            return
        if path == "/api/jobs/3/reopen-requests":
            closed["reopen_requests"] = [pending_request.copy()]
            route.fulfill(json={"request": pending_request, "job": closed, "card_msg_id": 105})
            send("message", data=card)
            return
        if path == "/api/jobs/3/reopen-requests/review-request/decision":
            decision = request.post_data_json["decision"]
            updated = {**pending_request, "status": "approved" if decision == "approve" else "pending"}
            if decision == "approve":
                closed.update(status="done", lifecycle={"core_id": "core.active", "version": 8}, reopen_requests=[updated])
            route.fulfill(json={"request": updated, "job": closed})
            if decision == "approve":
                send("job", action="update", data=closed)
            return
        if path == "/api/messages/104/resolve_decision":
            chosen = request.post_data_json["choice"]
            route.fulfill(json={"ok": True})
            send("message_update", message={**ordinary, "metadata": {
                **ordinary["metadata"], "resolved": True, "chosen": chosen,
            }})
            return
        if path == "/api/sessions/active":
            return route.fulfill(json=None, body="null", content_type="application/json")
        if path == "/api/version_check":
            return route.fulfill(json={"state": "current"})
        return route.fulfill(json=[] if path.endswith(("/messages", "/roles")) else {})

    def capture(name, locator):
        if screenshots:
            locator.screenshot(path=screenshots / f"{name}.png", animations="disabled")

    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_chat_routes(page, connect)
    page.route("**/api/**", api)
    page.goto(url)
    source_bubble = page.locator('.message[data-id="101"]')
    source_bubble.locator(".chat-bubble").focus()
    source_bubble.get_by_role("button", name="Convert to Job").press("Enter")
    picker = page.get_by_label("Proposal Writer")
    expect(picker).to_have_value("antigravity")
    expect(picker.locator("option")).to_have_text(["Agy (Default)", "Claude", "Codex"])
    capture("convert-to-job", page.locator(".convert-job-dialog"))
    page.locator("#convert-job-modal").get_by_role("button", name="Create Job", exact=True).click()
    expect(page.locator("#convert-job-modal")).to_be_hidden()
    assert requests["/api/jobs/proposal-requests"] == [{"writer_base": "antigravity", "source_msg_id": 101}]
    historical_bubble = page.locator('.message[data-id="103"]')
    expect(historical_bubble.get_by_text(historical["text"])).to_be_visible()
    expect(historical_bubble.get_by_role("button", name="Retired action")).to_have_count(0)
    page.locator('.message[data-id="104"]').get_by_role("button", name="PowerShell").click()
    expect(page.locator('.message[data-id="104"] .decision-resolved')).to_contain_text("PowerShell")

    page.locator('.message[data-id="102"]').get_by_role("button", name="Accept").click()
    detail = page.locator("#jobs-conversation-view")
    expect(detail.get_by_text(active["title"])).to_be_visible()
    assert requests["/api/jobs"][0]["anchor_msg_id"] == 102
    detail.get_by_role("textbox", name="Job message").fill("@codex verify setup")
    detail.get_by_role("button", name="Send", exact=True).click()
    expect(detail.get_by_role("textbox", name="Job message")).to_have_value("")
    assert requests["/api/jobs/2/messages"][0]["text"] == "@codex verify setup"
    expect(detail.locator(".job-msg-text")).to_contain_text("@codex verify setup")
    capture("job-detail", detail)

    detail.get_by_role("button", name="Back to Jobs").click()
    listing = page.locator("#jobs-list-view")
    project_title = listing.locator('.job-card[data-id="39"] .job-title')
    expect(project_title).to_have_text(f"39 #d8sleep: {long_title}")
    expect(project_title).to_have_attribute("title", long_title)
    assert project_title.evaluate("element => element.scrollWidth > element.clientWidth")
    expect(listing.locator('.job-card[data-id="41"] .job-title')).to_have_text("41: Imported job")
    listing.locator(".jobs-group-header.archived").click()
    expect(listing.get_by_role("button", name=closed["title"])).to_be_visible()
    for job_id in (3, 5, 6):
        expect(listing.locator(f'.job-card[data-id="{job_id}"] .job-waiting-on')).to_have_count(0)
    active.update(status="done", assignee="codex", waiting_on="Derek", lifecycle={"core_id": "core.active"})
    send("job", action="update", data=active)
    human_pill = listing.locator('.job-card[data-id="2"] .job-assignment-manual + .job-waiting-on-human')
    agent_pill = listing.locator('.job-card[data-id="4"] .job-assignment-manual + .job-waiting-on-agent')
    expect(human_pill).to_have_text("Waiting on: Derek")
    expect(agent_pill).to_have_text("Waiting on: claude")
    assert human_pill.evaluate("(pill) => getComputedStyle(pill).color") != agent_pill.evaluate(
        "(pill) => getComputedStyle(pill).color"
    )
    capture("jobs-waiting-on", listing)
    send("job", action="update", data={**active, "waiting_on": None})
    expect(human_pill).to_have_count(0)
    capture("jobs-list", listing)
    listing.get_by_role("button", name=closed["title"]).click()
    detail.get_by_role("button", name="Request reopen").click()
    capture("job-reopen", detail)
    detail.get_by_role("textbox", name="Reason to reopen").fill("Recheck the build.")
    detail.locator("#job-reopen-form").get_by_role("button", name="Request reopen").click()
    expect(detail.get_by_text("Reopen request pending")).to_be_visible()
    assert requests["/api/jobs/3/reopen-requests"] == [
        {"job_uid": closed["uid"], "expected_version": 7, "reason": "Recheck the build."},
    ]
    reopen_card = page.locator('.message[data-id="105"]')
    reopen_card.get_by_role("button", name="Needs clarification").click()
    expect(reopen_card.get_by_text("You chose: Needs clarification")).to_be_visible()
    expect(detail.get_by_text("Reopen request pending")).to_be_visible()
    reopen_card.get_by_role("button", name="Approve").click()
    expect(reopen_card.get_by_text("You chose: Approve")).to_be_visible()
    expect(detail.locator(".job-toggle.active")).to_have_text("ACTIVE")
    expect(detail.get_by_text("Reopen request pending")).to_be_hidden()
    assert [body["decision"] for body in requests["/api/jobs/3/reopen-requests/review-request/decision"]] == [
        "clarify", "approve",
    ]
    assert not errors, errors


def check_watchdog(page, url):
    errors, requests, sockets = [], [], []
    held_snooze = []
    job = {"id": 7, "uid": "stalled-job", "title": "Review launch behavior",
           "channel": "general", "status": "done", "messages": [],
           "watchdog": {"stalled": True, "snoozed_until": None}}
    binding = {"job_id": job["id"], "job_uid": job["uid"], "job_url": "/?job=7", "stage": "operator"}

    def alert(number, **overrides):
        return {"id": number, "type": "system", "sender": "system", "channel": "general",
                "text": "The Job is stalled.", "time": "19:00",
                "metadata": {"job_watchdog": {**binding, **overrides}}}

    def send(event_type, **data):
        sockets[-1].send(json.dumps({"type": event_type, **data}))

    def connect(socket):
        sockets.append(socket)
        send("jobs", data=[job])
        send("history", messages=[
            alert(101), alert(102, stage="leader"), alert(103, job_uid="old-job"),
            alert(104, job_url="https://example.com"),
            {**alert(105), "metadata": {}},
        ])
        send("history_complete", has_more={})

    def action(route):
        assert route.request.headers.get("x-session-token") == "fixture-browser-token"
        requests.append(route.request.post_data_json)
        if len(requests) == 1:
            return route.fulfill(status=403, json={"error": "Operator authorization required"})
        if requests[-1].get("minutes") == 30:
            held_snooze.append(route)
            return None
        if requests[-1]["action"] == "snooze":
            job["watchdog"] = {"stalled": False, "snoozed_until": 4_102_444_800}
        route.fulfill(json=job)

    page.add_init_script("window.__SESSION_TOKEN__ = 'fixture-browser-token'")
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_chat_routes(page, connect)
    page.route("**/api/jobs/7/watchdog/actions", action)
    page.route("**/api/sessions/active", lambda route: route.fulfill(
        body="null", content_type="application/json",
    ))
    page.goto(f"{url}?job=7")
    detail = page.locator("#jobs-conversation-view")
    expect(detail.get_by_text(job["title"])).to_be_visible()
    expect(detail.get_by_text("Stalled", exact=True)).to_be_visible()
    detail.get_by_role("button", name="Back to Jobs").click()
    card = page.locator('.job-card[data-id="7"]')
    expect(card.get_by_text("Stalled", exact=True)).to_be_visible()

    operator = page.locator("#message-101")
    leader = page.locator("#message-102")
    expect(leader.get_by_role("link", name="Open Job #7")).to_be_visible()
    expect(leader.get_by_role("button", name="Re-ping agent")).to_have_count(0)
    for number in (104, 105):
        expect(page.locator(f"#message-{number} .job-watchdog-alert")).to_have_count(0)
    stale = page.locator("#message-103")
    stale.get_by_role("button", name="Re-ping agent").click()
    expect(stale.get_by_role("status")).to_have_text("The watchdog is unavailable for this Job.")
    assert requests == []

    operator.get_by_role("link", name="Open Job #7").click()
    expect(detail.get_by_text(job["title"])).to_be_visible()
    snooze = detail.get_by_role("button", name="Snooze watchdog")
    snooze.press("Enter")
    duration = detail.get_by_role("button", name="15 minutes")
    expect(duration).to_be_focused()
    duration.press("Escape")
    expect(snooze).to_be_focused()
    snooze.press("Enter")
    duration.press("Enter")
    expect(detail.get_by_role("status").filter(has_text="Operator authorization required")).to_be_visible()
    expect(duration).to_be_focused()
    thirty_minutes = detail.get_by_role("button", name="30 minutes")
    thirty_minutes.press("Enter")
    expect(thirty_minutes).to_be_disabled()
    expect(detail.get_by_text("Snoozing watchdog…")).to_be_visible()
    job["watchdog"] = {"stalled": False, "snoozed_until": 4_102_444_800}
    held_snooze.pop().fulfill(json=job)
    expect(detail.get_by_text("Watchdog snoozed.")).to_be_visible()
    expect(detail.get_by_text("Stalled", exact=True)).to_be_hidden()
    expect(snooze).to_have_attribute("title", re.compile("snoozed until"))

    job["watchdog"] = {"stalled": True, "snoozed_until": None}
    send("job", action="update", data=job)
    expect(detail.get_by_text("Stalled", exact=True)).to_be_visible()
    operator.get_by_role("button", name="Re-ping agent").click()
    expect(operator.get_by_role("status")).to_have_text("Agent re-ping sent.")
    operator.get_by_role("button", name="Snooze watchdog").click()
    operator.get_by_role("button", name="60 minutes").click()
    expect(operator.get_by_role("status")).to_have_text("Watchdog snoozed.")
    operator.get_by_role("button", name="Leave as-is").click()
    expect(operator.locator(".job-watchdog-alert")).to_have_count(0)
    expect(operator.get_by_text("The Job is stalled.")).to_be_visible()
    assert requests == [
        {"action": "snooze", "minutes": 15}, {"action": "snooze", "minutes": 30},
        {"action": "reping"}, {"action": "snooze", "minutes": 60},
    ]
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"))
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(8000)
            url = f"http://127.0.0.1:{server.server_port}/static/index.html"
            check(page, url, args.screenshots)
            page.close()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(8000)
            check_watchdog(page, url)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    print("PASS: manual proposal acceptance, Job mention request, reopen decision, and watchdog controls")


if __name__ == "__main__":
    main()
