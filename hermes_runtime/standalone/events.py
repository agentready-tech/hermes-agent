"""Mail and native schedule admissions share the existing durable main inbox."""

import asyncio
import hashlib
import logging
import uuid

logger = logging.getLogger(__name__)
CRON_ORIGIN = "hermes-autonomous"


def is_main_schedule(job):
    return (job.get("origin") or {}).get("platform") == CRON_ORIGIN


def main_scheduling_enabled():
    """Include detached cron workers, which boot without activating the managed adapter."""
    from hermes_runtime.adapters.hermes import enabled
    from hermes_runtime.standalone.config import settings
    from hermes_constants import get_hermes_home

    return enabled() or settings(get_hermes_home()).get("enabled") is True


def validate_main_schedule(job):
    if (any(job.get(k) for k in ("script", "monitor_url", "context_from", "skills", "skill",
                                 "model", "provider", "base_url", "workdir", "reasoning_effort", "interpreter",
                                 "no_agent", "continuity", "attach_to_session"))
            or job.get("enabled_toolsets") is not None):
        raise ValueError("Main-inbox schedules accept prompts; put tool/script work and preferences in the prompt. "
                         "Scheduled work must continue the existing main session.")
    if job.get("deliver") not in (None, "", "local", "origin", "bot-chat") or job.get("failure_deliver"):
        raise ValueError("Main-inbox schedule delivery is automatic through the existing main conversation.")
    if job.get("monitor_script"):
        from hermes_runtime.standalone.schedule_monitor import validate_monitor_script
        validate_monitor_script(job["monitor_script"])


def main_schedule_options(arguments):
    """Reuse the host-side cron tool even when terminal commands execute in Docker."""
    if not main_scheduling_enabled():
        return {}
    validate_main_schedule(arguments)
    from agent.delegation_context import is_delegated_child_process_context
    from hermes_runtime.adapters.state import resolve_home

    origin = main_schedule_origin()
    # Only the tool dispatch knows the creator. All managed schedules share the same platform.
    if not is_delegated_child_process_context() and resolve_home(arguments.get("session_id")):
        origin["timer_target"] = "main"
    return {"deliver": "local", "origin": origin}


def main_schedule_origin():
    # This marks the main inbox, not a creator-owned delivery destination.
    return {"platform": CRON_ORIGIN, "chat_id": "main"}


def manual_schedule_context(job):
    if is_main_schedule(job):
        return ("Triggered via cronjob(action='run'). The timer admits this prompt into the existing main "
                "conversation; this reports admission, not completion of the task.")
    return ("Triggered via cronjob(action='run'). The job executes in its own fresh cron session; "
            "this reports its outcome.")


def enqueue(prompt, source, event_id, metadata=None, *, before_write=None):
    from hermes_runtime.adapters.inbox import HomeInbox
    from hermes_runtime.events import event_prompt
    if not str(prompt).strip() or not event_id or not source:
        raise ValueError("An event requires nonempty content, source and stable event_id")
    content = event_prompt(prompt, source, event_id, metadata)
    inbox = HomeInbox()
    identity, pending = inbox.enqueue(content, before_write=before_write)
    if pending:
        from hermes_runtime.adapters.turns import forward_to_active_turn
        try:
            original = dict(inbox.pending()).get(identity)
            if original is not None:
                forward_to_active_turn(original)
        except (OSError, RuntimeError):
            # Admission is already durable. The bound backend will wake it even
            # if the active turn closes between accepting the receipt and IPC.
            logger.info("Event accepted; active-turn handoff deferred to inbox recovery")
    return {"message_id": identity, "pending": pending}


def scheduled_prompt_id(source, event_id):
    return f"main-{source}-" + hashlib.sha256(event_id.encode()).hexdigest()


def _admit_scheduled_prompt(prompt, event_id, metadata, *, source="cron", before_write=None):
    from hermes_runtime.adapters.state import main_gateway_origin, current_home_session_id
    from hermes_runtime.events import event_prompt
    from tools.delegate_project_recovery import publish_wakeup

    # The committed main route owns all proactive replies, regardless of which
    # interface created the timer. Never revive a stale creator-surface pin.
    origin = main_gateway_origin()
    if not origin:
        if source == "cron":
            return enqueue(prompt, source, event_id, metadata, before_write=before_write)
        from hermes_runtime.adapters.inbox import HomeInbox

        identity, _ = HomeInbox().enqueue(event_prompt(prompt, source, event_id, metadata), before_write=before_write)
        return {"message_id": identity}
    target = current_home_session_id()
    origin = {**origin, "origin_session_id": target}
    identity = scheduled_prompt_id(source, event_id)
    publish_wakeup(
        identity, target, origin, event_prompt(prompt, source, event_id, metadata),
        goal="Run the scheduled prompt in the main conversation",
        before_write=before_write,
    )
    return {"message_id": identity}


