"""Use the existing per-project task queue to resume recipients with pending mail."""

import json
from types import SimpleNamespace

from tools.async_delegation import _owner_liveness
from tools.delegate_mail_store import MailStore, pending_mail_rows
from tools.delegate_project_store import _assignment_state, _transaction, mail_wake_satisfied, message_assignment_id


class MailboxDeferred(ValueError):
    """A claimed mailbox wake must return to the queue for reevaluation."""

    def __init__(self, *, pending_delivery=False):
        super().__init__("The addressed mail is unavailable for this turn")
        self.pending_delivery = pending_delivery


def _below(store, target, ancestor):
    target, ancestor, seen = store.tip(target), store.tip(ancestor), set()
    while target and target not in seen:
        node = store.nodes.get(target, {})
        if node.get("paused") or node.get("archived"):
            return False
        if target == ancestor:
            return True
        seen.add(target)
        target = store.parent(target)
    return False


def _wake_counts(conn, subagent_id, mail_id):
    # Keep event keys unique across holds without spending delivery attempts on cancelled wakes.
    return conn.execute(
        """SELECT COUNT(*), COUNT(*) FILTER (WHERE state!='cancelled' OR
                  COALESCE(json_extract(result_json,'$.reason'),'') NOT IN ('assignment_blocked','assignment_paused'))
           FROM delegated_project_messages
           WHERE subagent_id=?
             AND (json_extract(options_json, '$.agent_mail_id')=?
                  OR event_key=? OR event_key LIKE ? OR event_key LIKE ? OR event_key LIKE ?)""",
        (subagent_id, mail_id, f"mail-wake:{mail_id}", f"mail-wake:{mail_id}:retry:%",
         f"goal:%:mail-wake:{mail_id}", f"goal:%:mail-wake:{mail_id}:retry:%"),
    ).fetchone()


def mail_wake_attempts(conn, subagent_id, mail_id):
    return _wake_counts(conn, subagent_id, mail_id)[1]


