"""Wake owning conversations through Hermes' existing durable completion delivery."""

import hashlib
import json
import sqlite3
import time

from tools.async_delegation import _owner_liveness
from tools.delegate_project_store import _assignment_state, _transaction, mail_wake_satisfied, retire_mail_wakes


def repair_legacy_completion_route(conn, event, payload):
    """Replay an old project's saved result through its unique persisted owner route.

    The old project producer stamped a push owner as a raw API id. Never infer
    an API route, borrow another profile's routing index, or execute the child.
    Normal completion ownership/admission checks still run after this repair.
    """
    from hermes_constants import get_hermes_home
    parent = event.get("parent_session_id")
    if (event.get("type") != "async_delegation" or not parent
            or event.get("session_key") != parent or event.get("origin_session_id") != parent):
        return event
    identity = event.get("delegation_id")
    row = conn.execute("SELECT p.parent_session_id,m.origin_json FROM delegated_project_messages m "
        "JOIN delegated_projects p USING(subagent_id) WHERE m.message_id=? "
        "AND m.state NOT IN ('pending','running')", (identity,)).fetchone()
    if row is None or row[0] != parent:
        return event
    origin = json.loads(row[1])
    if not origin.get("wake") or origin.get("session_key") or "origin_session_id" in origin:
        return event
    scope = str((get_hermes_home() / "sessions").resolve())
    routes = conn.execute("SELECT session_key,entry_json FROM gateway_routing WHERE scope=? "
        "AND json_extract(entry_json,'$.session_id')=?", (scope, parent)).fetchall()
    if len(routes) != 1:
        return event
    route, raw = routes[0]
    entry = json.loads(raw)
    platform = (entry.get("origin") or {}).get("platform")
    if entry.get("suspended") or not platform or platform == "api_server":
        return event
    repaired = {**event, "session_key": route, "origin_session_id": ""}
    changed = conn.execute("UPDATE async_delegations SET origin_session=?,origin_session_id='',event_json=? "
        "WHERE delegation_id=? AND event_json=? AND delivery_state='pending'",
        (route, json.dumps(repaired), identity, payload)).rowcount
    if not changed:
        return event
    conn.execute("UPDATE delegated_project_messages SET origin_json=? WHERE message_id=? AND origin_json=?",
        (json.dumps({**origin, "session_key": route, "origin_session_id": ""}), identity, row[1]))
    return repaired


def publish_recovery_wakeups(message_ids=None):
    from tools.assignment_dependencies import admissible
    from tools.delegate_mail import publish_pending_mail
    # Quiet assignments never get a recovery event, so repair old rows before filtering.
    mail_count = 0
    if message_ids is None:
        with _transaction() as conn:
            retire_mail_wakes(conn)
        from tools.assignment_resources import recover
        mail_count = recover() + publish_pending_mail()
    alive = _owner_liveness()
    if alive is None:
        return mail_count
    with _transaction() as conn:
        conn.row_factory = sqlite3.Row
        has_assignments = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assignments'").fetchone())
        asgn_join = "LEFT JOIN assignments a2 ON a2.assignment_id=COALESCE(m.assignment_id, p.assignment_id) " if has_assignments else ""
        asgn_quiet = "COALESCE(a2.status IN ('done','cancelled','blocked','paused'), 0) AS asgn_quiet " if has_assignments else "0 AS asgn_quiet "
        rows = conn.execute(
            "SELECT m.state,m.revision,m.dependency_start_json,p.parent_session_id,p.project_key,p.subagent_id,m.message_id,m.origin_json,m.options_json,m.generation,m.assignment_id,"
            "json_extract(m.result_json,'$.status')='blocked' AND m.published=0 AS escalation,"
            "COALESCE(m.owner_pid,a.owner_pid) AS pid,"
            "CASE WHEN m.owner_pid IS NOT NULL THEN m.owner_started_at ELSE a.owner_started_at END AS started,"
            f"{asgn_quiet}"
            "FROM delegated_project_messages m JOIN delegated_projects p USING(subagent_id) "
            "LEFT JOIN async_delegations a ON a.delegation_id=m.message_id "
            f"{asgn_join}"
            "WHERE (m.state IN ('pending','running') OR m.published=0) "
            "AND json_type(p.workspace_json, '$.goal_state') IS NULL "
            "AND NOT (m.state IN ('pending','running') AND m.generation IS NOT NULL AND a2.resources_json!='[]') "
            "AND p.archived=0 AND p.paused=0 "
            "AND (? IS NULL OR m.message_id IN (SELECT value FROM json_each(?)))",
            (None if message_ids is None else 1, json.dumps(message_ids)),
        ).fetchall()
        live_projects = {row['subagent_id'] for row in rows if row['pid'] and alive(row['pid'], row['started'])}
        rows = [row for row in rows if admissible(conn, row) and not mail_wake_satisfied(conn, row) and (
                row["escalation"] or (not row['asgn_quiet'] and _assignment_state(conn, row["assignment_id"]) == "open"))]
    count = mail_count
    for row in rows:
        sid, mid = row['subagent_id'], row['message_id']
        origin = json.loads(row['origin_json'])
        mail_root = origin.get('project_mail_root')
        if sid in live_projects or not (origin.get('wake') or mail_root):
            continue
        origin.pop('goal_project_id', None)
        if json.loads(row['options_json']).get('agent_mail_id') or row["generation"] is not None:
            origin['mail_project_message_id'] = mid
        identity = 'project-recovery-' + hashlib.sha256(f"{mid}:{row['pid']}:{row['started']}".encode()).hexdigest()
        summary = (f"Project {row['project_key']}, persistent subagent {sid}, has accepted work or a saved result awaiting delivery ({mid}). "
                   "Its old execution process is gone. Resume the saved project queue and inspect the existing "
                   "history/results before repeating external actions. Do not create another project child.")
        if publish_wakeup(identity, mail_root or row['parent_session_id'], origin, summary,
                          republish=bool(row["dependency_start_json"])):
            if message_ids is not None:
                from tools.async_delegation import _replay_pending
                from tools.process_registry import process_registry
                with _transaction() as conn:
                    events = conn.execute("SELECT delegation_id,event_json,completed_at,dispatched_at "
                                          "FROM async_delegations WHERE delegation_id=? AND delivery_state='pending'",
                                          (identity,)).fetchall()
                    _replay_pending(conn, events, process_registry.completion_queue, time.time())
            count += 1
    return count


