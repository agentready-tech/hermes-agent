"""Reusable project delegates built with the native child runner and completion delivery."""

import contextvars
import hashlib
import json
import logging
import time
import uuid

from tools import assignment_dependencies as deps
from tools.delegate_project_store import ProjectStore, _transaction, message_assignment_id

logger = logging.getLogger(__name__)
_collect_project_results = contextvars.ContextVar("_collect_project_results", default=False)


def _origin():
    from tools.delegate_tool_dispatch import _capture_origin
    from tools.async_delegation import _capture_routing_origin
    wake, ui, _, _, delivery = _capture_origin()
    return {"session_key": wake, "origin_session_id": wake, "origin_ui_session_id": ui,
            "wake": delivery, **_capture_routing_origin()}


def _dispatch_origin(parent, background):
    origin = _origin()
    from tools.delegate_tool_dispatch import _resolve_async_session_key
    # Capture the owning route before child construction changes the task-local session id.
    # A raw API id and a push Gateway route are different delivery contracts.
    route, ui = _resolve_async_session_key(parent, origin.get("origin_ui_session_id", ""))
    origin = {**origin, "session_key": route, "origin_ui_session_id": ui}
    if background is not None:
        from tools.delegate_tool_dispatch import _resolve_async_wake_sid
        # Persistent and ephemeral model spawns must use the same turn policy.
        # The captured history-consumer flag alone does not describe push delivery.
        capable = _resolve_async_wake_sid(origin.get("origin_session_id", ""), origin.get("wake", False))
        origin = {**origin, "wake": bool(background and capable is not None)}
    # A push channel's API wake id is empty. Persist its actual gateway route,
    # just as ephemeral delegates do, before a child or recovery worker rebinds context.
    route, ui = _resolve_async_session_key(parent, origin.get("origin_ui_session_id", ""))
    origin = {**origin, "session_key": route, "origin_ui_session_id": ui}
    if getattr(parent, "_delegate_depth", 0) > 0:
        origin = {**origin, "wake": False}
        if getattr(parent, "_assignment_claim", None):
            from tools.delegate_mail_store import MailStore
            with MailStore(parent) as mail:
                origin.update(mail.routing_origin(mail.self_id), wake=False, project_mail_root=mail.root_id)
    if not origin.get("wake"):
        origin["mail_results"] = True
    return origin


def _publish_completed(store, project, message, result):
    """Repair the crash window between project receipt and native completion publication."""
    from tools.async_delegation import _persist_completion, _persist_dispatch
    from tools.process_registry import process_registry
    origin = json.loads(message["origin_json"])
    if not origin.get("wake"):
        return
    with _transaction() as conn:
        row = conn.execute("SELECT state,owner_pid,owner_started_at FROM async_delegations WHERE delegation_id=?", (message["message_id"],)).fetchone()
    if row and row[0] not in ("running", "finalizing"):
        return
    from tools.async_delegation import _owner_liveness
    alive = _owner_liveness()
    if row and (alive is None or alive(row[1], row[2])):
        return
    event = {"type": "async_delegation", "delegation_id": message["message_id"],
        "parent_session_id": store.parent_id, "origin_session_id": origin.get("origin_session_id", ""),
        "goal": f"Project {project['project_key']} ({project['subagent_id']}): {project['goal']}",
        "status": result.get("status", "failed"), "summary": result.get("summary"),
        "error": result.get("error"), "dispatched_at": message["accepted_at"],
        "completed_at": message.get("completed_at") or time.time(), **{k: v for k, v in origin.items() if k != "wake"}}
    event["session_key"] = event.get("session_key") or store.parent_id
    if not row:
        _persist_dispatch({**event, "status": event["status"]})
    if _persist_completion(event, result) is not False:
        process_registry.completion_queue.put(event)


