"""Profile-local all-or-nothing reservations. Only ProjectStore.claim grants ownership."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import Any

Row = dict[str, Any]

logger = logging.getLogger(__name__)
executing = ContextVar("executing_resource_owner", default=None)


def normalize(resources, parents) -> list[str]:
    if resources is None:
        return []
    if not isinstance(resources, list) or any(
        not isinstance(k, str) or not k.strip() or any(unicodedata.category(c) == "Cc" for c in k)
        for k in resources
    ):
        raise ValueError("resources must be an array of nonempty keys without control characters")
    if resources and any(parent["resources"] for parent in parents):
        raise ValueError("Nested resource requests are forbidden. Declare all keys on one assignment.")
    return sorted({k.strip() for k in resources})


def validate(conn, aid, assigned, origin):
    if aid and conn.execute("SELECT 1 FROM assignments WHERE assignment_id=? AND resources_json!='[]'",
                            (aid,)).fetchone():
        if not assigned or not (origin.get("wake") or origin.get("project_mail_root")):
            raise ValueError("Resources require one explicit persistent assignment with a wake route")


def description(conn, data):
    if data.get("resources") == []:
        return {}
    row = conn.execute("""SELECT wait_key,reason FROM assignment_resource_requests
        WHERE assignment_id=? AND generation=?""", (data["assignment_id"], data["generation"])).fetchone()
    if row and row[1]:
        return {"pending_reason": "draining", "message": row[1]}
    if row and row[0]:
        return {"pending_reason": "resource_busy", "wait_key": row[0],
                "message": f"Ресурс {row[0]} занят. Поручение продолжится автоматически."}
    return {}


def _rows(conn: sqlite3.Connection, sql: str, args=()) -> list[Row]:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return [dict(row) for row in cursor.execute(sql, args)]


def _identity(r: Row) -> str:
    key = f"resource:{r['ticket']}:{r['generation']}:{r['message_id']}"
    return "project-recovery-" + hashlib.sha256(key.encode()).hexdigest()


def _suppress(conn, r):
    conn.execute("UPDATE async_delegations SET delivery_state='suppressed',delivery_claim=NULL "
                 "WHERE delegation_id=? AND delivery_state='pending'", (_identity(r),))


def _drop(conn, r):
    _suppress(conn, r)
    conn.execute("DELETE FROM assignment_resource_holds WHERE ticket=?", (r["ticket"],))
    conn.execute("DELETE FROM assignment_resource_requests WHERE ticket=?", (r["ticket"],))


def _eligible(conn: sqlite3.Connection) -> dict[str, Row]:
    from tools.assignment_dependencies import admissible
    from tools.delegate_project_store import _assignment_state, mail_input_available, project_owner

    rows = _rows(conn, """SELECT m.*,p.session_id,p.parent_session_id,p.assignment_id AS bound,a.resources_json
        FROM delegated_project_messages m JOIN delegated_projects p USING(subagent_id)
        JOIN assignments a ON a.assignment_id=m.assignment_id AND a.generation=m.generation
        AND a.executor_id=m.subagent_id WHERE a.resources_json!='[]' AND p.archived=0 AND p.paused=0
        AND m.state='pending' AND NOT EXISTS (SELECT 1 FROM delegated_project_messages other
            WHERE other.subagent_id=m.subagent_id AND other.state='running') ORDER BY m.rowid""")
    pending = {}
    for m in rows:
        aid = m["assignment_id"]
        origin = json.loads(m["origin_json"])
        if (aid in pending or aid != m["bound"] or _assignment_state(conn, aid) != "open"
                or not (origin.get("wake") or origin.get("project_mail_root")) or not admissible(conn, m)):
            continue
        mail_id = json.loads(m["options_json"]).get("agent_mail_id")
        if mail_id and not mail_input_available(conn, m, mail_id, m["session_id"]):
            continue
        owner = project_owner(conn, m)
        if _route_matches(conn, owner, origin):
            pending[aid] = owner
    return pending


def _route_matches(conn, message, origin):
    from tools.assignments import ancestors
    from tools.delegate_mail_store import same_session
    chain = list(ancestors(conn, message["assignment_id"]))
    root = chain[-1]["parent_session_id"]
    parent = message["parent_session_id"]
    if origin.get("project_mail_root") and not same_session(conn, origin["project_mail_root"], root):
        return False
    if not any(node["executor_id"] for node in chain[1:]):
        return same_session(conn, parent, root)
    if message["dependency_start_json"] and message.get("issuer") and origin.get("wake"):
        # Preview the new issuer's route for the wake. AGE-66 persists it only at claim.
        origin.update(wake=False, mail_results=True, project_mail_root=root)
        message["origin_json"] = json.dumps(origin)
    return bool(message.get("issuer") and origin.get("project_mail_root") and _issuers_available(conn, chain[1:]))


def _issuers_available(conn, issuers):
    return all(conn.execute("SELECT 1 FROM delegated_projects WHERE subagent_id=? AND paused=0 AND archived=0",
                            (node["executor_id"],)).fetchone() for node in issuers if node["executor_id"])


def _requests(conn: sqlite3.Connection) -> list[Row]:
    return _rows(conn, """SELECT r.*,m.state AS input_state,m.claim_token AS token,m.subagent_id,
        m.result_json,m.origin_json,p.paused,p.archived,p.session_id,p.parent_session_id,
        a.executor_id,a.resources_json,a.generation AS current_generation
        FROM assignment_resource_requests r JOIN delegated_project_messages m USING(message_id)
        JOIN delegated_projects p USING(subagent_id) JOIN assignments a ON a.assignment_id=r.assignment_id
        ORDER BY MAX(ticket,retry_after),retry_after,ticket""")


def _active(conn, r):
    from tools.assignments import ancestors
    from tools.delegate_project_store import _assignment_state
    return (not r["paused"] and not r["archived"] and r["generation"] == r["current_generation"]
            and r["subagent_id"] == r["executor_id"] and _assignment_state(conn, r["assignment_id"]) == "open"
            and _issuers_available(conn, list(ancestors(conn, r["assignment_id"]))[1:]))


def _running(conn, r):
    return r["input_state"] == "running" and r["claim_token"] == r["token"] and _active(conn, r)


def _effects(conn, r):
    return r["in_flight"] or r["process_ids_json"] != "[]" or conn.execute(
        "SELECT 1 FROM tool_operations WHERE resource_ticket=? AND state IN ('running','outcome_unknown')",
        (r["ticket"],)).fetchone()


def _retire(conn, r, pending):
    if r["state"] == "held" and _running(conn, r):
        return
    if r["state"] == "held" and _active(conn, r):
        waiting = json.loads(r["result_json"] or "{}").get("status") == "waiting"
        if r["input_state"] == "pending" and r["claim_token"] is None and pending:
            return
        if waiting and (pending or r["timer"]):
            # Keep the ticket, but retire this input's right to release it.
            if r["worker_done"] and not r["in_flight"] and r["claim_token"]:
                conn.execute("UPDATE assignment_resource_requests SET claim_token=NULL "
                             "WHERE ticket=? AND claim_token=?", (r["ticket"], r["claim_token"]))
            return
        if waiting and r["claim_token"] is None:
            _notify(conn, r, "Verification continuation unavailable. Review the unfinished assignment.")
    if not r["worker_done"] or _effects(conn, r):
        conn.execute("UPDATE assignment_resource_requests SET state='draining' WHERE ticket=?", (r["ticket"],))
        return
    _drop(conn, r)


def _failed(conn, r, reason):
    result = json.dumps({"status": "failed", "error": reason, "summary": reason})
    if conn.execute("""UPDATE delegated_project_messages SET state='failed',result_json=?,completed_at=?,
            published=1,owner_pid=NULL,claim_token=NULL WHERE message_id=? AND state IN ('running','pending')
            AND claim_token IS ?""", (result, time.time(), r["message_id"], r["claim_token"])).rowcount:
        conn.execute("UPDATE assignments SET report_id=? WHERE assignment_id=? AND generation=?",
                     (r["message_id"], r["assignment_id"], r["generation"]))
        if not r.get("reason"):
            _notify(conn, r, reason)


def _exhausted(conn, r):
    from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS
    return conn.execute("""SELECT 1 FROM async_delegations WHERE delegation_id=?
        AND (delivery_state='dropped' OR (delivery_state='delivered' AND delivery_attempts>=?))""",
        (_identity(r), _MAX_DELIVERY_ATTEMPTS)).fetchone()


def reconcile(conn: sqlite3.Connection, *, enroll: bool = False) -> list[Row]:
    """Run inside the caller's writer. Ready reserves priority, never physical keys."""
    from hermes_runtime.adapters.tool_operations import ToolOperationStore
    if not conn.execute("SELECT 1 FROM assignment_resource_requests LIMIT 1").fetchone() and (
        not enroll or not conn.execute("SELECT 1 FROM assignments WHERE resources_json!='[]' LIMIT 1").fetchone()
    ):
        return []
    pending = _eligible(conn)
    for r in _requests(conn):
        m = pending.get(r["assignment_id"])
        if r["state"] in ("held", "draining"):
            _retire(conn, r, m)
        elif not m or r["message_id"] != m["message_id"]:
            _drop(conn, r)
        elif _exhausted(conn, r):
            _failed(conn, r, "Resource wake delivery exhausted. Review and reassign.")
            _drop(conn, r)
            pending.pop(r["assignment_id"])
    if enroll:
        for m in pending.values():
            conn.execute("""INSERT INTO assignment_resource_requests(assignment_id,generation,message_id,state)
                VALUES (?,?,?,'queued') ON CONFLICT(assignment_id,generation) DO NOTHING""",
                (m["assignment_id"], m["generation"], m["message_id"]))
    ready, priority = [], set()
    for r in _requests(conn):
        m = pending.get(r["assignment_id"])
        if not m or r["generation"] != m["generation"] or r["state"] == "draining":
            continue
        keys = json.loads(r["resources_json"])
        if r["state"] == "held":
            if not r["worker_done"] or _effects(conn, r):
                continue
            if _exhausted(conn, {**m, "ticket": r["ticket"], "claim_token": None}):
                _failed(conn, {**m, "ticket": r["ticket"]}, "Continuation delivery exhausted. Review and reassign.")
                _drop(conn, r)
                continue
        else:
            conflict = ToolOperationStore.conflict(conn, keys)
            key = conflict[0] if conflict else next((k for k in keys if k in priority), None)
            state = "queued" if key else "ready"
            conn.execute("UPDATE assignment_resource_requests SET state=?,wait_key=? WHERE ticket=?",
                         (state, key, r["ticket"]))
            if key:
                continue
            priority.update(keys)
        ready.append({**m, "ticket": r["ticket"], "retained": r["state"] == "held"})
    return ready