def publish_wakeup(identity, parent, origin, summary, *, agent_message=False,
                   goal="Restore accepted work after restart", republish=False, before_write=None):
    # One deterministic recovery notice per abandoned owner/input, including across
    # the managed serve and messaging gateway processes sharing this profile.
    from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS

    with _transaction() as conn:
        if before_write is not None:
            before_write(conn)
        if "resource_ticket" in origin:
            from tools.assignment_resources import valid_wake
            if not valid_wake(conn, {**origin, "delegation_id": identity}):
                return False
        existing = conn.execute(
            "SELECT delivery_state, COALESCE(delivery_attempts, 0) FROM async_delegations WHERE delegation_id=?",
            (identity,),
        ).fetchone()
        if existing is not None and not (republish and existing[0] == "delivered"):
            return False
        now = time.time()
        if existing is not None:
            if existing[1] >= _MAX_DELIVERY_ATTEMPTS:
                conn.execute(
                    "UPDATE async_delegations SET delivery_state='dropped',delivery_claim=NULL,"
                    "delivery_claimed_at=NULL,updated_at=? "
                    "WHERE delegation_id=? AND delivery_state='delivered' AND COALESCE(delivery_attempts,0)>=?",
                    (now, identity, _MAX_DELIVERY_ATTEMPTS),
                )
                return False
        event = {"type": "async_delegation", "delegation_id": identity, "parent_session_id": parent,
            "durable_recovery": True, "agent_message": agent_message,
            "origin_session_id": origin.get("origin_session_id", ""), "status": "completed", "summary": summary,
            "goal": goal, "dispatched_at": now, "completed_at": now,
            **{k: v for k, v in origin.items() if k != "wake"}}
        event["session_key"] = event.get("session_key") or parent
        # Persist both halves on the same admitted transaction, rather than holding
        # this lock while calling the public completion writers on another connection.
        if existing is not None:
            changed = conn.execute(
                "UPDATE async_delegations SET origin_session=?,origin_ui_session_id=?,parent_session_id=?,"
                "state='completed',completed_at=?,updated_at=?,event_json=?,result_json=?,delivery_state='pending',"
                "delivered_at=NULL,delivery_claim=NULL,delivery_claimed_at=NULL,origin_session_id=? "
                "WHERE delegation_id=? AND delivery_state='delivered' AND COALESCE(delivery_attempts,0)<?",
                (event.get("session_key", ""), event.get("origin_ui_session_id", ""), parent, now, now,
                 json.dumps(event), json.dumps({"summary": summary}), parent, identity, _MAX_DELIVERY_ATTEMPTS),
            ).rowcount
            if changed:
                from tools.async_delegation import return_completion_offer
                return_completion_offer(event)
            return changed == 1
        conn.execute("INSERT INTO async_delegations(delegation_id,origin_session,origin_ui_session_id,parent_session_id,state,dispatched_at,completed_at,updated_at,event_json,result_json,delivery_state,origin_session_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (identity, event.get("session_key", ""), event.get("origin_ui_session_id", ""), parent, "completed", now,
             now, now, json.dumps(event), json.dumps({"summary": summary}), "pending", parent))
    return True