def _build_child(parent, store, project, message):
    from tools.delegate_tool import _build_child_preserving_parent_tools, _load_config, _resolve_delegation_credentials
    from tools.delegate_tool_dispatch import _capture_origin
    _, owner_ui, owner_transport, owner_record, _ = _capture_origin()
    cfg = _load_config()
    creds = _resolve_delegation_credentials(cfg, parent)
    sid = store.resolve(project["session_id"])
    child = _build_child_preserving_parent_tools(task_index=0, goal=project["goal"], context=project["context"],
        toolsets=None, model=creds.get("model"), max_iterations=cfg.get("max_iterations", 250), task_count=1,
        parent_agent=parent, session_id=sid, subagent_id=project["subagent_id"], override_provider=creds["provider"],
        override_base_url=creds["base_url"], override_api_key=creds["api_key"],
        override_api_mode=creds["api_mode"], override_request_overrides=creds.get("request_overrides"),
        override_panel_go=creds.get("panel_go"),
        override_acp_command=creds.get("command"), override_acp_args=creds.get("args"), routing_cfg=cfg)
    child.ephemeral_system_prompt = store.instruction(project["subagent_id"], child.ephemeral_system_prompt)
    child._persistent_project_id = project["subagent_id"]
    options = json.loads(message["options_json"])
    child._assignment_id = (
        message_assignment_id(message)
        or project.get("assignment_id")
        or getattr(parent, "_assignment_id", None)
    )
    child._delegation_id = message["message_id"]
    if message.get("generation") is not None:
        from tools.assignments import native_schema
        child._assignment_claim = message["claim_token"]
        child._resource_ticket = message.get("resource_ticket")
        child.tools = native_schema(child)
    elif child._assignment_id and getattr(parent, "_delegate_depth", 0):
        child._assignment_helper = True
    child._progress_identity_ref["delegation_id"] = message["message_id"]
    child._delegate_owner_kwargs = {"owner_session_id": owner_ui or None,
        "owner_transport": owner_transport, "owner_session_record": owner_record}
    workspace = json.loads(project["workspace_json"])
    child._persistent_cwd = workspace.get("cwd")
    child._delegate_existing_worktree = workspace.get("worktree")
    if child._delegate_existing_worktree:
        from pathlib import Path
        if not Path(child._delegate_existing_worktree["path"]).is_dir():
            child.close()
            raise ValueError("The project's saved worktree is missing; restore it before resuming this project")
    child._delegate_save_workspace = lambda info: _save_workspace(parent, project["subagent_id"], info)
    history = store.history(sid) if store.session_exists(sid) else []
    # A crash may have already admitted this exact user row; continue from that request,
    # without inserting a second copy or discarding completed tool results.
    pending = next((m for m in reversed(history) if m.get("role") == "user" and m.get("message_id") == message["message_id"]), None)
    if pending and options.get('agent_mail_id') and pending.get('display_kind') == 'agent_message':
        metadata = pending.get('display_metadata') or {}
        if not metadata.get('agent_mail_delivery_id'):
            pending = None  # An ordinary mail delivery can reuse a reserved ID.
    text = message["content"]
    mail_metadata = None
    if options.get("agent_mail_wake") and not pending:
        from tools.delegate_mail_work import MailboxDeferred, stage_mail_input
        try:
            text, mail_metadata = stage_mail_input(child, message, history)
        except MailboxDeferred:
            child.close()
            raise
    if getattr(child, "_assignment_claim", None) and not pending:
        from tools.assignments import AssignmentStore
        from hermes_runtime.adapters.assignments_turn import reset_turn_state, touch_assignment
        reset_turn_state(child)
        touch_assignment(child, child._assignment_id)
        with AssignmentStore(child) as assignments:
            current = assignments.get(child._assignment_id)
            keys = ("assignment_id", "step_key", "goal", "criteria", "constraints", "revision", "required_steps",
                    "missing_steps", "resources", "open_children", "accepted_id", "stage", "blocker", "unblock")
            context = {k: current[k] for k in keys}
            with _transaction() as conn:
                context.update(deps.materials_for_child(conn, current))
            context["children"] = [{k: c[k] for k in ("assignment_id", "title", "step_key", "executor_id",
                "generation", "revision", "status", "report_id", "accepted_id", "blocker", "unblock",
                "depends_on", "dependency_state", "dependency_held", "dependency_issue", "waiting_for", "dependency_message_id", "dependency_reports") if k in c}
                for c in assignments.list() if c["assignment_id"] != child._assignment_id]
            accepted = store.db._read_one("SELECT evidence,reason,result_json FROM delegated_project_messages WHERE message_id=?",
                                          (current["accepted_id"],))
            if accepted:
                context["accepted"] = dict(accepted)
            feedback = store.db._read_one(
                "SELECT content FROM delegated_project_messages WHERE assignment_id=? AND event_key LIKE 'return:%' "
                "AND rowid > COALESCE((SELECT rowid FROM delegated_project_messages WHERE message_id=?),0) "
                "ORDER BY rowid DESC LIMIT 1", (child._assignment_id, current["accepted_id"]))
            if feedback:
                context["feedback"] = feedback[0]
            context["instructions"] = (
                "Submit your own result in the final reply. Your parent reviews and closes your assignment. "
                "Sending a message does not submit a report. For a wait specify blocker and unblock. "
                "Only separate mandatory child assignments belong in required_steps. Leave it empty for a leaf. "
                "For each missing_steps key, check for a child with that exact step_key and revision. "
                "When delegating, pass the child's assignment_id to spawn. For depends_on, prepare one named "
                "project now. It starts after acceptance without polling. Review only a child's current non-null "
                "report_id via close(accept_report_id,reason,evidence) or return feedback via send(report_id)."
            )
        text += "\n[Assignment] " + json.dumps(context, ensure_ascii=False)
    child._delegate_output_schema = options.get("output_schema")
    if options.get("output_schema"):
        from tools.delegation_output_schema import append_output_contract
        text = append_output_contract(text, options["output_schema"])
    if not pending:
        child._delegate_images = options.get("images")
    manager = getattr(parent, "_memory_manager", None)
    if manager and not pending:
        try:
            facts = manager.prefetch_all(text, session_id=sid)
            if facts:
                text += "\n\nRelevant memory (verify its sources):\n" + facts
        except Exception:
            logger.warning("Project memory recall failed", exc_info=True)
    child._delegate_resume_kwargs = {"conversation_history": history,
                                   "persist_user_platform_id": message["message_id"]}
    if mail_metadata:
        child._delegate_resume_kwargs.update(persist_user_display_kind="agent_message", persist_user_display_metadata=mail_metadata)
    if pending:
        from tools.delegate_project_resume import resume_input
        text = resume_input(child, history, text)
    return child, text


