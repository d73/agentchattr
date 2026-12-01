"""Server-owned escalation for Jobs that have gone quiet."""

import logging
import re
import time
import uuid

from job_lifecycle import ACTIVE


log = logging.getLogger(__name__)
DEFAULT_INTERVAL_MINUTES = 15


class WatchdogConflict(ValueError):
    pass


def eligible(job, operator):
    waiting_on = (job.get("waiting_on") or "").casefold()
    return job["lifecycle"]["core_id"] == ACTIVE and waiting_on not in ("derek", operator.casefold())


def reset_state(job, now):
    state = {"activity_at": now, "cycle": uuid.uuid4().hex}
    snooze = (job.get("_watchdog") or {}).get("snoozed_until")
    if snooze is not None and snooze > now:
        state["snoozed_until"] = snooze
    return state


def public_state(job, now):
    state = job.get("_watchdog") or {}
    deadline = state.get("snoozed_until")
    return {
        "stalled": bool(state.get("stage")),
        "snoozed_until": deadline if deadline is not None and now < deadline else None,
    }


def interval_seconds(config):
    minutes = config.get("job_watchdog", {}).get("interval_minutes", DEFAULT_INTERVAL_MINUTES)
    if type(minutes) is not int or minutes < 1:
        raise ValueError("job_watchdog.interval_minutes must be a positive integer")
    return minutes * 60


class JobWatchdog:
    def __init__(self, jobs, messages, registry, agents, operator, interval, presence, *, clock=time.time):
        self.jobs = jobs
        self.messages = messages
        self.registry = registry
        self.agents = agents
        self.operator = operator
        self.interval = interval
        self.presence = presence
        self.clock = clock

    def tick(self, confirmed_offline=()):
        now = self.clock()
        operator = self.operator()
        for job in self.jobs.list_all(status=ACTIVE):
            job_id = job["id"]
            self._deliver_wake(job_id, operator)
            try:
                sent = self.jobs.tick_watchdog(
                    job_id, now, operator,
                    lambda current, state: self._plan(current, state, operator, now, confirmed_offline), self._publish,
                )
                if sent:
                    self._deliver_wake(job_id, operator)
                    return  # Pace a backlog across Jobs after startup.
            except OSError:
                log.exception("Could not deliver the watchdog alert for Job #%s", job_id)

    def action(self, job_id, action, minutes=None):
        operator = self.operator()
        result = self.jobs.watchdog_action(job_id, self.clock(), operator, action, minutes, self._reping)
        if result is not None and action == "reping":
            self._deliver_wake(job_id, operator)
        return result

    def _deliver_wake(self, job_id, operator):
        try:
            self.jobs.deliver_watchdog_wake(job_id, operator, self._wake)
        except OSError:
            log.exception("Could not queue the watchdog wake for Job #%s", job_id)

    def _worker(self, job, confirmed_offline=()):
        name = job.get("waiting_on") or job.get("assignee") or ""
        assignment = job.get("assignment") or {}
        if name and not job.get("waiting_on") and assignment.get("state") == "accepted" and (
            name == assignment.get("assignee_name")
        ):
            identity = assignment["assignee_identity_id"]
            instance = self.registry.get_active_instance_by_identity(identity)
            if instance is None:
                known = self.registry.get_instance(name, include_reclaimable=True)
                offline = (not known or known["identity_id"] != identity
                           or name in confirmed_offline or self.presence(name) is False)
                return name, None, False if offline else None
            name = instance["name"]
        else:
            instance = self.registry.get_instance(name) if name else None
        if instance is not None and instance["state"] == "active":
            return name, instance["identity_id"], self.presence(name)
        return name, None, False if name in confirmed_offline else None

    def _leader(self, job):
        assignment = job.get("assignment") or {}
        leader_id = assignment.get("assigned_by_identity_id")
        assigned = self.registry.get_active_instance_by_identity(leader_id) if leader_id else None
        if not leader_id and job.get("created_by"):
            assigned = self.registry.get_instance(job["created_by"])
        candidates = [assigned, *self.registry.get_all().values()]
        for instance in candidates:
            if instance is None:
                continue
            name, identity = instance["name"], instance["identity_id"]
            if self.registry.has_active_leader_authority(name, identity) and self.presence(name) is True:
                return name, identity
        return None, None

    def _plan(self, job, state, operator, now, confirmed_offline):
        previous = state.get("stage")
        if previous == "operator" or now < state.get("sent_at", state["activity_at"]) + self.interval:
            return None
        worker, worker_id, online = self._worker(job, confirmed_offline)
        if previous is None and online is not False:
            return self._status_check(job, worker, worker_id, state["cycle"], "worker")
        worker_label = " ".join(worker.split()).replace("@", "＠")
        context = f"Waiting on {worker_label}" if worker_label else "No assignee or Waiting-on recipient"
        if online is False:
            context += " (Offline)"
        if previous == "leader":
            title = " ".join(job["title"].split()).replace("@", "＠")
            return self._alert(job, state["cycle"], "operator", operator, None,
                               f"watchdog escalation. {title}. {context}.")
        leader, leader_id = self._leader(job)
        leader_context = "" if leader else "No leader is currently online. "
        return self._alert(job, state["cycle"], "leader", leader, leader_id,
                           f"{context}. {leader_context}Check for a branch, PR, or unfinished edits before reassigning.")

    def _reping(self, job):
        worker, identity, online = self._worker(job)
        if identity is None or online is False:
            raise WatchdogConflict("The current Job recipient has no available registration to re-ping.")
        return self._status_check(job, worker, identity, uuid.uuid4().hex, "reping")

    def _status_check(self, job, worker, identity, cycle, stage):
        context = "" if worker else "No assignee or Waiting-on recipient. "
        return self._alert(job, cycle, stage, worker, identity, context +
                           "Share your current work or blocker in the Job and directly mention anyone you need.")

    @staticmethod
    def _alert(job, cycle, stage, target, identity, detail):
        job_id = job["id"]
        url = f"/?job={job_id}"
        # Browser mentions use the room username, while agent mentions use exact chat IDs.
        name_pattern = r"[^@\r\n]+" if stage == "operator" else r"[a-zA-Z0-9][a-zA-Z0-9-]*"
        address = f"@{target} " if target and re.fullmatch(name_pattern, target) else ""
        binding = {"job_id": job_id, "job_uid": job["uid"], "job_url": url, "stage": stage}
        return {
            "stage": stage, "channel": job["channel"], "target": target, "identity": identity,
            "uid": f"job-watchdog-{job['uid']}-{cycle}-{stage}",
            "metadata": {"job_watchdog": binding},
            "text": f"{address}Job #{job_id} ({url}) needs a status update. {detail}",
        }

    def _publish(self, alert):
        self.messages.add("system", alert["text"], msg_type="system", channel=alert["channel"],
                          sender_kind="system", metadata=alert["metadata"], uid=alert["uid"], once=True)

    def _wake(self, alert):
        identity = alert["identity"]
        instance = self.registry.get_active_instance_by_identity(identity) if identity else None
        if instance is None:
            return
        binding = alert["metadata"]["job_watchdog"]
        job_id = binding["job_id"] if alert["stage"] in ("worker", "reping") else None
        self.agents.trigger_sync(instance["name"], message=f"system: {alert['text']}",
                                 channel=alert["channel"], job_id=job_id, identity_id=identity,
                                 alert_uid=alert["uid"])

    def prune_receipts(self):
        self.agents.prune_watchdog_receipts(self.jobs.pending_watchdog_wake_uids)