def acquire(conn, row, data, actor, token, birth):
    from tools.delegate_mail_store import same_session
    target = getattr(actor, "_resource_wake", None)
    if not data["resources"]:
        return not target
    if getattr(actor, "_assignment_claim", None):
        from tools.assignments import active_input, can_delegate
        if not active_input(conn, actor) or not can_delegate(actor):
            return False
    for m in reconcile(conn, enroll=True):
        if m["message_id"] != row["message_id"]:
            continue
        if target and target != (m["ticket"], m["generation"], m["message_id"]):
            return False
        if not same_session(conn, m["parent_session_id"], actor.session_id):
            return False
        ticket = m["ticket"]
        conn.execute("""UPDATE assignment_resource_requests SET state='held',message_id=?,claim_token=?,owner_pid=?,
            owner_started_at=?,timer=0,worker_done=0,child_task_id=NULL,started=0,reason=NULL WHERE ticket=?""",
            (m["message_id"], token, os.getpid(), birth, ticket))
        if not conn.execute("SELECT 1 FROM assignment_resource_holds WHERE ticket=?", (ticket,)).fetchone():
            conn.executemany("INSERT INTO assignment_resource_holds VALUES (?,?)",
                             [(key, ticket) for key in data["resources"]])
        row["resource_ticket"] = ticket
        row["resource_continuation"] = m["retained"]
        return True
    return False