class _SyncJoin:
    def __init__(self):
        import threading
        self._lock = threading.Lock()
        self._open = True
        self._results = []

    def claim_or_detach(self, result):
        with self._lock:
            if not self._open:
                return True
            self._results.append(result)
            return False

    def unclaim(self, result):
        with self._lock:
            for index in range(len(self._results) - 1, -1, -1):
                if self._results[index] is result:
                    del self._results[index]
                    return

    def close(self):
        with self._lock:
            self._open = False
            return list(self._results)


def _run(parent, store, project, message, child, text, *, sync_join=None):
    from tools.delegate_mail_work import prepare_result_mail
    from tools.delegate_tool import _run_child_lifecycle
    try:
        from tools.assignment_resources import worker
        with worker(child):
            result = _run_child_lifecycle(task_index=0, goal=text, child=child, parent_agent=parent,
                                          **child._delegate_owner_kwargs)
        result.update(subagent_id=project["subagent_id"], session_id=child.session_id,
                      project=project["project_key"], message_id=message["message_id"])
        envelope = prepare_result_mail(parent, project, message, result)
        if not store.settle(project, message, result, sync_join=sync_join, result_envelope=envelope):
            return {"status": "cancelled", "message_id": message["message_id"]}
        return result
    except Exception as exc:
        logger.debug("Persistent project execution failed", exc_info=True)
        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "summary": None,
                  "subagent_id": project["subagent_id"], "session_id": project["session_id"]}
        try:
            envelope = prepare_result_mail(parent, project, message, result)
            store.settle(project, message, result, sync_join=sync_join, result_envelope=envelope)
        except Exception:
            store.release(message)
            raise
        return result