def assignment_route(aid):
    from contextlib import closing
    import sqlite3
    from hermes_constants import get_hermes_home

    path = get_hermes_home() / "state.db"
    if not path.exists():
        return None
    with closing(sqlite3.connect(path)) as conn:
        if not any(r[1] == "generation" for r in conn.execute("PRAGMA table_info(assignments)")):
            return None
        return _assignment_route(conn, aid)


def _assignment_route(conn, aid):
    from hermes_runtime.adapters.state import resolve_home
    from tools.assignments import ancestors

    chain = list(ancestors(conn, aid))
    if not resolve_home(chain[-1]["parent_session_id"]):
        raise ValueError("Timer assignment is outside this conversation")
    target = next((a for a in chain if a["executor_id"]), None)
    if target:
        return {"assignment_id": target["assignment_id"], "generation": target["generation"],
                "executor": target["executor_id"]}
    return {"assignment_id": aid, "generation": 0, "executor": None}


class _TimerRejected(Exception):
    """Abort the delivery transaction without acknowledging a handoff."""


def _check_main_timer(conn, aid, route):
    from tools.delegate_project_store import _assignment_state

    # The monitor runs outside the writer lock. Revalidate under BEGIN IMMEDIATE
    # using the delivery connection, independent of the executor's archive flag.
    state = _assignment_state(conn, aid)
    if state == "paused":
        raise _TimerRejected("assignment_paused")
    if state != "open" or _assignment_route(conn, aid) != route:
        raise _TimerRejected("assignment_closed")


def _timer_mail(route, prompt, metadata):
    from tools.delegate_project_store import _transaction, _assignment_state
    from tools.delegate_mail_store import write_mail_row
    from tools.delegate_mail import publish_pending_mail
    from hermes_runtime.adapters.state import current_home_session_id, main_gateway_origin

    key = f"timer:{metadata['job_id']}:{metadata['execution_id']}"
    root = current_home_session_id()
    origin = main_gateway_origin()
    if not origin:
        return False, "Missing timer route", "", "missing_route"
    with _transaction() as conn:
        row = conn.execute("""SELECT p.session_id FROM assignments a JOIN delegated_projects p ON p.subagent_id=a.executor_id
            WHERE a.assignment_id=? AND p.subagent_id=? AND a.generation=? AND p.archived=0""",
            (route["assignment_id"],route["executor"],route["generation"])).fetchone()
        if not row or _assignment_state(conn, metadata["assignment_id"]) != "open":
            return False, "Inactive timer target", "", "assignment_paused"
        # Session compression can change both endpoints between retries.
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        existing = conn.execute(
            "SELECT message_id,content_hash FROM delegation_mail WHERE event_key=? "
            "AND json_extract(origin_json,'$.timer')=?", (key, key)
        ).fetchone()
        if existing:
            if existing[1] != digest:
                raise ValueError("Timer execution already names a different message")
            message_id = existing[0]
        else:
            receipt = write_mail_row(conn, {
                "identity": "agent-mail-" + uuid.uuid4().hex,
                "root_id": root,
                "self_id": root,
                "target": row[0],
                "event_id": key,
                "content": prompt,
                "digest": digest,
                "kind": "message",
                "origin": {**origin, **route, "wake": True, "timer": key, "timer_assignment": metadata["assignment_id"]},
            })
            message_id = receipt["message_id"]
    publish_pending_mail()
    return True, "Queued for assignment", message_id, None


def _check_job_assignment_gate(job, metadata):
    from cron.jobs import _assignment_gate_action, _assignment_status_map, _job_assignment_id
    from hermes_time import now as _hermes_now

    aid = _job_assignment_id(job)
    has_table, statuses = _assignment_status_map((aid,) if aid else ())
    action = _assignment_gate_action(job, has_table, statuses, _hermes_now())
    if action == "disable":
        return False, "Schedule expired or linked assignment is closed", "", "assignment_closed"
    if action == "skip":
        return False, "Linked assignment is paused or blocked", "", "assignment_paused"
    if aid:
        if job.get("assignment_route") and assignment_route(aid) != job["assignment_route"]:
            return False, "Superseded timer", "", "assignment_closed"
        metadata["assignment_id"] = aid
    return None