def _publish(ready: list[Row], *, replay: bool = False) -> int:
    from tools.delegate_project_recovery import publish_wakeup
    count = 0
    for m in ready:
        origin = json.loads(m["origin_json"])
        origin.update(mail_project_message_id=m["message_id"], resource_ticket=m["ticket"],
                      resource_generation=m["generation"])
        parent = origin.get("project_mail_root") or m["parent_session_id"]
        count += publish_wakeup(_identity(m), parent, origin, "Resume reserved assignment input", republish=replay)
    return count


@contextmanager
def operation_changes(inbox):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    token = set_hermes_home_override(inbox.home)
    try:
        with changes(inbox.transaction()) as conn:
            yield conn
    finally:
        reset_hermes_home_override(token)


@contextmanager
def _interrupt_after_commit(transaction):
    with transaction as conn:
        yield conn
        stopping = conn.execute("""SELECT m.subagent_id,r.claim_token FROM assignment_resource_requests r
            JOIN delegated_project_messages m USING(message_id) WHERE r.state='draining' AND NOT r.worker_done
            AND r.claim_token IS NOT NULL AND r.owner_pid=?""", (os.getpid(),)).fetchall()
    for sid, token in stopping:
        from tools.delegate_tool_registry import interrupt_subagent
        interrupt_subagent(sid, claim=token)