def recover_projects(parent, project_ids=None, *, collect_results=None):
    """Drain saved project inputs; a dead worker never owns the durable project identity."""
    with ProjectStore(parent) as store:
        return _recover_projects(parent, store, project_ids, collect_results=collect_results)


def _recover_projects(parent, store, project_ids=None, *, collect_results=None):
    from tools.delegate_tool import _get_max_concurrent_children, is_spawn_paused
    if is_spawn_paused():
        return []
    from concurrent.futures import wait
    from tools.daemon_pool import DaemonThreadPoolExecutor
    from tools.thread_context import propagate_context_to_thread
    projects = store.projects()
    if project_ids is not None:
        projects = [project for project in projects if project["subagent_id"] in project_ids]
    if not projects:
        return []
    if collect_results is None:
        collect_results = _collect_project_results.get()
    sync_join = _SyncJoin() if collect_results and not getattr(parent, "_project_mail_origin", None) else None
    executor = DaemonThreadPoolExecutor(max_workers=_get_max_concurrent_children())
    token = _collect_project_results.set(False)
    try:
        futures = [executor.submit(propagate_context_to_thread(_recover_project_scoped), parent, project, sync_join)
                   for project in projects]
    finally:
        _collect_project_results.reset(token)
    pending = set(futures)
    interrupted = False
    mail_ready = False
    from agent.delegation_mail import has_mail
    try:
        while pending:
            if getattr(parent, "_interrupt_requested", False):
                interrupted = True
                break
            if has_mail(parent, ordinary_only=True):
                mail_ready = True
                break
            _, pending = wait(pending, timeout=0.1)
        joined = sync_join.close() if sync_join is not None else []
        done_results = [result for future in futures if future.done() and not future.cancelled() for result in future.result()]
        if interrupted or mail_ready:
            seen = {id(item) for item in done_results}
            done_results.extend(item for item in joined if id(item) not in seen)
        return done_results
    finally:
        if sync_join is not None:
            sync_join.close()
        executor.shutdown(wait=not (interrupted or mail_ready), cancel_futures=interrupted)


def _recover_project_scoped(parent, project, sync_join=None):
    with ProjectStore(parent) as store:
        return _recover_project(parent, store, project, sync_join=sync_join)