def ensure_mail_input(parent, projects, project, *, mail_id=None):
    if project["archived"] or project["paused"]:
        return
    with MailStore(parent) as mail:
        mail.acknowledge_recorded()
        with _transaction() as conn:
            rows = pending_mail_rows(conn, message_ids=(mail_id,) if mail_id else None)
            active = conn.execute("SELECT * FROM delegated_project_messages WHERE subagent_id=? AND state IN ('pending','running')",
                                  (project["subagent_id"],)).fetchall()
            if any(_blocks_mail(conn, row) for row in active):
                return
            previous = conn.execute("SELECT origin_json FROM delegated_project_messages WHERE subagent_id=? ORDER BY rowid DESC LIMIT 1",
                                    (project["subagent_id"],)).fetchone()
        from hermes_runtime.adapters.hermes import enabled

        direct_gateway = enabled()
        target_tip = mail.tip(project['session_id'])
        first = next(
            (row for row in rows
             if mail.tip(row['target_session_id']) == target_tip
             or (not (direct_gateway and json.loads(row['origin_json']).get('wake'))
                 and _below(mail, row['target_session_id'], project['session_id']))),
            None,
        )
        if first is None:
            return
        from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS

        with _transaction() as conn:
            prior_attempts, attempts = _wake_counts(conn, project["subagent_id"], first["message_id"])
        if attempts >= _MAX_DELIVERY_ATTEMPTS:
            return
        event_key = (f"mail-wake:{first['message_id']}" if prior_attempts == 0
                     else f"mail-wake:{first['message_id']}:retry:{prior_attempts}")
        receipt_origin = json.loads(first["origin_json"])
        nested_owner = getattr(parent, "_delegate_depth", 0)
        from tools.delegate_projects import _origin

        # A synchronous first dispatch can still have a later, explicitly routed continuation.
        mail_origin = getattr(parent, "_project_mail_origin", None)
        aid = receipt_origin.get("assignment_id") or project.get("assignment_id")
        if mail_origin and (nested_owner or not aid):
            origin = {**mail_origin, "wake": False}
        elif not nested_owner and receipt_origin.get("wake") and mail_origin:
            origin = {**mail_origin, **receipt_origin}
        else:
            origin = json.loads(previous[0]) if previous else _origin()
            if mail_origin:
                origin = {**origin, **mail_origin, "wake": bool(origin.get("wake"))}
        if mail_origin and "project_mail_root" in mail_origin:
            origin["project_mail_root"] = mail_origin["project_mail_root"]
        for key in ("goal_project_id", "child_goal_event", "child_goal_mail", "message_goal_project_id",
                    "mail_results", "mail_project_message_id"):
            origin.pop(key, None)
        if aid:
            origin["assignment_id"] = aid
        options = {'agent_mail_wake': True, 'agent_mail_id': first['message_id']}
        if receipt_origin.get("subject") or receipt_origin.get("timer") or receipt_origin.get("dependency_target"):
            with _transaction() as conn:
                route = conn.execute("SELECT origin_json FROM delegated_project_messages WHERE assignment_id=? "
                                     "AND subagent_id=? AND generation IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                                     (aid, project["subagent_id"])).fetchone()
            if not route:
                return None
            origin = json.loads(route[0])
        if nested_owner:
            origin = {**origin, "wake": False}
        if not origin.get("wake") and not mail_origin:
            origin["mail_results"] = True
        return projects.enqueue(project, "Continue your existing task and handle pending agent messages. "
                         "Their contents will enter your conversation at a safe boundary.", origin,
                         event_key, options, assignment_id=aid)


def _blocks_mail(conn, row):
    if row['state'] == 'running':
        alive = _owner_liveness()
        if alive is None or alive(row['owner_pid'], row['owner_started_at']):
            return True
    return _assignment_state(conn, message_assignment_id(row)) == 'open' and not mail_wake_satisfied(conn, row)


def prepare_result_mail(parent, project, message, result):
    origin = json.loads(message["origin_json"])
    if not origin.get("mail_results"):
        return None
    actor = SimpleNamespace(session_id=result.get("session_id") or project["session_id"], _session_db=parent._session_db)
    body = (f"Your child {project['subagent_id']} finished input {message['message_id']} "
            f"with status {result.get('status', 'failed')}. Use delegate_task(action='read', "
            f"subagent_id='{project['subagent_id']}') for its saved result and evidence.")
    event_id = "result:" + message["message_id"]
    with MailStore(actor) as mail:
        parent_sid = mail.parent(mail.self_id)
        if not parent_sid or mail.nodes.get(parent_sid, {}).get("archived"):
            return None
        aid = message_assignment_id(message) or project.get("assignment_id")
        nested = message.get("generation") is not None and parent_sid != mail.root_id
        envelope = mail.prepare_send("parent", body, event_id, kind="result", wake=nested, assignment_id=aid)
        if message.get("generation") is not None:
            envelope["origin"]["report_id"] = message["message_id"]
            if nested:
                envelope["origin"].update(subject=aid, subject_generation=message["generation"])
            else:
                envelope["origin"]["generation"] = message["generation"]
        return {"quiet": envelope}


def write_result_mail(conn, message, _result, prepared, *, detached=False):
    from tools.delegate_mail_store import write_mail_row

    if not prepared or "quiet" not in prepared:
        return False
    origin = json.loads(message["origin_json"])
    if not origin.get("mail_results"):
        return False
    envelope = prepared["quiet"]
    logical = envelope["origin"].get("subject")
    if logical:
        from tools.assignment_dependencies import issuer
        from tools.assignments import assignment
        data = assignment(conn, logical)
        if data["generation"] != message["generation"]:
            return False
        envelope["origin"]["assignment_id"] = issuer(conn, data)[0]
        envelope["origin"]["wake"] = True
        if _result.get("status") == "blocked":
            import hashlib
            envelope["content"] = _result["summary"]
            envelope["digest"] = hashlib.sha256(envelope["content"].encode()).hexdigest()
            envelope["origin"]["escalation"] = True
            envelope["origin"]["episode"] = data["episode"]
    write_mail_row(conn, envelope)
    return bool(logical and detached)


def result_mail(parent, project, message, result, *, detached=False):
    prepared = prepare_result_mail(parent, project, message, result)
    if not prepared:
        return
    with _transaction() as conn:
        write_result_mail(conn, message, result, prepared, detached=detached)


def recover_result_mail(parent, store, project):
    with _transaction() as conn:
        rows = conn.execute(
            "SELECT message_id,result_json FROM delegated_project_messages WHERE subagent_id=? "
            "AND state NOT IN ('pending','running') "
            "AND NOT (state='cancelled' AND COALESCE(json_extract(options_json,'$.agent_mail_wake'),0)=1) "
            "AND generation IS NULL "
            "AND json_extract(origin_json,'$.mail_results')=1 "
            "AND NOT EXISTS(SELECT 1 FROM delegation_mail WHERE event_key='result:' || delegated_project_messages.message_id)",
            (project["subagent_id"],),
        ).fetchall()
    for identity, raw in rows:
        if raw:
            result_mail(parent, project, store.message(identity), json.loads(raw))


def stage_mail_input(child, message, history):
    """The inbox wake's first user row carries the actual mail, never a blind request to repeat old work."""
    with MailStore(child) as mail:
        live_ids = {identity for row in history if (identity := row.get("message_id") or row.get("platform_message_id"))}
        options = json.loads(message["options_json"])
        first_id = options.get("agent_mail_id")
        row = mail.delivery(live_ids, first_id=first_id, request_id=message['message_id'])
        if row is None:
            if first_id:
                with _transaction() as conn:
                    if _assignment_state(conn, message_assignment_id(message)) != "open" or mail_wake_satisfied(conn, message):
                        raise MailboxDeferred
                    if message.get("generation") is not None:
                        raise MailboxDeferred(pending_delivery=True)
            return message["content"], None
        metadata = {**row['display_metadata'], 'agent_mail_delivery_id': row['message_id']}
        return row["content"], metadata