@contextmanager
def changes(transaction, *, enroll=False):
    with _interrupt_after_commit(transaction) as conn:
        yield conn
        ready = reconcile(conn, enroll=enroll)
    if ready:
        try:
            _publish(ready)
        except (OSError, sqlite3.Error):
            logger.exception("Ready assignment committed. Sweep will retry publication.")


def released(conn, m):
    """No effect started. Keep the delivery budget but yield priority to other ready work."""
    if not m.get("resource_ticket"):
        return
    ticket = m["resource_ticket"]
    if not conn.execute("SELECT 1 FROM delegated_project_messages WHERE message_id=? AND state='running' "
                        "AND claim_token=?", (m["message_id"], m["claim_token"])).fetchone():
        settled(conn, m)
        return
    for r in _requests(conn):
        if r["ticket"] == ticket and r["claim_token"] == m["claim_token"] and r["started"]:
            _failed(conn, r, "Execution ended without a receipt. Verify effects before retrying.")
            settled(conn, m)
            return
    # A rejected continuation has not used this claim, but the preceding turn
    # already used the stand. Keep its protection across another dispatch.
    retained = m["resource_continuation"]
    if conn.execute("""UPDATE assignment_resource_requests SET state=?,worker_done=?,claim_token=NULL,
        owner_pid=NULL,owner_started_at=NULL,retry_after=(SELECT MAX(ticket) FROM assignment_resource_requests),wait_key=NULL
        WHERE ticket=? AND claim_token=? AND child_task_id IS NULL AND NOT started
        AND state='held' AND NOT in_flight AND process_ids_json='[]'
        AND NOT EXISTS (SELECT 1 FROM tool_operations WHERE resource_ticket=? AND state IN ('running','outcome_unknown'))
        """, ("held" if retained else "queued", retained, ticket, m["claim_token"], ticket)).rowcount:
        if not retained:
            conn.execute("DELETE FROM assignment_resource_holds WHERE ticket=?", (ticket,))
    else:
        settled(conn, m)


def settled(conn, m, timer=False):
    if m.get("resource_ticket"):
        conn.execute("""UPDATE assignment_resource_requests SET timer=?,
            worker_done=CASE WHEN child_task_id IS NULL THEN 1 ELSE worker_done END
            WHERE ticket=? AND claim_token=? AND (NOT worker_done OR EXISTS (
                SELECT 1 FROM delegated_project_messages WHERE message_id=? AND state='running' AND claim_token=?))""",
            (timer, m["resource_ticket"], m["claim_token"], m["message_id"], m["claim_token"]))