def _recover_project(parent, store, project, *, sync_join=None):
    from tools.async_delegation import dispatch_async_delegation
    from tools.delegate_tool import _get_max_concurrent_children
    from tools.delegate_mail_work import MailboxDeferred, prepare_result_mail, recover_result_mail
    target = getattr(parent, "_resource_wake", None)
    if target and not store.existing_message_for_project(project["subagent_id"], target[2]):
        return []
    recover_result_mail(parent, store, project)
    outcomes = []
    for receipt in store.receipts(project["subagent_id"]):
        _publish_completed(store, project, receipt, json.loads(receipt["result_json"]))
    if project["archived"]:
        return outcomes
    while not getattr(parent, "_interrupt_requested", False) and (message := _claim_project_input(parent, store, project)) is not None:
        try:
            result = store.committed_result(project, message)
            if result:
                envelope = prepare_result_mail(parent, project, message, result)
                if not store.settle(project, message, result, sync_join=sync_join, result_envelope=envelope):
                    continue
                _publish_completed(store, project, message, result)
                outcomes.append(result)
                continue
            if message.get("resource_ticket"):
                from tools.assignment_resources import still_claimed
                if not still_claimed(message):
                    store.release(message)
                    break
            child, text = _build_child(parent, store, project, message)
        except MailboxDeferred as deferred:
            store.release(message)
            if deferred.pending_delivery:
                break
            continue
        except Exception:
            store.release(message)
            raise
        origin = json.loads(message["origin_json"])
        if origin.get("wake"):
            # Capture each iteration's objects, never the loop's mutable cells.
            def runner(p=project, m=message, c=child, t=text):
                try:
                    with ProjectStore(parent) as worker_store:
                        return _run(parent, worker_store, p, m, c, t)
                finally:
                    recover_projects(parent)
            from contextlib import ExitStack
            with ExitStack() as cleanup:
                cleanup.callback(store.release, message)
                cleanup.callback(child.close)
                handle = dispatch_async_delegation(goal=f"Project {project['project_key']}: {project['goal']}",
                    context=project["context"], toolsets=None, role="leaf", model=child.model,
                    session_key=origin.get("session_key") or store.parent_id, parent_session_id=store.parent_id,
                    origin_ui_session_id=origin.get("origin_ui_session_id", ""),
                    origin_session_id=origin.get("origin_session_id", ""),
                    delegation_id=message["message_id"], routing_origin=origin, runner=runner,
                    interrupt_fn=lambda sid=project["subagent_id"], m=message: _pause_child(parent, sid, m),
                    max_async_children=_get_max_concurrent_children())
                if handle["status"] == "dispatched":
                    cleanup.pop_all()
                else:
                    handle = {**handle, "message_id": message["message_id"]}
            outcomes.append(handle)
            break
        result = _run(parent, store, project, message, child, text, sync_join=sync_join)
        outcomes.append(result)
    return outcomes


def _claim_project_input(parent, store, project):
    from tools.delegate_mail_work import ensure_mail_input
    if not getattr(parent, "_resource_wake", None):
        ensure_mail_input(parent, store, project)
    return store.claim(project)


def include_projects(parent, payload, query=""):
    if getattr(parent, "_session_db", None) is None:
        return payload
    payload.update(project_action(parent, "list", query=query))
    if payload.get("projects"):
        payload.pop("note", None)
    return payload


def _resolve_assignment_id(parent, assignment_id, *, fallback=None):
    raw = assignment_id if assignment_id is not None else (fallback or getattr(parent, "_assignment_id", None))
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    from tools.assignments import TERMINAL_STATUSES, AssignmentStore, canonical_assignment_id, is_assignment_id, owns_main

    cid = canonical_assignment_id(raw.strip() if isinstance(raw, str) else raw)
    if not is_assignment_id(cid):
        raise ValueError(f"Invalid assignment_id: {raw!r}")
    if assignment_id is not None and not (owns_main(parent) or getattr(parent, "_assignment_claim", None)):
        raise ValueError("An assignment requires a verified owner")
    if owns_main(parent) or getattr(parent, "_assignment_claim", None):
        with AssignmentStore(parent) as astore:
            asgn = astore.get(cid)
        if asgn["status"] in TERMINAL_STATUSES:
            raise ValueError(f"Assignment {cid} is {asgn['status']} and cannot accept new work")
        if asgn["status"] == "paused" and not asgn.get("dependency_message_id"):
            raise ValueError(
                f"Assignment {cid} is paused; resume it with action='assignment', op='update', "
                "status='active' before spawning or messaging workers"
            )
    return cid


def _activate_assignment(parent, assignment_id):
    """Explicit new work on a blocked/waiting assignment is the parent's decision to continue it.

    Called only after the spawn/send arguments are validated, so a rejected call never
    mutates the assignment; without it the claim loop would hold the input forever."""
    from tools.assignments import AssignmentStore, _touch, owns_main

    if not assignment_id or not owns_main(parent):
        return
    with AssignmentStore(parent) as astore:
        if astore.get(assignment_id)["status"] not in ("blocked", "waiting"):
            return
        astore.update(assignment_id, status="active")
    _touch(parent, assignment_id)


def _touch_parent_assignment(parent, assignment_id):
    from tools.assignments import is_assignment_id, owns_main

    if assignment_id and is_assignment_id(assignment_id) and owns_main(parent):
        from hermes_runtime.adapters.assignments_turn import touch_assignment

        touch_assignment(parent, assignment_id)


