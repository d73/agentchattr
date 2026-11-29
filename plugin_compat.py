"""Host bindings for the legacy Orch workflow plugin."""

from functools import partial
import json
from uuid import NAMESPACE_URL, uuid5

from plugin_host import RegistrationError


_LEGACY_SERVICE_NAMES = frozenset({
    "publish_orch_gate",
    "read_orch_gate",
    "publish_orch_workflow",
    "publish_orch_history_event",
    "read_orch_workflow",
    "activate_orch_workflow",
    "complete_orch_workflow",
    "list_orch_workflow_actions",
    "subscribe_orch_events",
})


class _ServiceLookup:
    def __init__(self, common, transition_job, bind_legacy):
        self._common = common
        self.transition_job = transition_job
        self._bind_legacy = bind_legacy

    def __getattr__(self, name):
        # The installed plugin asks for these services during register(host).
        if name in _LEGACY_SERVICE_NAMES:
            return self._bind_legacy()[name]
        return getattr(self._common, name)


def reset_plugin_integration(bridge):
    bridge.orch_job_auth = None
    bridge.orch_presence_changed = None


def prepare_plugin(settings, services, *, app, bridge, jobs, store, registry, agents, data_dir):
    identity = settings.get("assignee")
    channel = settings.get("channel")
    bindings = None
    events = None

    def transition_job(job_id, event, *, actor, actor_kind, expected_scope, **details):
        if (bindings is None or actor_kind != "orch" or not isinstance(expected_scope, dict)
                or not {"channel", "type"}.issubset(expected_scope)
                or not isinstance(identity, str) or actor != identity):
            raise ValueError("Job plugin transitions require a scoped Orch actor")
        if event == "reopen":
            raise ValueError("Job reopen requires a committed approval request")
        return jobs.transition_job(job_id, event, actor=actor, actor_kind=actor_kind,
                                   expected_scope=expected_scope, **details)

    def bind_legacy():
        nonlocal bindings, events
        if bindings is None:
            from orch_events import OrchEvents
            from orch_workflow import (
                complete_orch_workflow, list_orch_workflow_actions, publish_orch_history_event,
                publish_orch_workflow, read_orch_workflow,
            )

            if all(isinstance(item, str) and item.strip() for item in (identity, channel)):
                events = OrchEvents(channel, identity, jobs, data_dir / "orch-reset-receipts.sqlite3")
            bindings = {
                "publish_orch_gate": partial(_publish_orch_gate, jobs, store),
                "read_orch_gate": jobs.read_orch_gate,
                "publish_orch_workflow": partial(publish_orch_workflow, jobs, store),
                "publish_orch_history_event": partial(publish_orch_history_event, jobs),
                "read_orch_workflow": partial(read_orch_workflow, jobs, store),
                "activate_orch_workflow": jobs.activate_orch_workflow,
                "complete_orch_workflow": partial(complete_orch_workflow, jobs, store),
                "list_orch_workflow_actions": partial(list_orch_workflow_actions, jobs, store),
                "subscribe_orch_events": events.subscribe if events is not None else None,
            }
        return bindings

    def publish_online_worker(name):
        worker = registry.get_instance(name)
        if worker and worker["base"] == "codex" and worker["state"] == "active":
            events.roster_changed(registry.get_all(), agents.get_status())

    def activate():
        if bindings is None or not isinstance(identity, str) or not identity.strip():
            return
        if bridge.orch_job_auth is not None:
            raise RegistrationError("only one plugin can activate the Orch workflow integration")
        if events is not None:
            store.on_message(events.message_added, committed_only=True)
            app.state.orch_events = events
            bridge.orch_presence_changed = publish_online_worker
        bridge.orch_job_auth = (identity, data_dir.resolve() / ".orchestrator.env")

    return _ServiceLookup(services, transition_job, bind_legacy), activate


def _publish_orch_gate(jobs, store, job_uid, *, coordinator, gate, revision, choices, text, operation_id):
    def add_card(channel, binding, source_message_id):
        # Reuse the card if persisting the separate Job record needs a retry.
        key = json.dumps([job_uid, coordinator, gate, revision, operation_id])
        card_uid = str(uuid5(NAMESPACE_URL, "agentchattr:orch-gate:" + key))
        metadata = {"orch_gate": binding, "choices": choices, "resolved": False}
        parent = store.get_by_id(source_message_id) if source_message_id is not None else None
        for message in reversed(store.get_orch_workflow_messages(channel, job_uid)):
            workflow = (message.get("metadata") or {}).get("orch_workflow", {})
            if workflow.get("prompt_id") == message["id"]:
                parent = message
                break
        card = store.add(coordinator, text, msg_type="decision", channel=channel,
                         reply_to=parent["id"] if parent and parent["channel"] == channel else None,
                         metadata=metadata, uid=card_uid, sender_kind="agent", once=True)
        recorded = card.get("metadata") or {}
        if (card.get("type"), card.get("channel"), card.get("sender"), card.get("text"),
            recorded.get("orch_gate"), recorded.get("choices"), recorded.get("resolved")) != (
            "decision", channel, coordinator, text, binding, choices, False
        ):
            raise ValueError("Orch gate card binding does not match")
        return card["id"]

    return jobs.publish_orch_gate(job_uid, coordinator=coordinator, gate=gate, revision=revision,
                                  choices=choices, text=text, operation_id=operation_id, add_card=add_card)