def admit_cron(job, *, extra_prompt=None, cancel_event=None, execution_id=None):
    """Return an admission receipt, never claim the model has finished the task.

    Only jobs explicitly created for this inbox take this path. Native scripts,
    monitors and other jobs keep their normal execution and delivery semantics.
    """
    if not is_main_schedule(job):
        if main_scheduling_enabled():
            raise ValueError("Separate-session cron runs are disabled for managed Hermes. "
                             "Create a main-inbox schedule with cronjob_manage or hermes-autonomous schedule.")
        return None
    from hermes_runtime.adapters.hermes import enabled
    from hermes_runtime.standalone.config import activate_home
    from hermes_constants import get_hermes_home
    validate_main_schedule(job)
    if cancel_event is not None and cancel_event.is_set():
        return False, "Schedule cancelled before admission", "", "cancelled"
    if not enabled():
        activate_home(get_hermes_home())
    request_id = execution_id or job.get("execution_id") or uuid.uuid4().hex
    job["execution_id"] = request_id
    job.pop("_managed_monitor_no_change", None)
    metadata = {"job_id": job["id"], "execution_id": request_id}
    blocked = _check_job_assignment_gate(job, metadata)
    if blocked is not None:
        return blocked
    from cron.scheduler import _apply_monitor_gate
    job_id = job["id"]
    early, extra_prompt, monitor_context = _apply_monitor_gate(
        job, job_id, job.get("name") or job_id, extra_prompt,
    )
    if early is not None:
        if early[0]:
            job["_managed_monitor_no_change"] = True
        return early
    if monitor_context is not None:
        metadata["untrusted_monitor_observation"] = monitor_context
    prompt = "\n\n".join(p for p in (job.get("prompt"), extra_prompt) if p)
    # Keep the executor snapshot for generation checks even when main owns delivery.
    if job["origin"].get("timer_target") != "main" and (job.get("assignment_route") or {}).get("executor"):
        return _timer_mail(job["assignment_route"], prompt, metadata)
    return _admit_job_prompt(job_id, request_id, prompt, metadata, job.get("assignment_route"))


def review_ended_timer(job):
    """Ask main to settle an open assignment without replaying the timer's instructions."""
    from cron.jobs import list_assignment_jobs

    aid = job["assignment_id"]
    route = job.get("assignment_route")
    if not route:
        return False

    def check(conn):
        _check_main_timer(conn, aid, route)
        if list_assignment_jobs(aid, active_only=True):
            raise _TimerRejected("another_timer")

    jid = job["id"]
    prompt = (f"The last scheduled check for assignment {aid} has ended. Review the saved results. "
              "Do not repeat the scheduled action. Close completed work or record the outstanding "
              "blocker and next step. Report the outcome to the user.")
    try:
        _admit_scheduled_prompt(prompt, f"{jid}:ended", {"assignment_id": aid, "job_id": jid},
                                before_write=check)
    except _TimerRejected:
        return False
    return True


def _admit_job_prompt(job_id, request_id, prompt, metadata, route):
    from functools import partial

    guard = partial(_check_main_timer, aid=metadata["assignment_id"], route=route) if route else None
    try:
        receipt = _admit_scheduled_prompt(prompt, f"{job_id}:{request_id}", metadata, before_write=guard)
    except _TimerRejected as exc:
        return False, "Timer assignment is inactive or superseded", "", str(exc)
    response = f"Queued for main: {receipt['message_id']}. Timer handoff saved; see main history for task outcome."
    return True, response + "\n", response, None


async def watch_home(port, token):
    """The bound native backend is the only consumer; reconnect after recoverable errors."""
    from hermes_runtime.adapters.startup import resume_after_bind
    while True:
        try:
            await resume_after_bind(port, token)
        except Exception as error:  # health: allow BLE001 -- transport error text may contain a secret URL
            logger.warning("Autonomous inbox recovery deferred (%s)", type(error).__name__)
        await asyncio.sleep(2)


def schedule(prompt, when, name=None):
    from cron.scheduler import create_job_with_scheduler_registration
    return create_job_with_scheduler_registration(prompt=prompt, schedule=when, name=name, deliver="local",
                                                  origin=main_schedule_origin())
