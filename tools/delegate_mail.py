"""Model-facing coordination on the existing delegate_task surface."""

import json
import threading
import time

from tools.delegate_mail_store import MailStore, pending_mail_rows


def mail_action(actor, action, recipient=None, message=None, event_id=None, timeout_seconds=30):
    with MailStore(actor) as store:
        if action == "peers":
            return {"self_id": store.self_id, "parent_id": store.parent(store.self_id), "agents": store.peers()}
        if action == "message":
            result = store.send(recipient, message, event_id)
            if not result.get("duplicate") and not result.get("pending_reason"):
                publish_pending_mail()
            return result
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not 0 <= timeout_seconds <= 60:
            raise ValueError("timeout_seconds must be a number from 0 to 60")
        deadline = time.monotonic() + timeout_seconds
        stopped = threading.Event()
        while True:
            store.acknowledge_recorded()
            pending = store.pending()
            if pending:
                return {"status": "messages_pending", "message_ids": [p["message_id"] for p in pending],
                        "note": "Messages enter this conversation after this tool returns; continue your task."}
            if getattr(actor, "_interrupt_requested", False):
                return {"status": "interrupted"}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "timeout"}
            stopped.wait(min(remaining, 0.1))


def _republish_subagent_mail(conn, row):
    from hermes_runtime.adapters.hermes import enabled
    from tools.delegate_mail_store import same_session

    if not enabled():
        return False
    target = row["target_session_id"]
    if same_session(conn, target, row["root_session_id"]):
        return False
    projects = conn.execute(
        "SELECT subagent_id, session_id, paused, archived FROM delegated_projects "
        "WHERE json_type(workspace_json, '$.goal_state') IS NULL",
    ).fetchall()
    recipient = next((p for p in projects if same_session(conn, p[1], target)), None)
    if recipient is None or recipient[2] or recipient[3]:
        return False
    return conn.execute(
        """SELECT 1 FROM delegated_project_messages
           WHERE subagent_id=? AND state IN ('pending', 'running')
             AND json_extract(options_json, '$.agent_mail_id')=? LIMIT 1""",
        (recipient[0], row["message_id"]),
    ).fetchone() is None


def publish_pending_mail():
    from tools.async_delegation import return_completion_offer
    from tools.delegate_project_store import _transaction
    from tools.delegate_project_recovery import publish_wakeup
    with _transaction() as conn:
        rows = pending_mail_rows(conn)
        republish_ids = {row["message_id"] for row in rows if _republish_subagent_mail(conn, row)}
    count = 0
    for row in rows:
        origin = json.loads(row['origin_json'])
        if origin.get("wake"):
            identity = row['message_id']
            created = publish_wakeup(identity, row['root_session_id'], origin,
                f"Coordination mail is waiting for agent {row['target_session_id']}. Resume existing project work and handle the saved "
                "mailbox. This is an intermediate message, not a subagent finishing its task.",
                agent_message=True, republish=identity in republish_ids)
            count += bool(created)
            if created:
                from tools.process_registry import process_registry
                with _transaction() as conn:
                    raw_event = conn.execute("SELECT event_json FROM async_delegations WHERE delegation_id=?", (identity,)).fetchone()[0]
                event = json.loads(raw_event)
                return_completion_offer(event)
                process_registry.completion_queue.put(event)
    return count