def project_action(parent, action, *, tasks=None, subagent_id=None, message=None,
                   query="", event_id=None, background=None, assignment_id=None, replace_generation=None, report_id=None):
    from tools.assignments import is_assignment_id

    if action in ("send", "read", "stop", "archive") and is_assignment_id(subagent_id):
        raise ValueError(
            f"'{subagent_id}' is an assignment ID, not a subagent worker ID. "
            "Use delegate_task(action='assignment', ...) for assignments, or pass a project-... subagent_id."
        )
    if replace_generation is not None and (type(replace_generation) is not int or replace_generation < 1):
        raise ValueError("replace_generation requires the current positive integer generation")
    if report_id and (action != "send" or replace_generation is not None):
        raise ValueError("Return feedback to the same executor via send")
    with ProjectStore(parent) as store:
        store.replace_generation = replace_generation
        store.report_id = report_id
        if report_id:
            event_id = "return:" + report_id
        return _project_action(
            parent, store, action, tasks, subagent_id, message, query, event_id, background,
            assignment_id=assignment_id,
        )


def _spawn_keys(store, tasks):
    if not tasks or any(not isinstance(t.get("goal"), str) or not t["goal"].strip() for t in tasks):
        raise ValueError("Use a nonempty goal on every persistent task")
    existing = {p["project_key"]: p for p in store.projects()}
    keys = []
    for task in tasks:
        key = task.get("project")
        if "project" in task and (not isinstance(key, str) or not key.strip()):
            raise ValueError("project must be a nonempty string")
        if task.get("context") is not None and not isinstance(task["context"], str):
            raise ValueError("Project context must be text")
        if task.get("group"):
            raise ValueError("Persistent project messages return independently; omit group on project tasks")
        key = key.strip() if key else ("task-" + uuid.uuid4().hex)
        if saved := existing.get(key):
            if saved["archived"]:
                raise ValueError("A project in this batch is archived; choose another key")
        keys.append(key)
    return keys


def _spawn_seed(aid, task):
    text = task["goal"] + ("\n\n" + task["context"] if task.get("context") else "")
    options = {k: task[k] for k in ("images", "output_schema") if task.get(k) is not None}
    stable = [aid, text, options] if aid else [text, options]
    return text, options, "spawn:" + hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


def _enqueue_spawn(parent, store, tasks, origin, assignment_id):
    from tools.delegate_tool_progress import _resolve_workspace_hint

    aid = _resolve_assignment_id(parent, assignment_id)
    keys = _spawn_keys(store, tasks)
    store.assign = bool(assignment_id and len(tasks) == 1 and aid != getattr(parent, "_assignment_id", None))
    store.explicit_assignment = store.assign and bool(tasks[0].get("project"))
    if aid:
        from tools.assignment_resources import validate
        with _transaction() as conn:
            validate(conn, aid, store.assign, origin)
            if not store.explicit_assignment:
                deps.prepare(conn, aid, origin, explicit=False, replacing=False)
    if store.replace_generation is not None and not store.assign:
        raise ValueError("Replacement requires one explicit assignment")
    if store.assign:
        used = {p["project_key"]:p["assignment_id"] for p in store.projects()}
        keys = [f"{key}:{aid}" if used.get(key) not in (None,aid) else key for key in keys]
    plans = [(task, key, *_spawn_seed(aid, task)) for task, key in zip(tasks, keys, strict=True)]
    if store.replace_generation is not None:
        plans = [(task, key, text, options, f"{seed}:replace:{store.replace_generation}")
                 for task, key, text, options, seed in plans]
    existing = {p["project_key"]: p["subagent_id"] for p in store.projects()}
    # A replayed identical spawn adds no work, so it must not unblock the assignment.
    if not store.assign and any(key not in existing or store.existing_message_id(existing[key], seed) is None
           for _, key, _, _, seed in plans):
        _activate_assignment(parent, aid)
    entries = []
    for task, key, text, options, seed in plans:
        project = store.create(key, task["goal"], task.get("context"), _resolve_workspace_hint(parent),
                               assignment_id=aid)
        mid = store.enqueue(project, text, origin, seed, options, assignment_id=aid)
        entries.append({"subagent_id": project["subagent_id"], "session_id": project["session_id"],
                        "project": project["project_key"], "message_id": mid, "assignment_id": aid})
    _touch_parent_assignment(parent, aid)
    return entries


