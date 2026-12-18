"""Persistent project identity and inbox; native sessions remain the history authority."""

import json
import logging
import os
import re
import sqlite3
import time
import uuid

from tools import assignment_resources as resources
from tools import assignment_dependencies as deps
from tools.async_delegation import _connect, _owner_liveness

logger = logging.getLogger(__name__)


def _transaction():
    from hermes_cli.sqlite_util import transaction
    return transaction(_connect(), immediate=True)


def write_workspace(conn, subagent_id, workspace, change):
    result = change(workspace, conn)
    conn.execute("UPDATE delegated_projects SET workspace_json=? WHERE subagent_id=?", (json.dumps(workspace), subagent_id))
    return result


def set_project_paused(conn, subagent_id, paused, archive):
    conn.execute("UPDATE delegated_projects SET paused=?,archived=MAX(archived,?),updated_at=? WHERE subagent_id=?",
                 (int(paused), int(archive), time.time(), subagent_id))
    if archive:
        retire_mail_wakes(conn, subagent_id=subagent_id)
        conn.execute("UPDATE delegated_project_messages SET state='cancelled',completed_at=?,published=1 WHERE subagent_id=? AND state='pending'", (time.time(), subagent_id))


def cancel_assignment_inputs(conn, assignment_id):
    retire_mail_wakes(conn, assignment_id=assignment_id)
    conn.execute(
        """UPDATE delegated_project_messages SET state='cancelled',completed_at=?,published=1
           WHERE state='pending' AND assignment_id=?
             AND (COALESCE(json_extract(options_json, '$.agent_mail_wake'),0)=0
                  OR json_extract(options_json, '$.agent_mail_id') IS NOT NULL)""",
        (time.time(), assignment_id),
    )


def message_assignment_id(message):
    aid = message.get("assignment_id") if isinstance(message, dict) else None
    if isinstance(aid, str) and aid:
        return aid
    options = json.loads(message["options_json"])
    if options.get("agent_mail_wake") and not options.get("agent_mail_id"):
        return None
    return json.loads(message["origin_json"]).get("assignment_id")


def mail_wake_satisfied(conn, message):
    """A mailbox request is obsolete if its receipt was handled by another turn."""
    options = json.loads(message['options_json'])
    mail_id = options.get('agent_mail_id')
    return bool(mail_id and conn.execute(
        """SELECT 1 FROM delegation_mail mail WHERE mail.message_id=? AND mail.delivered_at IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.platform_message_id=? AND m.role='user'
               AND m.display_kind='agent_message' AND json_extract(
                 CASE WHEN json_valid(m.display_metadata) THEN m.display_metadata END,
                 '$.agent_mail_delivery_id')=mail.delivery_id AND EXISTS (SELECT 1 FROM json_each(
                 CASE WHEN json_valid(m.display_metadata) THEN m.display_metadata END, '$.agent_message_ids')
                 WHERE value=mail.message_id))""",
        (mail_id, message['message_id']),
    ).fetchone())


def mail_input_available(conn, message, mail_id, session_id):
    from tools.delegate_mail_store import pending_mail_rows, same_session

    pending = pending_mail_rows(conn, message_ids=[mail_id])
    if pending:
        return same_session(conn, pending[0]["target_session_id"], session_id)
    # A recovered reservation returns to pending even if the native transcript
    # already acknowledged this exact mail input before the worker died.
    accepted = conn.execute("""SELECT mail.target_session_id FROM delegation_mail mail
        JOIN assignments a ON a.assignment_id=? AND a.resources_json!='[]' AND a.generation=?
        WHERE mail.message_id=? AND mail.delivered_at IS NOT NULL""",
        (message["assignment_id"], message["generation"], mail_id)).fetchone()
    return bool(accepted and same_session(conn, accepted[0], session_id) and not mail_wake_satisfied(conn, message))