def waiting(conn: sqlite3.Connection, data: Row, current: str | None) -> bool:
    if not data["resources"]:
        return False
    aid = data["assignment_id"]
    if not current:
        reconcile(conn, enroll=True)
    m = _eligible(conn).get(aid)
    if not m or current == m["message_id"]:
        return False
    if current:
        return True
    return bool(conn.execute("""SELECT 1 FROM assignment_resource_requests WHERE assignment_id=? AND generation=?
        AND (state IN ('draining','held') OR (message_id=? AND state IN ('queued','ready')))""",
        (aid, data["generation"], m["message_id"])).fetchone())


def verify(conn, owner) -> int:
    from tools.assignments import active_input
    from tools.delegate_project_store import _assignment_state
    ticket = owner._resource_ticket
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    aid = active_input(conn, owner)
    if (aid and Path(path).resolve() == Path(owner._session_db.db_path).resolve()
            and _assignment_state(conn, aid) == "open" and conn.execute("""
        SELECT 1 FROM assignment_resource_requests r JOIN assignments a USING(assignment_id,generation)
        WHERE ticket=? AND assignment_id=? AND message_id=? AND claim_token=? AND state='held'
        AND NOT worker_done AND NOT EXISTS (
            SELECT value FROM json_each(a.resources_json) EXCEPT
            SELECT resource_key FROM assignment_resource_holds WHERE ticket=r.ticket)""",
        (ticket, aid, owner._delegation_id, owner._assignment_claim)).fetchone()):
        return ticket
    raise ValueError("Resource claim is no longer active")


def owner_of(agent):
    return agent if isinstance(getattr(agent, "_resource_ticket", None), int) else None


@contextmanager
def effect(agent):
    from tools.delegate_project_store import _transaction
    owner = owner_of(agent)
    context = executing.set(owner)
    try:
        if not owner:
            yield
            return
        with _transaction() as conn:
            ticket = verify(conn, owner)
            claim = owner._assignment_claim
            conn.execute("UPDATE assignment_resource_requests SET in_flight=in_flight+1,started=1 WHERE ticket=?",
                         (ticket,))
        try:
            yield
        finally:
            with changes(_transaction()) as conn:
                conn.execute("UPDATE assignment_resource_requests SET in_flight=in_flight-1 "
                             "WHERE ticket=? AND claim_token=?", (ticket, claim))
    finally:
        executing.reset(context)


def record_process(identity):
    owner = executing.get()
    if owner:
        from tools.delegate_project_store import _transaction
        with _transaction() as conn:
            conn.execute("""UPDATE assignment_resource_requests
                SET process_ids_json=json_insert(process_ids_json,'$[#]',?)
                WHERE ticket=? AND claim_token=?""", (identity, owner._resource_ticket, owner._assignment_claim))


def _exit(ticket, claim, task_id):
    from tools.delegate_project_store import _transaction
    from tools.process_registry import process_registry
    running = {p.id for p in process_registry.running_owned_by(task_id)}
    with changes(_transaction(), enroll=True) as conn:
        row = conn.execute("SELECT process_ids_json FROM assignment_resource_requests "
                           "WHERE ticket=? AND claim_token=?", (ticket, claim)).fetchone()
        if row:
            running.update(json.loads(row[0]))
            conn.execute("UPDATE assignment_resource_requests SET worker_done=1,process_ids_json=? "
                         "WHERE ticket=? AND claim_token=?", (json.dumps(sorted(running)), ticket, claim))


@contextmanager
def worker(child):
    if not owner_of(child):
        yield
        return
    from tools.delegate_project_store import _transaction
    ticket, claim = child._resource_ticket, child._assignment_claim
    task_id = child._persistent_project_id
    try:
        with _transaction() as conn:
            verify(conn, child)
            conn.execute("UPDATE assignment_resource_requests SET child_task_id=? WHERE ticket=?",
                         (child._persistent_project_id, ticket))
        yield
    finally:
        future = getattr(child, "_resource_future", None)
        if future is None:
            _exit(ticket, claim, task_id)
        else:
            context = copy_context()
            future.add_done_callback(lambda _: context.run(_exit, ticket, claim, task_id))