def _enqueue_send(parent, store, subagent_id, message, origin, event_id, assignment_id):
    project = store.get(subagent_id)
    aid = _resolve_assignment_id(parent, assignment_id, fallback=project.get("assignment_id"))
    if not isinstance(message, str) or not message.strip():
        raise ValueError("A nonempty project message is required")
    if project["archived"]:
        raise ValueError("Project is archived")
    # A retried event_id is the same input: report it without unblocking or unpausing anything.
    mid = store.existing_message_id(subagent_id, event_id)
    previous = store.message(mid) if mid else None
    if previous and assignment_id and previous["assignment_id"] != aid:
        raise ValueError("Conflicting assignment input")
    if previous and (store.report_id or previous["dependency_start_json"]):
        if previous["assignment_id"] != aid or previous["content"] and previous["content"] != message:
            raise ValueError("Conflicting return for this report")
    if mid is None:
        store.assign = bool(aid and aid != getattr(parent, "_assignment_id", None))
        store.explicit_assignment = bool(assignment_id)
        if not store.assign:
            from tools.assignment_resources import validate
            with _transaction() as conn:
                validate(conn, aid, False, origin)
            _activate_assignment(parent, aid)
            store.pause(subagent_id, False)
        mid = store.enqueue(project, message, origin, event_id, assignment_id=aid)
    _touch_parent_assignment(parent, aid)
    return [{"subagent_id": project["subagent_id"], "session_id": project["session_id"],
             "message_id": mid, "assignment_id": aid}]


def _explain_pending(store, action, entry, receipt, results):
    """An accepted input that no worker claimed must say why instead of looking queued."""
    from tools.delegate_tool import is_spawn_paused

    mid = entry["message_id"]
    if receipt.get("generation"):
        from tools.assignment_resources import description
        with _transaction() as conn:
            if details := description(conn, receipt):
                entry.update(details)
                return
    rejected = next((r for r in results if r.get("message_id") == mid and r.get("status") != "dispatched"), None)
    if is_spawn_paused():
        reason = "spawn_paused"
    elif rejected is not None:
        reason = rejected.get("reason") or rejected.get("error") or rejected.get("status") or "not_claimed"
    else:
        reason = store.pending_reason(receipt)
    entry["pending_reason"] = reason
    logger.warning("Project input stayed pending: subagent_id=%s message_id=%s action=%s reason=%s assignment_id=%s",
                   entry["subagent_id"], mid, action, reason, entry.get("assignment_id"))