def retire_mail_wakes(conn, *, subagent_id=None, assignment_id=None):
    """Cancel only unclaimed mailbox dispatches. The receipt remains the source of truth."""
    rows = conn.execute(
        """SELECT m.message_id,p.archived,a.status FROM delegated_project_messages m
           JOIN delegated_projects p USING(subagent_id)
           LEFT JOIN assignments a ON a.assignment_id=COALESCE(
               m.assignment_id,json_extract(m.origin_json,'$.assignment_id'),p.assignment_id)
           WHERE m.state='pending' AND m.owner_pid IS NULL
             AND json_extract(m.options_json,'$.agent_mail_wake')=1
             AND (p.archived=1 OR a.status IN ('blocked','paused','done','cancelled'))
             AND (? IS NULL OR m.subagent_id=?) AND (? IS NULL OR a.assignment_id=?)""",
        (subagent_id, subagent_id, assignment_id, assignment_id),
    ).fetchall()
    for mid, archived, status in rows:
        reason = "project_archived" if archived else f"assignment_{status}"
        result = {"status": "cancelled", "reason": reason, "summary": f"Mailbox wake cancelled: {reason}"}
        conn.execute(
            "UPDATE delegated_project_messages SET state='cancelled',completed_at=?,published=1,"
            "claim_token=NULL,decision='technical',result_json=? WHERE message_id=?", (time.time(), json.dumps(result), mid),
        )


def _assignment_state(conn, assignment_id):
    if not assignment_id:
        return "open"
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assignments'").fetchone():
        return "open"
    row = conn.execute("""WITH RECURSIVE chain(id,parent,status) AS (
        SELECT assignment_id,parent_assignment_id,status FROM assignments WHERE assignment_id=?
        UNION SELECT a.assignment_id,a.parent_assignment_id,a.status FROM assignments a JOIN chain ON chain.parent=a.assignment_id)
        SELECT status FROM chain ORDER BY status IN ('done','cancelled') DESC,status IN ('paused','blocked') DESC LIMIT 1""",
        (assignment_id,)).fetchone()
    if row is None or row[0] in ("done", "cancelled"):
        return "closed"
    if row[0] in ("paused", "blocked"):
        return "paused"
    return "open"


def project_owner(conn, row):
    """The project's physical session stays put when its issuer changes."""
    project = dict(row)
    if project["assignment_id"] and (parent := deps.assigned_issuer(conn, project["assignment_id"])):
        issuer, session = parent
        if session == project["parent_session_id"] or conn.execute("""SELECT 1 FROM assignments a
            WHERE a.assignment_id=? AND (a.executor_id=? OR EXISTS (
                SELECT 1 FROM delegated_project_messages m WHERE m.assignment_id=a.assignment_id
                AND m.subagent_id=? AND m.generation IS NOT NULL))""",
            (project["assignment_id"], project["subagent_id"], project["subagent_id"])).fetchone():
            project.update(parent_session_id=session, issuer=issuer)
    return project


def committed_answer(conn, sid, message_id):
    tail = conn.execute("""SELECT role,content,tool_calls,finish_reason FROM messages WHERE session_id=? AND id>(
        SELECT MAX(id) FROM messages WHERE session_id=? AND platform_message_id=? AND role='user')
        ORDER BY id DESC LIMIT 1""", (sid, sid, message_id)).fetchone()
    if tail and tail[0] == "assistant" and not tail[2] and tail[3] in ("stop", "end_turn"):
        return tail


