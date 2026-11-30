"""Exercise verified Job assignment over MCP and through a server restart."""

import asyncio
from contextlib import ExitStack
import json
from pathlib import Path
import re
import shutil
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from agents import take_identity_trigger
from jobs import JobStore
from test_readiness import LocalServerTestCase, base_url, reserve_ports


_LOOPBACK_SERVER = """
from pathlib import Path
import config_loader

load_config = config_loader.load_config

def isolated_config(root):
    config = load_config(Path({config_root!r}))
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    return config

config_loader.load_config = isolated_config
"""

_FAIL_SPOOL = """
import agents

def fail_spool(queue, entry):
    raise OSError("test: interruption before publishing an invitation")

agents._spool_trigger = fail_spool
"""


class JobAssignmentIntegrationTests(LocalServerTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.temp / "assignments"
        self.config_root = self.temp / "config"
        self.config_root.mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / "config.toml", self.config_root / "config.toml")
        with ExitStack() as stack:
            self.web, self.mcp, self.sse = [
                sock.getsockname()[1] for sock in reserve_ports(stack, 3)
            ]

    def start_assignment_server(self, *, fail_spool=False):
        bootstrap = _LOOPBACK_SERVER.format(config_root=str(self.config_root)) + (_FAIL_SPOOL if fail_spool else "")
        server = self.start_server(self.data.name, self.web, self.mcp, self.sse, before_run=bootstrap)
        self.wait_for_readiness(self.web, server, 200)
        return server[0]

    @staticmethod
    def headers(agent):
        return {"Authorization": f"Bearer {agent['token']}"} if agent else {}

    def post(self, route, *, agent=None, body=None):
        response = self.client.post(
            f"{base_url(self.web)}{route}", headers=self.headers(agent), json=body or {},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def register(self, name, role="worker"):
        body = {"base": "codex", "name": name}
        if role is not None:
            body["role"] = role
        return self.post("/api/register", body=body)

    def update_job_in_browser(self, job_id, fields):
        return self.job_request("PATCH", f"/api/jobs/{job_id}", fields)

    def job_request(self, method, route, fields=None, expected=200):
        origin = base_url(self.web)
        page = self.client.get(origin)
        self.assertEqual(page.status_code, 200)
        session = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)
        self.assertIsNotNone(session, "The local page did not provide its session credential.")
        response = self.client.request(
            method, f"{origin}{route}", json=fields,
            headers={"Origin": origin, "X-Session-Token": session[1]},
        )
        self.assertEqual(response.status_code, expected, response.text)
        return response.json()

    def tool(self, tool_name, agent=None, *, discard_response=False, **arguments):
        async def call():
            async with asyncio.timeout(8), httpx.AsyncClient(
                headers=self.headers(agent), trust_env=False,
            ) as client, streamable_http_client(
                f"{base_url(self.mcp)}/mcp", http_client=client,
            ) as (reader, writer, _):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)
                    if discard_response:
                        return None
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual(len(result.content), 1, result.content)
                    return result.content[0].text

        return asyncio.run(call())

    def job(self, tool_name, agent, **arguments):
        result = self.tool(tool_name, agent, **arguments)
        self.assertFalse(result.startswith("Error:"), result)
        return json.loads(result)

    def rejected(self, name, agent=None, **arguments):
        result = self.tool(name, agent, **arguments)
        self.assertTrue(result.startswith("Error:"), result)

    def assignment_wake(self, worker, job_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            event = take_identity_trigger(self.data, worker["identity_id"])
            if event is not None:
                wake = json.loads(event)
                self.assertEqual((wake["job_id"], wake["channel"]), (job_id, "general"))
                return
            time.sleep(0.05)
        self.fail(f"Job #{job_id} invitation did not reach the bound worker queue.")

    def test_waiting_on_round_trips_through_rest_and_mcp(self):
        self.start_assignment_server()
        creator = self.register("waiting-creator")
        worker = self.register("waiting-worker")
        invitation = self.job("job_assign", creator, title="Waiting fixture", assignee=worker["name"],
                              instructions="Set the waiting-on field.")
        job_id = invitation["job_id"]
        route = f"/api/jobs/{job_id}"
        self.assertIsNone(self.job_request("GET", route)["waiting_on"])
        self.rejected("job_set_waiting_on", worker, job_id=job_id, waiting_on="Derek")
        self.job("job_accept", worker, job_id=job_id, assignment_id=invitation["assignment_id"])
        self.rejected("job_set_waiting_on", creator, job_id=job_id, waiting_on="Derek")
        self.assertEqual(self.job("job_set_waiting_on", worker, job_id=job_id, waiting_on="derek")["waiting_on"],
                         "Derek")
        self.assertEqual(self.job("chat_read", worker, job_id=job_id)[0]["waiting_on"], "Derek")
        self.assertEqual(self.job_request("GET", "/api/jobs")[0]["waiting_on"], "Derek")
        self.assertEqual(self.update_job_in_browser(job_id, {"waiting_on": worker["name"]})["waiting_on"],
                         worker["name"])
        self.job_request("PATCH", route, {"waiting_on": False, "title": "Ignored"}, expected=400)
        self.assertEqual(self.job_request("GET", route)["title"], "Waiting fixture")
        self.assertIsNone(self.update_job_in_browser(job_id, {"waiting_on": None})["waiting_on"])
        self.assertIsNone(self.job_request("GET", route)["waiting_on"])
        self.job_request("GET", "/api/jobs/99999", expected=404)

    def test_full_spec_is_committed_verbatim_before_the_assignee_wakes(self):
        self.start_assignment_server()
        leader = self.register("spec-leader")
        worker = self.register("spec-worker")
        self.post(f"/api/heartbeat/{worker['name']}", agent=worker, body={"active": False})
        summary = "s" * 200
        spec = " \n" + "Detailed acceptance criteria.\n" * 50 + "Trailing whitespace. \n"
        self.assertGreater(len(spec), 1000)
        assigned = self.job("job_assign", leader, title="Long spec fixture", assignee=worker["name"],
                            instructions=f" \t{summary} \n", spec=spec)

        job_id = assigned["job_id"]
        self.assignment_wake(worker, job_id)
        accepted = self.job("job_accept", worker, job_id=job_id, assignment_id=assigned["assignment_id"])
        self.assertEqual((accepted["status"], accepted["instructions"]), ("core.active", summary))
        thread = self.job("chat_read", worker, job_id=job_id)
        header, posted_spec, invitation, work = thread
        self.assertEqual(posted_spec["text"], spec)
        self.assertEqual((posted_spec["sender"], posted_spec["sender_identity"]),
                         (leader["name"], leader["identity_id"]))
        self.assertEqual(header["spec_message_id"], posted_spec["id"])
        self.assertEqual(accepted["spec_message_id"], posted_spec["id"])
        for message in (invitation, work):
            self.assertIn(summary, message["text"])
            self.assertIn(f"message #{posted_spec['id']}", message["text"])

    def test_reconnected_and_fresh_leaders_use_mcp_with_legacy_config_present(self):
        server = self.start_assignment_server()
        leader = self.register("close-leader", role="Leader")
        retired = self.register("other-close-leader", role="Leader")
        worker = self.register("close-worker")
        sleeping = self.register("sleeping-leader", role="Leader")
        invitation = self.job("job_assign", leader, title="Close fixture", assignee=worker["name"],
                              instructions="Complete the fixture.")
        job_id = invitation["job_id"]
        self.job("job_accept", worker, job_id=job_id, assignment_id=invitation["assignment_id"])
        self.post(f"/api/deregister/{retired['name']}", agent=retired)
        self.stop_server(server)
        local = self.config_root / "config.local.toml"
        local.write_text(f'[job_leaders]\nidentity_ids = ["{retired["identity_id"]}"]\n', encoding="utf-8")
        self.start_assignment_server()
        log = (self.temp / f"{self.data.name}.log").read_text(encoding="utf-8")
        self.assertNotIn("Job leader approvals", log)
        self.assertNotIn(leader["token"], log)
        self.assertNotIn(retired["token"], log)

        header = self.job("chat_read", worker, job_id=job_id)[0]
        route = f"/api/jobs/{job_id}"
        self.assertEqual(self.job("job_set_waiting_on", leader, job_id=job_id, waiting_on="Derek")["waiting_on"],
                         "Derek")
        closer = self.register(retired["name"], role="Leaders")
        self.assertNotEqual(closer["identity_id"], retired["identity_id"])
        claimed = self.job("chat_claim", closer, sender="codex", name="renamed-closer")
        closer["name"] = claimed["confirmed_name"]
        self.assertEqual(self.job_request("GET", route)["waiting_on"], "Derek")
        self.rejected("job_set_waiting_on", closer, job_id=job_id, waiting_on=None)
        close_args = {"job_id": job_id, "expected_version": header["lifecycle"]["version"]}
        self.rejected("job_close", retired, **close_args)
        replacement = self.register(sleeping["name"], role=None)
        self.assertNotEqual(replacement["identity_id"], sleeping["identity_id"])
        self.assertEqual(self.job_request("GET", "/api/roles")[replacement["name"]], "Leader")
        self.rejected("job_close", replacement, **close_args)
        self.rejected("job_close", sleeping, **close_args)
        self.post(f"/api/deregister/{leader['name']}", agent=leader)
        new_assigner = self.register(leader["name"], role="Worker")
        self.rejected("job_set_waiting_on", new_assigner, job_id=job_id, waiting_on=None)
        role_route = f"/api/roles/{new_assigner['name']}"
        self.job_request("POST", role_route, {"role": "Leader"})
        self.assertIsNone(self.job("job_set_waiting_on", new_assigner, job_id=job_id, waiting_on=None)["waiting_on"])
        self.job_request("POST", role_route, {"role": ""})
        self.rejected("job_set_waiting_on", new_assigner, job_id=job_id, waiting_on="Derek")
        self.rejected("job_close", closer, channel="different-channel", **close_args)
        closed = self.job("job_close", closer, channel=header["channel"], **close_args)
        self.assertEqual((closed["status"], closed["closed_by"]), ("core.closed", closer["name"]))
        self.assertEqual(self.job("job_close", closer, **close_args), closed)
        stored = self.job_request("GET", route)
        self.assertEqual(stored["lifecycle"]["close_outcome"], "completed")
        self.assertIsNone(stored["waiting_on"])
        self.assertEqual(stored["messages"][-1]["sender_identity"], closer["identity_id"])
        self.assertEqual(stored["lifecycle_events"][-1]["actor_kind"], "job_leader")

    def test_verified_roles_can_assign_but_reused_names_do_not_inherit_authority(self):
        self.start_assignment_server()
        creator = self.register("assignment-creator", role="planner")
        worker = self.register("assignment-worker")
        stranger = self.register("assignment-stranger")
        new = {"title": "Fixture Job", "assignee": worker["name"], "instructions": "Review the fixtures."}

        self.rejected("job_assign", **new)
        assigned = self.job("job_assign", creator, **new)
        self.assertEqual((assigned["status"], assigned["state"]), ("core.todo", "pending"))
        worker_job = self.job(
            "job_assign", worker, title="Worker-created fixture", assignee=creator["name"],
            instructions="Review the other fixture.",
        )
        self.assertEqual(worker_job["assignee"], creator["name"])

        target = {"job_id": assigned["job_id"], "assignment_id": assigned["assignment_id"]}
        reassign = {"job_id": assigned["job_id"], "assignee": worker["name"], "instructions": "Updated work."}
        self.rejected("job_assign", stranger, **reassign)
        self.rejected("job_accept", stranger, **target)
        self.rejected("job_decline", stranger, **target)

        self.post(f"/api/deregister/{worker['name']}", agent=worker)
        replacement = self.register(worker["name"])
        self.assertNotEqual(replacement["identity_id"], worker["identity_id"])
        self.rejected("job_accept", replacement, **target)
        self.rejected("job_decline", replacement, **target)
        revised = self.job("job_assign", creator, **reassign)
        self.assertNotEqual(revised["assignment_id"], target["assignment_id"])
        self.rejected("job_accept", replacement, **target)

        self.post(f"/api/deregister/{creator['name']}", agent=creator)
        impostor = self.register(creator["name"], role="planner")
        self.assertNotEqual(impostor["identity_id"], creator["identity_id"])
        self.rejected("job_assign", impostor, **reassign)

        target["assignment_id"] = revised["assignment_id"]
        declined = self.job("job_decline", replacement, **target)
        self.assertEqual((declined["status"], declined["state"]), ("core.todo", "declined"))
        self.rejected("job_accept", replacement, **target)

    def test_browser_reassignment_or_status_change_invalidates_old_invitation(self):
        self.start_assignment_server()
        creator = self.register("browser-creator")
        worker = self.register("browser-worker")
        other = self.register("browser-other")

        for field, change, restore in (
            ("assignee", other["name"], worker["name"]),
            ("status", "core.active", "core.todo"),
        ):
            with self.subTest(field=field):
                assigned = self.job(
                    "job_assign", creator, title=f"Browser changes {field}",
                    assignee=worker["name"], instructions="Read the fixture.",
                )
                target = {"job_id": assigned["job_id"], "assignment_id": assigned["assignment_id"]}
                self.update_job_in_browser(assigned["job_id"], {field: change})
                self.rejected("job_accept", worker, **target)
                self.rejected("job_decline", worker, **target)
                self.update_job_in_browser(assigned["job_id"], {field: restore})
                self.rejected("job_accept", worker, **target)

    def test_missing_invitation_wake_and_lost_acceptance_response_recover(self):
        server = self.start_assignment_server(fail_spool=True)
        creator = self.register("recovery-creator")
        worker = self.register("recovery-worker")
        instructions = "Inspect the isolated recovery fixture."
        assigned = self.job(
            "job_assign", creator, title="Recover the assignment", assignee=worker["name"],
            instructions=instructions,
        )
        job_id = assigned["job_id"]
        assignment_id = assigned["assignment_id"]
        self.assertIsNone(take_identity_trigger(self.data, worker["identity_id"]))
        self.stop_server(server)

        server = self.start_assignment_server()
        self.post(f"/api/heartbeat/{worker['name']}", agent=worker, body={"active": False})
        self.assignment_wake(worker, job_id)
        thread = self.job("chat_read", worker, sender=worker["name"], job_id=job_id)
        self.assertEqual(thread[0]["assignment"]["assignment_id"], assignment_id)
        invitations = [message for message in thread[1:] if assignment_id in message["text"]]
        self.assertEqual(len(invitations), 1)

        target = {"job_id": job_id, "assignment_id": assignment_id}
        # Drop the first acceptance response before using it, then restart.
        self.tool("job_accept", worker, discard_response=True, **target)
        committed = JobStore(str(self.data / "jobs.json")).get(job_id)
        self.assertEqual(committed["lifecycle"]["core_id"], "core.active")
        dispatch_id = committed["assignment"]["dispatch_id"]
        self.assertTrue(dispatch_id)
        self.stop_server(server)

        self.start_assignment_server()
        recovered = self.job("job_accept", worker, **target)
        self.assertEqual((recovered["status"], recovered["state"]), ("core.active", "accepted"))
        self.assertEqual(recovered["instructions"], instructions)
        self.assertEqual(recovered["dispatch_id"], dispatch_id)
        self.assertEqual(self.job("job_accept", worker, **target), recovered)
        thread = self.job("chat_read", worker, sender=worker["name"], job_id=job_id)
        self.assertEqual(thread[0]["lifecycle"]["core_id"], "core.active")
        self.assertEqual([message["text"] for message in thread[1:]].count(instructions), 1)
        self.assertIsNone(take_identity_trigger(self.data, worker["identity_id"]))