def _project_action(parent, store, action, tasks, subagent_id, message, query, event_id, background=None, *, assignment_id=None):
    if action == "list":
        from tools.async_delegation import suppress_read_completions

        projects = store.projects(query)
        fields = ("subagent_id", "session_id", "project_key", "goal", "assignment_id",
                  "status", "last_status", "last_summary", "last_message_id")
        returned = projects[:50]
        read_ids = [
            p["last_message_id"] for p in returned
            if p.get("status") not in ("pending", "running") and p.get("last_message_id")
            and p.get("last_summary") is not None
        ]
        if read_ids:
            suppress_read_completions(store.db, read_ids, parent_session_id=store.parent_id)
        return {"projects": [{k: p[k] for k in fields if k in p} for p in returned], "project_count": len(projects)}
    if action in ("stop", "archive"):
        store.get(subagent_id)
        if not store.pause(subagent_id, archive=action == "archive"):
            from tools.delegate_tool_registry import interrupt_subagent
            interrupt_subagent(subagent_id)
        return {"subagent_id": subagent_id, "status": "archived" if action == "archive" else "paused"}
    if action == "read":
        from tools.async_delegation import suppress_read_completions

        project = store.get(subagent_id)
        with _transaction() as conn:
            done_rows = conn.execute(
                "SELECT message_id FROM delegated_project_messages WHERE subagent_id=? AND state NOT IN ('pending', 'running')",
                (subagent_id,),
            ).fetchall()
        read_ids = [r[0] for r in done_rows if r and r[0]]
        if read_ids:
            suppress_read_completions(store.db, read_ids, parent_session_id=store.parent_id)
        sid = store.resolve(project["session_id"])
        history = store.history(sid) if store.session_exists(sid) else []
        reports = [dict(r) for r in store.db._read_all(
            "SELECT message_id,revision,result_json,decision,reason FROM delegated_project_messages "
            "WHERE subagent_id=? AND assignment_id=? AND generation IS NOT NULL AND result_json IS NOT NULL "
            "ORDER BY rowid DESC LIMIT 5", (subagent_id, project["assignment_id"]))]
        note = "Recent conversation excerpt; use session_search with this session_id for older evidence."
        if project["assignment_id"]:
            note += (" This history includes intermediate states. Check assignment list for the current report_id. "
                     "If null, nothing is ready for acceptance. Never accept a mail ID.")
        return {"reports": reports, "project": {k: v for k, v in project.items() if k != "instruction"}, "messages": [{"role": m["role"], "content": str(m.get("content") or "")[:2000]} for m in history[-12:]],
                "note": note}
    origin = _dispatch_origin(parent, background)
    if action == "spawn":
        entries = _enqueue_spawn(parent, store, tasks, origin, assignment_id)
    elif action == "send":
        entries = _enqueue_send(parent, store, subagent_id, message, origin, event_id, assignment_id)
    else:
        raise ValueError("Unknown project action")
    if store.blocked_return:
        return store.blocked_return
    if len(entries) == 1:
        receipt = store.message(entries[0]["message_id"])
        if receipt["dependency_start_json"] and receipt["state"] == "pending":
            reason = store.pending_reason(receipt)
            if reason != "not_claimed":
                entries[0].update(status="pending", generation=receipt["generation"], pending_reason=reason)
                return {"projects": entries, "results": []}
    token = _collect_project_results.set(True)
    try:
        results = recover_projects(parent)
    finally:
        _collect_project_results.reset(token)
    for entry in entries:
        receipt = store.message(entry["message_id"])
        entry["generation"] = receipt.get("generation")
        entry["status"] = receipt["state"]
        if receipt["result_json"]:
            entry["result"] = json.loads(receipt["result_json"])
        if entry["status"] == "pending":
            _explain_pending(store, action, entry, receipt, results)
    order = {entry["message_id"]: index for index, entry in enumerate(entries)}
    results.sort(key=lambda result: order.get(result.get("message_id") or result.get("delegation_id"), len(order)))
    return {"projects": entries, "results": results}


def _pause_child(parent, subagent_id, message=None):
    from tools.delegate_tool_registry import interrupt_subagent
    if message and message.get("resource_ticket"):
        from tools.assignment_resources import pause_claim
        return pause_claim(message)
    with ProjectStore(parent) as store:
        store.pause(subagent_id)
    return interrupt_subagent(subagent_id)


def _save_workspace(parent, subagent_id, info):
    with ProjectStore(parent) as store:
        store.save_workspace(subagent_id, info)


def recover_project_work(parent, project_ids=None):
    """Root turn entry: replay accepted inputs even when the model does not call delegation."""
    if getattr(parent, "_session_db", None) is None:
        return
    names = getattr(parent, "valid_tool_names", ())
    if not isinstance(names, (set, list, tuple, frozenset)) or "delegate_task" not in names:
        return
    try:
        recover_projects(parent, project_ids)
    except Exception:
        logger.exception("Could not resume pending project delegates; inputs remain saved")