def pause_claim(m):
    from tools.delegate_project_store import _transaction, set_project_paused
    with changes(_transaction()) as conn:
        if _claimed(conn, m):
            set_project_paused(conn, m["subagent_id"], True, False)
            return True
    return False


def still_claimed(m):
    from tools.delegate_project_store import _transaction
    with _transaction() as conn:
        return _claimed(conn, m)


def _claimed(conn, m):
    return any(r["ticket"] == m["resource_ticket"] and r["claim_token"] == m["claim_token"]
               and r["state"] == "held" and _running(conn, r) for r in _requests(conn))


def valid_wake(conn, event):
    return any(m["ticket"] == event["resource_ticket"] and m["generation"] == event.get("resource_generation")
               and m["message_id"] == event.get("mail_project_message_id")
               and _identity(m) == event["delegation_id"] for m in reconcile(conn))


def _notify(conn, r, reason):
    """Deduplicate by ticket even across a crash between diagnosis and delivery."""
    from tools.assignments import ancestors
    from tools.delegate_mail_store import write_mail_row
    from hermes_runtime.events import event_prompt
    chain = list(ancestors(conn, r["assignment_id"]))
    root = chain[-1]["parent_session_id"]
    key = f"reservation-{r['ticket']}"
    if conn.execute("SELECT 1 FROM delegation_mail WHERE message_id=?", ("agent-mail-" + key,)).fetchone():
        return
    content = f"{r['assignment_id']}: {reason}"
    for parent in chain[1:]:
        if not parent["executor_id"] or parent["status"] in ("done", "cancelled"):
            continue
        target = conn.execute("SELECT session_id FROM delegated_projects WHERE subagent_id=? AND archived=0",
                              (parent["executor_id"],)).fetchone()
        if target:
            origin = json.loads(r["origin_json"])
            origin.update(assignment_id=parent["assignment_id"], generation=parent["generation"], wake=True)
            write_mail_row(conn, dict(identity="agent-mail-" + key, target=target[0], event_id=key, root_id=root,
                content=content, digest=hashlib.sha256(content.encode()).hexdigest(), kind="message",
                self_id=r["session_id"], origin=origin))
            return
    prompt = event_prompt(content, "assignment", key, {"assignment_id": r["assignment_id"]})
    conn.execute("""INSERT OR IGNORE INTO agentready_inbox
        (message_id,event_key,content,accepted_at,accepted_after_row_id)
        SELECT ?,?,?,?,COALESCE(MAX(id),0) FROM messages""",
        (key, json.dumps(["assignment", key]), json.dumps(prompt), time.time()))


def _probe(r):
    """Process and registry reads can block. Never run these under the writer."""
    from gateway.status import get_process_start_time, start_time_fingerprints_match
    from tools.async_delegation import _owner_liveness
    from tools.process_registry import process_registry
    import psutil

    alive = True
    if not r["worker_done"] or r["input_state"] == "running":
        pid = r["owner_pid"]
        check = _owner_liveness()
        birth = get_process_start_time(pid)
        if not check:
            alive = None
        elif not r["owner_started_at"] or birth is None:
            alive = None if psutil.pid_exists(pid) else False
        else:
            alive = start_time_fingerprints_match(r["owner_started_at"], birth)
    ids = set(json.loads(r["process_ids_json"]))
    if r["child_task_id"]:
        ids.update(p.id for p in process_registry.running_owned_by(r["child_task_id"]))
    unknown = False
    for identity in list(ids):
        process = process_registry.get(identity)
        if not process or process.id != identity:
            unknown = True
        elif process.exited:
            ids.remove(identity)
    from tools.assignments import AssignmentStore
    expired = r["timer"] and not AssignmentStore._active_cron_jobs(r["assignment_id"])
    saved = False
    if alive is False and r["input_state"] == "running":
        from hermes_state_registry import acquire, release_or_close
        from tools.delegate_project_store import committed_answer, _transaction
        from hermes_constants import get_hermes_home
        db = acquire(get_hermes_home() / "state.db")
        try:
            sid = db.resolve_resume_session_id(r["session_id"]) or r["session_id"]
        finally:
            release_or_close(db)
        with _transaction() as conn:
            saved = bool(committed_answer(conn, sid, r["message_id"]))
    return alive, sorted(ids), unknown, expired, saved