class ProjectStore:
    def __init__(self, parent):
        from hermes_constants import get_hermes_home
        db = getattr(parent, "_session_db", None)
        if db is None:
            raise ValueError("Persistent delegation requires the parent's SessionDB")
        from pathlib import Path
        self.db_path = Path(db.db_path)
        if self.db_path.resolve() != (get_hermes_home() / "state.db").resolve():
            raise ValueError("Project scope must match the owning profile's state.db")
        self.actor = parent
        self.assign = False
        self.explicit_assignment = True
        self.blocked_return = None
        self.report_id = self.replace_generation = None
        self.parent_id = str(parent.session_id)
        self._display_progress = getattr(parent, 'tool_progress_callback', None)
        from hermes_state_registry import acquire
        self.db = acquire(self.db_path)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        from hermes_state_registry import release_or_close
        release_or_close(self.db)

    def _db_call(self, method, *args, **kwargs):
        return getattr(self.db, method)(*args, **kwargs)

    def resolve(self, sid):
        return self._db_call("resolve_resume_session_id", sid) or sid

    def history(self, sid):
        return self._db_call("get_messages_as_conversation", sid, repair_alternation=True)

    def session_exists(self, sid):
        return self._db_call("get_session", sid) is not None

    def _owned(self, row):
        if row is None:
            raise ValueError("Unknown project subagent")
        owner = row["parent_session_id"]
        if getattr(self.actor, "_assignment_claim", None):
            from tools.assignments import active_input, can_delegate
            with _transaction() as conn:
                active = active_input(conn, self.actor)
                if not active or not can_delegate(self.actor) or active != (row.get("issuer") or row["assignment_id"]):
                    raise ValueError("Project outside assignment scope")
        if self.resolve(owner) != self.resolve(self.parent_id):
            raise ValueError("This project belongs to another conversation")
        return dict(row)

    def get(self, subagent_id):
        from tools.assignments import migrate_legacy_goals

        with _transaction() as conn:
            migrate_legacy_goals(conn)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM delegated_projects WHERE subagent_id=? AND json_type(workspace_json, '$.goal_state') IS NULL",
                (subagent_id,),
            ).fetchone()
            return_row = project_owner(conn, row) if row else None
        return self._owned(return_row)

    def projects(self, query=""):
        from tools.assignments import migrate_legacy_goals

        # Never take SessionDB's lock while holding SQLite's writer lock: live mail can
        # arrive while a sibling is flushing its native transcript on the shared handle.
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM delegated_projects WHERE json_type(workspace_json, '$.goal_state') IS NULL ORDER BY updated_at DESC"
            ).fetchall()
            snapshot = []
            for row in rows:
                last = conn.execute("SELECT state,result_json,message_id FROM delegated_project_messages WHERE subagent_id=? ORDER BY accepted_at DESC LIMIT 1", (row["subagent_id"],)).fetchone()
                live = conn.execute("SELECT state FROM delegated_project_messages WHERE subagent_id=? AND state IN ('pending','running') ORDER BY accepted_at LIMIT 1", (row["subagent_id"],)).fetchone()
                snapshot.append((project_owner(conn, row), last, live))
        result = []
        for row, last, live in snapshot:
            try:
                project = self._owned(row)
            except ValueError:
                continue
            if query:
                words = set(re.findall(r"\w+", query.casefold()))
                text = (project["project_key"] + " " + project["goal"] + " " + (project["context"] or "")).casefold()
                project["match_score"] = len(words & set(re.findall(r"\w+", text))) + 5 * (query.casefold() in text)
                if not project["match_score"]:
                    continue
            project.update(status="archived" if project["archived"] else ("paused" if project["paused"] else (live[0] if live else "idle")))
            if last:
                project.update(last_message_id=last["message_id"], last_status=last["state"],
                               last_summary=(json.loads(last["result_json"] or "{}").get("summary") or "")[:2000])
            result.append(project)
        return sorted(result, key=lambda p: p.get("match_score", 0), reverse=True)

    def create(self, key, goal, context, cwd=None, *, workspace=None, assignment_id=None):
        if not isinstance(key, str) or not key.strip():
            raise ValueError("project must be a nonempty stable project/task key")
        key = key.strip()
        # Reuse identities across a native compression continuation of the parent.
        existing = next((p for p in self.projects() if p["project_key"] == key), None)
        if existing:
            if existing["archived"]:
                raise ValueError("Project is archived; choose another project key")
            if assignment_id and not existing.get("assignment_id"):
                with _transaction() as conn:
                    conn.execute("UPDATE delegated_projects SET assignment_id=? WHERE subagent_id=? AND assignment_id IS NULL",
                                 (assignment_id, existing["subagent_id"]))
                return self.get(existing["subagent_id"])
            return existing
        now = time.time()
        identity = "project-" + uuid.uuid4().hex
        with _transaction() as conn:
            if getattr(self.actor, "_assignment_claim", None):
                from tools.assignments import active_input, can_delegate
                if not active_input(conn, self.actor) or not can_delegate(self.actor):
                    raise ValueError("Inactive assignment or delegation not allowed")
            conn.execute(
                "INSERT OR IGNORE INTO delegated_projects("
                "subagent_id,parent_session_id,project_key,session_id,goal,context,created_at,updated_at,workspace_json,assignment_id"
                ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                (identity, self.parent_id, key, identity, goal, context, now, now,
                 json.dumps({"cwd": cwd, **(workspace or {})}), assignment_id),
            )
            subagent_id = conn.execute("SELECT subagent_id FROM delegated_projects WHERE parent_session_id=? AND project_key=?", (self.parent_id, key)).fetchone()[0]
        return self.get(subagent_id)

    def enqueue(self, project, content, origin, event_key=None, options=None, assignment_id=None):
        if not isinstance(content, str) or not content.strip():
            raise ValueError("A nonempty project message is required")
        message_id = "project-msg-" + uuid.uuid4().hex
        aid = assignment_id or project.get("assignment_id")
        with resources.changes(_transaction()) as conn:
            saved = conn.execute("SELECT archived,paused,assignment_id FROM delegated_projects WHERE subagent_id=?",
                                 (project["subagent_id"],)).fetchone()
            if not saved:
                raise ValueError("Unknown project subagent")
            if saved[0]:
                raise ValueError("Project is archived")
            if options and options.get("agent_mail_wake"):
                # The assignment can change after mailbox selection. Fence the insert under BEGIN IMMEDIATE.
                aid = aid or saved[2]
                if saved[1] or _assignment_state(conn, aid) != "open":
                    return None
            generation = revision = None
            if options and options.get("agent_mail_wake") and aid:
                from tools.delegate_mail_store import pending_mail_rows, same_session
                pending = pending_mail_rows(conn, message_ids=[options["agent_mail_id"]])
                if not pending or not same_session(conn, pending[0]["target_session_id"], project["session_id"]):
                    return None
                bound = conn.execute("SELECT generation,revision,executor_id FROM assignments WHERE assignment_id=?", (aid,)).fetchone()
                if bound and bound[2] == project["subagent_id"]:
                    generation, revision = bound[:2]
                    if not origin.get("wake"):
                        origin["mail_results"] = True
            if getattr(self.actor, "_assignment_claim", None):
                self._check_control(conn, project["subagent_id"])
            if not generation and not self.assign and conn.execute(
                    "SELECT 1 FROM delegated_project_messages WHERE subagent_id=? AND generation IS NOT NULL "
                    "AND decision IS NOT 'technical'",
                    (project["subagent_id"],)).fetchone():
                raise ValueError("Use a separate executor session for this assignment")
            resources.validate(conn, aid, self.assign or generation, origin)
            marker = None
            if aid and not self.assign and not generation:
                deps.prepare(conn, aid, origin, explicit=False, replacing=False)
            if self.assign:
                if saved[2] and saved[2] != aid:
                    raise ValueError("Use a separate executor session for this assignment")
                from tools.assignments import AssignmentStore
                if event_key:
                    existing = conn.execute("SELECT message_id,assignment_id,content FROM delegated_project_messages WHERE subagent_id=? AND event_key=?",
                                            (project["subagent_id"], event_key)).fetchone()
                    if existing:
                        if existing[1] != aid or existing[2] and existing[2] != content:
                            raise ValueError("Conflicting assignment input")
                        return existing[0]
                marker = deps.prepare(conn, aid, origin, explicit=self.explicit_assignment and bool(assignment_id),
                                      replacing=self.replace_generation is not None)
                if marker:
                    self._check_control(conn, project["subagent_id"])
                if marker and saved[1]:
                    raise ValueError("Project is paused")
                generation, revision = AssignmentStore.bind(conn, self, aid, project["subagent_id"], content)
                if self.blocked_return:
                    return self.report_id
            if aid and not project.get("assignment_id"):
                conn.execute("UPDATE delegated_projects SET assignment_id=? WHERE subagent_id=? AND assignment_id IS NULL",
                             (aid, project["subagent_id"]))
            inserted = conn.execute(
                "INSERT OR IGNORE INTO delegated_project_messages("
                "message_id,subagent_id,event_key,content,origin_json,accepted_at,options_json,assignment_id,generation,revision,"
                "dependency_start_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (message_id, project["subagent_id"], event_key, content, json.dumps(origin),
                 time.time(), json.dumps(options or {}), aid, generation, revision, marker),
            )
            if self.assign and not inserted.rowcount:
                raise ValueError("Conflicting assignment input")
            wake = deps.affected_inputs(conn, aid) if self.assign else []
            if event_key is not None:
                message_id = conn.execute("SELECT message_id FROM delegated_project_messages WHERE subagent_id=? AND event_key=?", (project["subagent_id"], event_key)).fetchone()[0]
        deps.publish([mid for mid in wake if mid != message_id], bool(self.replace_generation))
        return message_id

    def claim(self, project):
        from gateway.status import get_process_start_time
        alive = _owner_liveness()
        birth = get_process_start_time(os.getpid())
        with _transaction() as conn:
            retire_mail_wakes(conn, subagent_id=project["subagent_id"])
            state = conn.execute("SELECT archived,paused FROM delegated_projects WHERE subagent_id=?", (project["subagent_id"],)).fetchone()
            if not state or state[0] or state[1]:
                return None
            conn.row_factory = sqlite3.Row
            # BEGIN IMMEDIATE is owned by sqlite_util.transaction; one child turn per project.
            rows = conn.execute("SELECT * FROM delegated_project_messages WHERE subagent_id=? AND state IN ('pending','running') ORDER BY rowid", (project["subagent_id"],)).fetchall()
            if any(r["state"] == "running" and (alive is None or alive(r["owner_pid"], r["owner_started_at"]))
                   for r in rows):
                return None
            for entry in rows:
                row = dict(entry)
                token = uuid.uuid4().hex
                asgn_state = _assignment_state(conn, message_assignment_id(row))
                if asgn_state == "paused":
                    continue
                mail_id = json.loads(row["options_json"]).get("agent_mail_id")
                obsolete = mail_wake_satisfied(conn, row)
                if mail_id and row["generation"] is not None and row["state"] == "pending":
                    obsolete = not mail_input_available(conn, row, mail_id, project["session_id"])
                if asgn_state == "closed" or obsolete:
                    conn.execute("UPDATE delegated_project_messages SET state='cancelled',completed_at=?,published=1,decision='technical',"
                                 "owner_pid=NULL,claim_token=NULL WHERE message_id=?", (time.time(), row["message_id"]))
                    continue
                target = getattr(self.actor, "_resource_wake", None)
                if target and target[2] != row["message_id"]:
                    return None
                if not deps.admissible(conn, row):
                    continue
                if row["dependency_start_json"]:
                    self._check_control(conn, project["subagent_id"])
                if row["generation"] is not None:
                    from tools.assignments import assignment, progress
                    data = assignment(conn, row["assignment_id"])
                    if data["generation"] != row["generation"] or data["executor_id"] != project["subagent_id"]:
                        continue
                    if not resources.acquire(conn, row, data, self.actor, token, birth):
                        return None
                    if row["dependency_start_json"] and not deps.admissible(conn, row, claim=True):
                        raise ValueError("Assignment dependencies changed during claim")
                    if data["generation"] == 1 or entry["dependency_start_json"] == deps.PENDING:
                        progress(conn, data, "started")
                conn.execute("UPDATE delegated_project_messages SET state='running',owner_pid=?,owner_started_at=?,claim_token=? WHERE message_id=?",
                             (os.getpid(), birth, token, row["message_id"]))
                row.update(claim_token=token, recovering=row["state"] == "running")
                return row
            return None

    def settle(self, project, message, result, *, sync_join=None, result_envelope=None):
        canonical = result.get("status") == "completed" and self.committed_result(project, message) is not None
        from tools.assignments import AssignmentStore
        timer = bool(message.get("resource_ticket") and AssignmentStore._active_cron_jobs(message["assignment_id"]))
        wake_mail = False
        claimed_join = False
        try:
            with resources.changes(_transaction(), enroll=True) as conn:
                resources.settled(conn, message, timer)
                if message.get("generation") is not None and not conn.execute(
                        "SELECT 1 FROM assignments WHERE assignment_id=? AND executor_id=? AND generation=? "
                        "AND status NOT IN ('cancelled','done')",
                        (message["assignment_id"], project["subagent_id"], message["generation"])).fetchone():
                    return False
                changed = conn.execute(
                    "UPDATE delegated_project_messages SET state=?,result_json=?,completed_at=?,owner_pid=NULL,claim_token=NULL,published=?,"
                    "content=CASE WHEN ? AND COALESCE(event_key,'') NOT LIKE 'return:%' THEN '' ELSE content END,"
                    "options_json=CASE WHEN ? THEN '{}' ELSE options_json END WHERE message_id=? AND claim_token=?",
                    (result.get("status", "failed"), json.dumps(result, ensure_ascii=False), time.time(),
                     int(not json.loads(message["origin_json"]).get("wake")),
                     canonical, canonical, message["message_id"], message["claim_token"]),
                ).rowcount
                if changed:
                    if message.get("generation") is not None and (canonical or result_envelope or json.loads(message["origin_json"]).get("wake")):
                        from tools.assignments import settle_assignment
                        if not settle_assignment(conn, message, result):
                            result_envelope = None
                    elif message.get("generation") is not None:
                        # No native answer, result envelope or async completion was produced.
                        conn.execute("UPDATE delegated_project_messages SET decision='technical' WHERE message_id=?",
                                     (message["message_id"],))
                    conn.execute("UPDATE delegated_projects SET session_id=?,updated_at=? WHERE subagent_id=?",
                                 (result.get("session_id") or project["session_id"], time.time(), project["subagent_id"]))
                    if sync_join is None:
                        detached = True
                    else:
                        detached = sync_join.claim_or_detach(result)
                        claimed_join = not detached
                    if result_envelope is not None:
                        from tools.delegate_mail_work import write_result_mail

                        wake_mail = write_result_mail(conn, message, result, result_envelope, detached=detached)
        except Exception:
            if claimed_join:
                sync_join.unclaim(result)
            raise
        if wake_mail:
            try:
                from tools.delegate_mail import publish_pending_mail

                publish_pending_mail()
            except Exception:
                logger.warning("Deferred publishing settled child result mail", exc_info=True)
        if changed and self._display_progress:
            from tools.delegate_tool_progress import _safe_progress
            _safe_progress(self._display_progress, 'subagent.changed')
        return bool(changed)

    def release(self, message):
        with resources.changes(_transaction()) as conn:
            resources.released(conn, message)
            conn.execute("UPDATE delegated_project_messages SET state='pending',owner_pid=NULL,claim_token=NULL WHERE message_id=? AND claim_token=?", (message["message_id"], message["claim_token"]))
            if json.loads(message["options_json"]).get("agent_mail_wake"):
                retire_mail_wakes(conn, subagent_id=message["subagent_id"])

    def committed_result(self, project, message):
        # The native loop persists assistant text before returning to the delegation worker.
        # A process death in that gap must deliver the answer, never execute the task again.
        sid = self.resolve(project["session_id"])
        with _transaction() as conn:
            if mail_wake_satisfied(conn, message):
                return None
            if tail := committed_answer(conn, sid, message["message_id"]):
                return {"status": "completed", "summary": tail[1], "session_id": sid,
                        "subagent_id": project["subagent_id"], "recovered": True}
        return None

    def receipts(self, subagent_id):
        with _transaction() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute("SELECT * FROM delegated_project_messages WHERE subagent_id=? AND state NOT IN ('pending','running') AND published=0", (subagent_id,))]

    def _check_control(self, conn, subagent_id):
        from tools.assignments import active_input, can_delegate
        from tools.delegate_mail_store import same_session

        conn.row_factory = sqlite3.Row
        raw = conn.execute("SELECT * FROM delegated_projects WHERE subagent_id=?", (subagent_id,)).fetchone()
        if raw is None:
            raise ValueError("Unknown project subagent")
        row = project_owner(conn, raw)
        if not same_session(conn, row["parent_session_id"], self.parent_id):
            raise ValueError("Project owner changed")
        if getattr(self.actor, "_assignment_claim", None):
            active = active_input(conn, self.actor)
            if not active or not can_delegate(self.actor) or active != (row.get("issuer") or row["assignment_id"]):
                raise ValueError("Project outside assignment scope")

    def pause(self, subagent_id, paused=True, archive=False):
        self.get(subagent_id)
        with resources.changes(_transaction(), enroll=True) as conn:
            self._check_control(conn, subagent_id)
            set_project_paused(conn, subagent_id, paused, archive)
            reserved = conn.execute("""SELECT 1 FROM delegated_projects p JOIN assignments a USING(assignment_id)
                WHERE p.subagent_id=? AND a.resources_json!='[]'""", (subagent_id,)).fetchone()
            if reserved and archive:
                conn.execute("""UPDATE delegated_project_messages SET state='cancelled',completed_at=?,
                    claim_token=NULL,published=1 WHERE subagent_id=? AND state='running'""", (time.time(), subagent_id))
            wake = [] if paused else [mid for (aid,) in conn.execute(
                "SELECT assignment_id FROM assignments WHERE executor_id=?", (subagent_id,)
            ) for mid in deps.affected_inputs(conn, aid)]
        deps.publish(wake)
        return bool(reserved)

    def save_workspace(self, subagent_id, info):
        self.mutate_workspace(subagent_id, lambda workspace, _conn: workspace.update(worktree=info), active_only=False)

    def read_workspace(self, subagent_id):
        project = self.get(subagent_id)
        if project["archived"] or project["paused"]:
            raise ValueError("Project is paused or archived")
        return json.loads(project["workspace_json"])

    def mutate_workspace(self, subagent_id, change, *, active_only=True):
        self.get(subagent_id)
        with _transaction() as conn:
            self._check_control(conn, subagent_id)
            row = conn.execute("SELECT workspace_json, archived, paused FROM delegated_projects WHERE subagent_id=?",
                               (subagent_id,)).fetchone()
            if row is None or (active_only and (row[1] or row[2])):
                raise ValueError("Unknown project subagent")
            # Workspace metadata has multiple writers. Merge against the row protected by this transaction.
            return write_workspace(conn, subagent_id, json.loads(row[0]), change)

    def instruction(self, subagent_id, proposed):
        # Native ephemeral child instructions are appended after the cached core
        # prompt, so persist them separately to keep reuse byte-stable as well.
        with _transaction() as conn:
            conn.execute("UPDATE delegated_projects SET instruction=COALESCE(instruction,?) WHERE subagent_id=?", (proposed, subagent_id))
            return conn.execute("SELECT instruction FROM delegated_projects WHERE subagent_id=?", (subagent_id,)).fetchone()[0]

    def existing_message_for_project(self, subagent_id, mid):
        return self.db._read_one("SELECT 1 FROM delegated_project_messages WHERE message_id=? AND subagent_id=? "
                                 "AND state='pending'", (mid, subagent_id)) is not None

    def existing_message_id(self, subagent_id, event_key):
        """The input already accepted under this idempotency key, if any."""
        if event_key is None:
            return None
        with self.db._read_ctx() as conn:
            row = conn.execute("SELECT message_id FROM delegated_project_messages WHERE subagent_id=? AND event_key=?",
                               (subagent_id, event_key)).fetchone()
        return row[0] if row else None

    def pending_reason(self, message):
        """Name the durable state that kept a pending input from being claimed."""
        with _transaction() as conn:
            busy = conn.execute(
                "SELECT 1 FROM delegated_project_messages WHERE subagent_id=? AND state='running' AND message_id<>? LIMIT 1",
                (message["subagent_id"], message["message_id"]),
            ).fetchone()
            if busy:
                return "subagent_busy"
            project = conn.execute("SELECT paused,archived FROM delegated_projects WHERE subagent_id=?",
                                   (message["subagent_id"],)).fetchone()
            if project and project[1]:
                return "subagent_archived"
            if project and project[0]:
                return "subagent_paused"
            if _assignment_state(conn, message_assignment_id(message)) == "paused":
                return "assignment_paused"
            if not deps.admissible(conn, message):
                return "assignment_dependencies"
        return "not_claimed"

    def message(self, message_id):
        with _transaction() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM delegated_project_messages WHERE message_id=?", (message_id,)).fetchone()
            return dict(row) if row else None