def _observe(conn, r, facts):
    alive, ids, unknown, expired, saved = facts
    ticket = r["ticket"]
    if expired and not conn.execute("""SELECT 1 FROM delegation_mail WHERE delivered_at IS NULL
            AND json_extract(origin_json,'$.timer') IS NOT NULL AND json_extract(origin_json,'$.assignment_id')=?
            AND json_extract(origin_json,'$.generation')=?""", (r["assignment_id"], r["generation"])).fetchone():
        conn.execute("UPDATE assignment_resource_requests SET timer=0 WHERE ticket=?", (ticket,))
        if _active(conn, r) and r["assignment_id"] not in _eligible(conn):
            _notify(conn, r, "Verification timer expired. Review the unfinished assignment.")
    if ids != json.loads(r["process_ids_json"]):
        conn.execute("UPDATE assignment_resource_requests SET process_ids_json=? WHERE ticket=?",
                     (json.dumps(ids), ticket))
    uncertain = conn.execute("SELECT 1 FROM tool_operations WHERE resource_ticket=? AND state='outcome_unknown'",
                             (ticket,)).fetchone()
    if alive is False:
        conn.execute("UPDATE assignment_resource_requests SET worker_done=1,in_flight=0 WHERE ticket=?", (ticket,))
        if r["input_state"] == "running" and r["claim_token"] == r["token"]:
            if (r["started"] or uncertain) and not saved:
                _failed(conn, r, "Worker stopped after tool execution. Check the outcome before retrying.")
            else:
                conn.execute("""UPDATE delegated_project_messages SET state='pending',claim_token=NULL,
                    owner_pid=NULL WHERE message_id=? AND claim_token=?""", (r["message_id"], r["claim_token"]))
                conn.execute("""UPDATE assignment_resource_requests SET state='held',claim_token=NULL,child_task_id=NULL
                    WHERE ticket=?""", (ticket,))
    # A second gateway does not share the live owner's in-memory process registry.
    # Its missing checkpoint only prevents handoff once the owner is stopping.
    stopping = r["worker_done"] or not alive or r["state"] == "draining"
    if alive is None or (stopping and (unknown or uncertain)):
        reason = "Stop unconfirmed. Verify worker, background processes and external operation status."
        if not r["reason"] and not (alive is False and r["input_state"] == "running" and not saved):
            _notify(conn, r, reason)
        conn.execute("UPDATE assignment_resource_requests SET state='draining',reason=? WHERE ticket=?",
                     (reason, ticket))


def recover() -> int:
    from tools.delegate_project_store import _transaction
    with _transaction() as conn:
        snapshot = [r for r in _requests(conn) if r["state"] in ("held", "draining")]
    observed = {r["ticket"]: (r, _probe(r)) for r in snapshot}
    with _interrupt_after_commit(_transaction()) as conn:
        for r in _requests(conn):
            previous, facts = observed.get(r["ticket"], (None, None))
            if previous == r:
                _observe(conn, r, facts)
        ready = reconcile(conn, enroll=True)
        notices = conn.execute("""SELECT content FROM agentready_inbox WHERE delivered_at IS NULL
            AND message_id LIKE 'reservation-%'""").fetchall()
    if notices:
        from hermes_constants import get_hermes_home
        from hermes_runtime.adapters.inbox import HomeInbox
        from hermes_runtime.adapters.startup import _wake_inbox
        from hermes_runtime.adapters.turns import forward_to_active_turn
        for notice in notices:
            try:
                forward_to_active_turn(json.loads(notice[0]))
            except (OSError, RuntimeError):
                logger.warning("Stop diagnostic remains in the durable inbox", exc_info=True)
        _wake_inbox(HomeInbox(get_hermes_home()), reconcile=False)
    return _publish(ready, replay=True)
