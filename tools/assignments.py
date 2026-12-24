"""Clean Assignment store, legacy Goal migration, and model-facing tool."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from tools import assignment_resources as resources_store
from tools import assignment_dependencies as deps
from tools.async_delegation import _connect
from tools.registry import tool_error

logger = logging.getLogger(__name__)

ASSIGNMENT_ID_RE = re.compile(r"^asgn-[a-f0-9]{32}$")
_LEGACY_GOAL_ID_RE = re.compile(r"^project-[a-f0-9]{32}$")
OPEN_STATUSES = frozenset({"active", "waiting", "blocked", "paused"})
TERMINAL_STATUSES = frozenset({"done", "cancelled"})
ALL_STATUSES = OPEN_STATUSES | TERMINAL_STATUSES
_LEGACY_STATUS_MAP = {
    "ready": "active",
    "running": "active",
    "awaiting_operation": "active",
    "closing": "active",
    "pending": "waiting",
    "waiting": "waiting",
    "blocked": "blocked",
    "done": "done",
    "cancelled": "cancelled",
    "inactive": "cancelled",
}
_MIGRATION_META_KEY = "legacy_goals_migrated_v1"
_COLUMNS = (
    "assignment_id", "parent_session_id", "title", "goal", "criteria", "constraints",
    "parent_assignment_id", "executor_id", "generation", "report_id", "accepted_id", "result",
    "required_steps", "step_key", "revision", "requires_human", "human_input", "idle_count", "episode",
    "facts", "progressed", "last_input", "resources_json",
    "tracker_ref", "status", "stage", "blocker", "unblock", "created_at", "updated_at", "closed_at",
)
_SCHEMA_FIELDS = {
    "assignment_id": {"type": "string", "description": "Assignment ID (asgn-...)"},
    "op": {"type": "string", "enum": ["open", "update", "close", "list"], "description": "Assignment operation"},
    "title": {"type": "string", "description": "Short assignment title"},
    "goal": {"type": "string", "description": "Expected assignment outcome"},
    "criteria": {"type": "string", "description": "Observable completion criteria"},
    "constraints": {"type": "string", "description": "Agreed limits or boundaries"},
    "tracker_ref": {"type": "string", "description": "Stable issue/ticket reference"},
    "status": {"type": "string", "enum": ["active", "waiting", "blocked", "paused"], "description": "Assignment status"},
    "stage": {"type": "string", "description": "Brief current progress stage"},
    "blocker": {"type": "string", "description": "What blocks continuation"},
    "unblock": {"type": "string", "description": "Specific action or decision needed to continue"},
    "outcome": {"type": "string", "enum": ["done", "cancelled"], "description": "Terminal outcome for close"},
    "include_closed": {"type": "boolean", "description": "Include closed assignments when listing"},
}


def _transaction():
    from hermes_cli.sqlite_util import transaction

    return transaction(_connect(), immediate=True)


def is_assignment_id(value: object) -> bool:
    return isinstance(value, str) and bool(ASSIGNMENT_ID_RE.fullmatch(value))


def canonical_assignment_id(value: object) -> str:
    if isinstance(value, str) and _LEGACY_GOAL_ID_RE.fullmatch(value):
        return "asgn-" + value.removeprefix("project-")
    return value if isinstance(value, str) else ""


def owns_main(agent: Any) -> bool:
    from agent.delegation_context import is_delegated_child_context
    from hermes_runtime.adapters.hermes import enabled
    from hermes_runtime.adapters.state import resolve_home

    return (
        enabled()
        and not getattr(agent, "side_agent", False)
        and not getattr(agent, "_persist_disabled", False)
        and not getattr(agent, "_interrupt_requested", False)
        and getattr(agent, "platform", None) not in {"cron", "subagent"}
        and not is_delegated_child_context()
        and resolve_home(getattr(agent, "session_id", None)) is not None
    )


def _text(args: dict[str, Any], key: str, *, required: bool = False, limit: int = 4000) -> str:
    value = args.get(key, "")
    if value is None and not required:
        return ""
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"Invalid {key}")
    return value.strip()


def _legacy_asgn_id(old_id: str) -> str:
    if _LEGACY_GOAL_ID_RE.fullmatch(old_id):
        return "asgn-" + old_id.removeprefix("project-")
    return "asgn-" + hashlib.sha256(old_id.encode()).hexdigest()[:32]


def _migrate_legacy_row(conn: sqlite3.Connection, row: tuple) -> None:
    old_id, parent_sid, goal_text, archived, paused, raw_ws, created_at, updated_at = row
    try:
        ws = json.loads(raw_ws or "{}")
    except (TypeError, ValueError):
        ws = {}
    if not isinstance(ws, dict):
        ws = {}
    goal_state = ws.get("goal_state")
    if not isinstance(goal_state, dict):
        return
    has_msgs = conn.execute("SELECT 1 FROM delegated_project_messages WHERE subagent_id=? LIMIT 1", (old_id,)).fetchone()
    if goal_state.get("parent_goal_id"):
        if has_msgs:
            ws.pop("goal_state", None)
            ws.pop("external_wait", None)
            conn.execute("UPDATE delegated_projects SET workspace_json=? WHERE subagent_id=?", (json.dumps(ws), old_id))
        else:
            conn.execute("DELETE FROM delegated_projects WHERE subagent_id=?", (old_id,))
        return

    asgn_id = _legacy_asgn_id(old_id)
    status = _LEGACY_STATUS_MAP.get(str(goal_state.get("status") or "ready"), "active")
    if status not in TERMINAL_STATUSES:
        status = "cancelled" if archived else ("paused" if paused else status)
    contract = goal_state.get("contract") if isinstance(goal_state.get("contract"), dict) else {}
    source = goal_state.get("source") if isinstance(goal_state.get("source"), dict) else {}
    outcome = str(contract.get("outcome") or goal_text or "").strip()
    title = (goal_text or outcome or old_id).strip()[:300]
    tracker_ref = str(source.get("id") or "").strip() if source.get("kind") == "tracker" else None
    conn.execute(
        "INSERT OR IGNORE INTO assignments(assignment_id,parent_session_id,title,goal,criteria,constraints,"
        "tracker_ref,status,stage,blocker,unblock,created_at,updated_at,closed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            asgn_id, parent_sid, title, outcome or title,
            str(contract.get("verification") or "").strip(), str(contract.get("constraints") or "").strip(),
            tracker_ref or None, status, str(goal_state.get("stage") or "").strip(),
            str(goal_state.get("blocker") or "").strip(), str(goal_state.get("unblock") or "").strip(),
            created_at, updated_at, updated_at if status in TERMINAL_STATUSES else None,
        ),
    )
    conn.execute(
        "UPDATE delegated_projects SET assignment_id=? "
        "WHERE json_extract(workspace_json, '$.goal_owner_id')=? AND assignment_id IS NULL",
        (asgn_id, old_id),
    )
    conn.execute(
        "UPDATE delegated_project_messages SET assignment_id=? "
        "WHERE json_extract(origin_json, '$.goal_project_id')=? AND assignment_id IS NULL",
        (asgn_id, old_id),
    )
    if has_msgs:
        ws.pop("goal_state", None)
        ws.pop("external_wait", None)
        conn.execute(
            "UPDATE delegated_projects SET workspace_json=?, assignment_id=? WHERE subagent_id=?",
            (json.dumps(ws), asgn_id, old_id),
        )
        conn.execute(
            "UPDATE delegated_project_messages SET assignment_id=? WHERE subagent_id=? AND assignment_id IS NULL",
            (asgn_id, old_id),
        )
    else:
        conn.execute("DELETE FROM delegated_projects WHERE subagent_id=?", (old_id,))


def migrate_legacy_goals(conn: sqlite3.Connection) -> bool:
    """Idempotently migrate legacy delegated_projects goal_state rows into assignments."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assignments'").fetchone():
        return False
    if conn.execute("SELECT 1 FROM state_meta WHERE key=?", (_MIGRATION_META_KEY,)).fetchone():
        return False
    conn.execute(
        "UPDATE session_admissions SET status='terminal', outcome='cancelled' "
        "WHERE principal_id='internal:goal-publication' AND status='queued'"
    )
    rows = conn.execute(
        "SELECT subagent_id, parent_session_id, goal, archived, paused, workspace_json, created_at, updated_at "
        "FROM delegated_projects WHERE json_type(workspace_json, '$.goal_state') = 'object'"
    ).fetchall()
    for row in rows:
        _migrate_legacy_row(conn, row)
    conn.execute(
        "INSERT INTO state_meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value='1'",
        (_MIGRATION_META_KEY,),
    )
    return True


def _row_to_dict(row: Any) -> dict[str, Any]:
    return dict(zip(_COLUMNS, row, strict=True)) if not isinstance(row, sqlite3.Row) else dict(row)


ASSIGNMENT_NO_PROGRESS_LIMIT = 3


def assignment(conn, aid):
    row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE assignment_id=?", (aid,)).fetchone()
    if not row:
        raise ValueError("Unknown assignment")
    data = _row_to_dict(row)
    data["required_steps"] = json.loads(data["required_steps"])
    data["resources"] = json.loads(data.pop("resources_json"))
    return data


def ancestors(conn, aid):
    while aid:
        node = assignment(conn, aid)
        yield node
        aid = node["parent_assignment_id"]


def can_delegate(agent):
    from tools.delegate_tool import _get_max_spawn_depth, _get_orchestrator_enabled

    return (
        "delegate_task" in getattr(agent, "valid_tool_names", ())
        and getattr(agent, "_delegate_role", "") == "orchestrator"
        and _get_orchestrator_enabled()
        and agent._delegate_depth < _get_max_spawn_depth()
    )


def active_input(conn, agent):
    from tools.delegate_mail_store import same_session

    mid = getattr(agent, "_delegation_id", None)
    if not mid or getattr(agent, "_interrupt_requested", False) or getattr(agent, "_persist_disabled", False):
        return None
    row = conn.execute(
        """
        SELECT a.assignment_id,p.session_id FROM delegated_project_messages m
        JOIN assignments a ON a.assignment_id=m.assignment_id AND a.generation=m.generation
        JOIN delegated_projects p ON p.subagent_id=m.subagent_id AND p.subagent_id=a.executor_id
        WHERE m.message_id=? AND m.claim_token=? AND m.state='running' AND p.archived=0 AND p.paused=0
        AND m.subagent_id=? AND a.assignment_id=?
        AND (a.resources_json='[]' OR EXISTS (
            SELECT 1 FROM assignment_resource_requests r WHERE r.assignment_id=a.assignment_id
            AND r.generation=a.generation AND r.message_id=m.message_id AND r.claim_token=m.claim_token
            AND r.state='held' AND NOT r.worker_done))""",
        (
            mid,
            getattr(agent, "_assignment_claim", None),
            getattr(agent, "_persistent_project_id", None),
            getattr(agent, "_assignment_id", None),
        ),
    ).fetchone()
    if (
        row
        and same_session(conn, row[1], agent.session_id)
        and all(node["status"] not in TERMINAL_STATUSES | {"paused"} for node in ancestors(conn, row[0]))
    ):
        return row[0]


def check_owner(conn, agent, data, *, self_update=False, human_decision=False):
    from tools.delegate_mail_store import same_session

    branch = list(ancestors(conn, data["parent_assignment_id"]))
    if any(n["status"] in TERMINAL_STATUSES | {"paused", "blocked"} for n in branch):
        raise ValueError("Assignment ancestor is closed or held")
    if getattr(agent, "_delegate_depth", 0) or getattr(agent, "_delegation_id", None):
        active = active_input(conn, agent)
        if active and self_update and data["assignment_id"] == active:
            return
        if active and can_delegate(agent):
            for node in branch:
                if node["executor_id"]:
                    if node["assignment_id"] == active:
                        return
                    break
    elif (human_decision or not any(n["executor_id"] for n in branch)) and same_session(
        conn, branch[-1]["parent_session_id"] if branch else data["parent_session_id"], agent.session_id
    ):
        return
    raise ValueError("This assignment belongs to another conversation")


def requirements(conn, data):
    children = conn.execute(
        "SELECT assignment_id,step_key,revision,status FROM assignments WHERE parent_assignment_id=?",
        (data["assignment_id"],),
    ).fetchall()
    done = {key for _, key, rev, state in children if state == "done" and rev == data["revision"]}
    return {
        "missing_steps": sorted(set(data["required_steps"]) - done),
        "open_children": [aid for aid, _, _, state in children if state in OPEN_STATUSES],
    }


def retire_continuation(conn, aid):
    conn.execute(
        "UPDATE agentready_inbox SET delivered_at=?, content='null' WHERE delivered_at IS NULL AND message_id LIKE ?",
        (time.time(), f"continue:{aid}:%"),
    )


def progress(conn, data, fact):
    for node in (data, assignment(conn, data["parent_assignment_id"]) if data["parent_assignment_id"] else None):
        if not node:
            continue
        facts = json.loads(node["facts"])
        key = [data["step_key"] or data["assignment_id"], data["revision"], fact]
        if key not in facts:
            retire_continuation(conn, node["assignment_id"])
            conn.execute(
                "UPDATE assignments SET facts=?,progressed=1,episode=episode+(idle_count>=?),idle_count=0 "
                "WHERE assignment_id=?",
                (json.dumps([*facts, key]), ASSIGNMENT_NO_PROGRESS_LIMIT, node["assignment_id"]),
            )


def validate_steps(steps):
    if not isinstance(steps, list) or not all(isinstance(s, str) and s.strip() for s in steps):
        raise ValueError("required_steps must be a list of non-empty keys")
    return json.dumps(sorted(set(steps)))


def account_attempt(conn, aid, *, report=None, position=None):
    """Charge an accepted input once. Return an escalation only on the threshold edge."""
    data = assignment(conn, aid)
    if report:
        if not conn.execute(
            "UPDATE delegated_project_messages SET accounted=1 WHERE message_id=? AND assignment_id=? "
            "AND generation=? AND accounted=0",
            (report, aid, data["generation"]),
        ).rowcount:
            return
    elif position is None or position <= data["last_input"]:
        return
    retire_continuation(conn, aid)
    count = 0 if data["progressed"] else min(data["idle_count"] + 1, ASSIGNMENT_NO_PROGRESS_LIMIT)
    conn.execute(
        "UPDATE assignments SET progressed=0,idle_count=?,last_input=COALESCE(?,last_input) WHERE assignment_id=?",
        (count, position, aid),
    )
    if count == ASSIGNMENT_NO_PROGRESS_LIMIT:
        accepted = conn.execute("SELECT evidence FROM delegated_project_messages WHERE message_id=?",
                                (data["accepted_id"],)).fetchone()
        reason = (
            f"{aid}: no confirmed progress in {count} attempts. Stage: {data['stage'] or data['title']}. "
            f"Last accepted: {accepted[0] if accepted else data['result'] or 'none'} "
            f"({data['accepted_id'] or aid}). Review evidence or reassign."
        )
        conn.execute(
            "UPDATE assignments SET status='blocked',blocker=?,unblock='Review evidence or reassign' "
            "WHERE assignment_id=?",
            (reason, aid),
        )
        resources_store.reconcile(conn)
        if data["idle_count"] < count:
            return reason


def _pending_operation(conn, session, home, taken):
    from hermes_runtime.adapters.state import resolve_home

    rows = conn.execute("""
        SELECT op.session_id, op.operation_id, op.state FROM tool_operations op
        LEFT JOIN sessions s ON s.id=op.session_id
        WHERE op.deferred=1 AND op.delivered_at IS NULL
          AND (op.session_id=? OR s.ended_at IS NULL OR s.end_reason='compression')
    """, (session,))
    for sid, operation_id, state in rows:
        # A parent link alone does not make a tool, cron or delegated session a home continuation.
        if sid != session and (home is None or resolve_home(sid) != home):
            continue
        if state == "running":
            return True
        # publish() reconciles delivered_at on a later pass. A consumed completion
        # cannot wake the agent again, even if the operation still has a null stamp.
        receipt = conn.execute("SELECT message_id, delivered_at FROM agentready_inbox WHERE event_key=?",
                               (json.dumps(["tool_operation", operation_id]),)).fetchone()
        if receipt is None or (receipt[1] is None and receipt[0] not in taken):
            return True
    return False


def _awaiting_delivery(conn, data, current, turn):
    from hermes_runtime.adapters.state import resolve_home

    if current:
        # A project executor owes its own report, independent of the home mailbox.
        session = conn.execute("SELECT session_id FROM delegated_projects WHERE subagent_id=?",
                               (data["executor_id"],)).fetchone()[0]
        return _pending_operation(conn, session, None, ())
    wakeup = getattr(turn, "wakeup", None)
    if getattr(turn, "pending", None) or (wakeup and wakeup.is_set()):
        return True
    session = data["parent_session_id"]
    home = resolve_home(session)
    taken = getattr(turn, "_taken_inputs", ())
    if home is not None:
        # Acknowledgement waits for turn.finish(), including for inputs already admitted.
        if any(mid not in taken for (mid,) in conn.execute(
            "SELECT message_id FROM agentready_inbox WHERE delivered_at IS NULL"
        )):
            return True
    return _pending_operation(conn, session, home, taken)


def finish_state(conn, data, current=None, *, timer_result=False, turn=None):
    if _awaiting_delivery(conn, data, current, turn):
        return "wait"
    return _assignment_state_for_finish(conn, data, current, timer_result=timer_result)


def _assignment_state_for_finish(conn, data, current=None, *, timer_result=False):
    """Distinguish a real wait, an actionable obligation and a report ready for review."""
    from tools.async_delegation import _owner_liveness

    if data["status"] in TERMINAL_STATUSES | {"paused"}:
        return "wait"
    if data["status"] == "blocked" and data["blocker"] and data["unblock"]:
        return "wait"
    aid = data["assignment_id"]
    if mode := deps.finish(conn, data):
        return mode
    workers = conn.execute(
        """SELECT m.state,m.owner_pid,m.owner_started_at FROM delegated_project_messages m
        JOIN delegated_projects p USING(subagent_id) WHERE m.assignment_id=? AND m.message_id IS NOT ?
        AND m.state IN ('pending','running') AND p.paused=0 AND p.archived=0""",
        (aid, current),
    )
    alive = _owner_liveness()
    busy = any((state == "pending" and not data["resources"]) or
               (state == "running" and alive and alive(pid, started)) for state, pid, started in workers)
    remaining = requirements(conn, data)
    children = [assignment(conn, cid) for cid in remaining["open_children"]]
    if any(c["report_id"] and c["report_id"] != c["accepted_id"] or c["status"] == "blocked" for c in children):
        return "work"
    if data["report_id"] and data["report_id"] != data["accepted_id"]:
        return "work"
    if set(remaining["missing_steps"]) - {c["step_key"] for c in children}:
        return "work"
    if any(_assignment_state_for_finish(conn, child) != "wait" for child in children):
        return "work"
    if data["status"] == "waiting" and data["blocker"] and data["unblock"]:
        return "wait"
    if children or busy or resources_store.waiting(conn, data, current):
        return "wait"
    if not timer_result and AssignmentStore._active_cron_jobs(aid):
        return "wait"
    if data["requires_human"] and not data["human_input"]:
        return "human" if current else "work"
    if current and not remaining["missing_steps"]:
        return "report"
    return "work"


def settle_assignment(conn, message, result):
    from gateway.response_filters import is_intentional_silence_response
    from tools.delegate_project_store import _assignment_state

    aid, mid = message["assignment_id"], message["message_id"]
    data = assignment(conn, aid)
    held = _assignment_state(conn, aid) == "paused"
    candidate = {**data, "status": "active"} if data["status"] == "paused" else data
    completed = result.get("status") == "completed"
    summary = str(result.get("summary") or "").strip()
    silent = not summary or is_intentional_silence_response(summary)
    mail_id = json.loads(message["options_json"]).get("agent_mail_id")
    timer_result = bool(mail_id and not silent and conn.execute(
        "SELECT 1 FROM delegation_mail WHERE message_id=? AND json_extract(origin_json,'$.timer') IS NOT NULL",
        (mail_id,),
    ).fetchone())
    mode = finish_state(conn, candidate, mid, timer_result=timer_result) if completed else "report"
    if held and mode == "human":
        mode = "work"
    if mode == "human":
        data.update(blocker=f"Human review required for {data['revision']}", unblock="Confirm the revision in main")
        data["status"] = "waiting"
        conn.execute(
            "UPDATE assignments SET status='waiting',blocker=?,unblock=? WHERE assignment_id=?",
            (data["blocker"], data["unblock"], aid),
        )
    if data["status"] in {"blocked", "waiting"} and data["blocker"] and data["unblock"]:
        result.update(status="blocked", summary=f"{aid}: {data['blocker']}. Next: {data['unblock']}")
        conn.execute(
            "UPDATE delegated_project_messages SET state='blocked',result_json=? WHERE message_id=?",
            (json.dumps(result), mid),
        )
        return True
    if mode == "report" and silent and completed:
        mode = "work"
    if mode == "report":
        conn.execute("UPDATE assignments SET report_id=? WHERE assignment_id=?", (mid, aid))
        return True
    if mode == "work":
        escalation = None if held else account_attempt(conn, aid, report=mid)
        if escalation:
            result.update(status="blocked", summary=escalation)
            conn.execute(
                "UPDATE delegated_project_messages SET result_json=? WHERE message_id=?", (json.dumps(result), mid)
            )
            return True
        if (
            assignment(conn, aid)["status"] != "blocked"
            and not conn.execute(
                "SELECT 1 FROM delegated_project_messages WHERE assignment_id=? AND state='pending'", (aid,)
            ).fetchone()
        ):
            conn.execute(
                """INSERT INTO delegated_project_messages
                (message_id,subagent_id,assignment_id,generation,revision,origin_json,content,event_key,accepted_at)
                SELECT ?,subagent_id,assignment_id,generation,revision,origin_json,?,'continue:'||message_id,?
                FROM delegated_project_messages WHERE message_id=?""",
                ("project-msg-" + uuid.uuid4().hex, "Continue unfinished assignment " + aid, time.time(), mid),
            )
    result.update(status="waiting", summary=None)
    conn.execute(
        "UPDATE delegated_project_messages SET published=1,result_json=? WHERE message_id=?", (json.dumps(result), mid)
    )
    return False


def check_finish(conn, data):
    remaining = requirements(conn, data)
    missing = remaining["missing_steps"] + remaining["open_children"]
    if data["idle_count"] >= ASSIGNMENT_NO_PROGRESS_LIMIT:
        missing.append("new confirmed progress")
    if data["requires_human"] and not data["human_input"]:
        missing.append("human acceptance")
    if data["report_id"] and data["report_id"] != data["accepted_id"]:
        missing.append(data["report_id"])
    if data["executor_id"]:
        current = conn.execute(
            """SELECT message_id,revision,state,decision FROM delegated_project_messages
            WHERE assignment_id=? AND generation=? AND decision IS NOT 'technical' ORDER BY rowid DESC LIMIT 1""",
            (data["assignment_id"], data["generation"]),
        ).fetchone()
        # A purely technical wake creates no candidate. It cannot validate an older generation either.
        if (current and tuple(current) != (data["accepted_id"], data["revision"], "completed", "accepted")) or (
            not current and data["accepted_id"]
        ):
            missing.append("accepted result")
    if not (data["result"] or data["accepted_id"]) and (
        data["required_steps"] or data["step_key"]
        or conn.execute("SELECT 1 FROM assignments WHERE parent_assignment_id=?", (data["assignment_id"],)).fetchone()
    ):
        missing.append("own result")
    if missing:
        raise ValueError("Missing: " + ", ".join(missing))


class AssignmentStore:
    """Durable store for user/tracker assignments in the profile's state.db."""

    def __init__(self, parent: Any):
        from hermes_constants import get_hermes_home
        from hermes_state_registry import acquire

        db = getattr(parent, "_session_db", None)
        if db is None:
            raise ValueError("Assignments require the parent's SessionDB")
        self.db_path = Path(db.db_path)
        if self.db_path.resolve() != (get_hermes_home() / "state.db").resolve():
            raise ValueError("Assignment scope must match the owning profile's state.db")
        self.actor = parent
        self.parent_id = str(parent.session_id)
        self._display_progress = getattr(parent, "tool_progress_callback", None)
        self.db = acquire(self.db_path)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        from hermes_state_registry import release_or_close

        release_or_close(self.db)

    def resolve(self, sid: str) -> str:
        return self.db.resolve_resume_session_id(sid) or sid

    def lineage(self) -> list[str]:
        return self.db.get_compression_lineage(self.parent_id) or [self.parent_id]

    def ensure_migrated(self) -> None:
        with _transaction() as conn:
            migrate_legacy_goals(conn)

    def get(self, assignment_id: str) -> dict[str, Any]:
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            data = assignment(conn, canonical_assignment_id(assignment_id))
            check_owner(conn, self.actor, data, self_update=True)
            return deps.describe(conn, {**data, **requirements(conn, data), **resources_store.description(conn, data)}, self.actor)

    def open(
        self,
        *,
        title="",
        goal="",
        criteria="",
        constraints="",
        tracker_ref=None,
        parent_assignment_id=None,
        step_key="",
        revision="",
        required_steps=None,
        requires_human=False,
        resources=None,
        depends_on=deps.UNSET,
    ):
        from tools.delegate_tool import _get_max_spawn_depth

        if not title.strip() and not goal.strip():
            raise ValueError("Provide title or goal to open an assignment")
        title = (title.strip() or goal.strip())[:300]
        tracker = (tracker_ref or "").strip() or None
        lineage = self.lineage()
        marks = ",".join("?" for _ in lineage)
        now = time.time()
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            if getattr(self.actor, "_delegate_depth", 0):
                current = active_input(conn, self.actor)
                if not current or not can_delegate(self.actor) or parent_assignment_id not in (None, current):
                    raise ValueError("Requires an active orchestrator assignment")
                parent_assignment_id = current
            draft = dict(parent_assignment_id=parent_assignment_id, parent_session_id=self.parent_id)
            check_owner(conn, self.actor, draft)
            keys = resources_store.normalize(resources, ancestors(conn, parent_assignment_id))
            if len(list(ancestors(conn, parent_assignment_id))) >= _get_max_spawn_depth():
                raise ValueError("Assignment depth limit reached")
            if tracker:
                existing = conn.execute(
                    f"SELECT assignment_id FROM assignments WHERE parent_assignment_id IS ? "
                    f"AND (parent_assignment_id IS NOT NULL OR parent_session_id IN ({marks})) "
                    "AND step_key=? AND tracker_ref=? AND status NOT IN ('done','cancelled')",
                    (parent_assignment_id, *lineage, step_key, tracker),
                ).fetchone()
                if existing:
                    data = assignment(conn, existing[0])
                    if resources is not None and keys != data["resources"]:
                        raise ValueError("Conflicting assignment resources")
                    deps.replace(conn, self.actor, data, depends_on, existing=True)
                    return deps.describe(conn, data, self.actor)
            aid = "asgn-" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO assignments(assignment_id,parent_session_id,title,goal,criteria,constraints,"
                "tracker_ref,created_at,updated_at,parent_assignment_id,step_key,revision,required_steps,requires_human,resources_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    self.parent_id,
                    title,
                    goal.strip() or title,
                    criteria.strip(),
                    constraints.strip(),
                    tracker,
                    now,
                    now,
                    parent_assignment_id,
                    step_key,
                    revision,
                    validate_steps(required_steps or []),
                    requires_human, json.dumps(keys),
                ),
            )
            data = assignment(conn, aid)
            deps.replace(conn, self.actor, data, depends_on)
            return deps.describe(conn, data, self.actor)

    def list(self, *, include_closed=False, limit=30):
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            rows = conn.execute(
                "SELECT assignment_id FROM assignments WHERE ? OR status NOT IN ('done','cancelled') "
                "ORDER BY status IN ('done','cancelled'),updated_at DESC",
                (include_closed,),
            )
            result = []
            for (aid,) in rows:
                data = assignment(conn, aid)
                try:
                    check_owner(conn, self.actor, data, self_update=True)
                except ValueError:
                    continue
                result.append(deps.describe(conn, {**data, **requirements(conn, data), **resources_store.description(conn, data)}, self.actor))
                if len(result) >= limit:
                    break
            return result

    @staticmethod
    def bind(conn, store, aid, project_id, content):
        data = assignment(conn, aid)
        check_owner(conn, store.actor, data)
        if data["status"] in TERMINAL_STATUSES | {"paused"}:
            raise ValueError("Assignment is closed or paused")
        if (
            data["report_id"]
            and data["report_id"] != data["accepted_id"]
            and not store.report_id
            and store.replace_generation is None
            and data["status"] != "blocked"
        ):
            raise ValueError("Accept the outstanding report or return it via send(report_id=...)")
        generation = data["generation"]
        if store.replace_generation is not None:
            if generation != store.replace_generation or not data["executor_id"]:
                raise ValueError("Stale generation")
            conn.execute(
                """UPDATE delegated_project_messages SET state='cancelled',claim_token=NULL,published=1
                            WHERE assignment_id=? AND generation=? AND state IN ('pending','running')""",
                (aid, generation),
            )
            conn.execute("UPDATE delegated_project_messages SET published=1 WHERE assignment_id=? AND generation=?",
                         (aid, generation))
            conn.execute(
                """UPDATE async_delegations SET delivery_state='suppressed',delivery_claim=NULL
                            WHERE delegation_id IN (SELECT message_id FROM delegated_project_messages
                            WHERE assignment_id=? AND generation=?)""",
                (aid, generation),
            )
            generation += 1
        elif data["executor_id"] not in (None, project_id):
            raise ValueError("Specify replace_generation to change executor")
        elif not generation:
            generation = 1
        if store.report_id:
            if store.report_id != data["report_id"] or generation != data["generation"]:
                raise ValueError("Stale report")
            previous = conn.execute(
                "SELECT decision,reason FROM delegated_project_messages WHERE message_id=?", (store.report_id,)
            ).fetchone()
            if previous[0] == "escalated":
                if previous[1] != content:
                    raise ValueError("Conflicting return for an escalated report")
                store.blocked_return = {"status": "blocked", "report_id": store.report_id}
                return None, None
            escalated = account_attempt(conn, aid, report=store.report_id)
            if escalated or assignment(conn, aid)["idle_count"] >= ASSIGNMENT_NO_PROGRESS_LIMIT:
                conn.execute(
                    "UPDATE delegated_project_messages SET decision='escalated',reason=? WHERE message_id=?",
                    (content, store.report_id),
                )
                store.blocked_return = {"status": "blocked", "report_id": store.report_id}
                if escalated:
                    store.blocked_return["escalation"] = escalated
                return None, None
            conn.execute(
                "UPDATE delegated_project_messages SET decision=COALESCE(decision,'returned'),reason=CASE "
                "WHEN decision IS NULL THEN ? ELSE reason END WHERE message_id=?",
                (content, store.report_id),
            )
        retire_continuation(conn, aid)
        conn.execute(
            """UPDATE assignments SET generation=?,executor_id=?,status='active',report_id=NULL,
                        blocker='',unblock='' WHERE assignment_id=?""",
            (generation, project_id, aid),
        )
        conn.execute("UPDATE delegated_projects SET paused=0 WHERE subagent_id=?", (project_id,))
        return generation, data["revision"]

    @staticmethod
    def _report_context(data, remaining):
        return (f"Assignment report_id={data['report_id'] or 'null'}, revision={data['revision']!r}, "
                f"generation={data['generation']}, missing_steps={remaining['missing_steps']}, "
                f"open_children={remaining['open_children']}.")

    def _decision(self, conn, data, fields):
        mid = fields.get("accept_report_id")
        if not mid:
            return
        reason = _text(fields, "reason", required=True)
        evidence = _text(fields, "evidence") or data["revision"] or "accepted"
        row = conn.execute(
            "SELECT decision,reason,evidence FROM delegated_project_messages WHERE message_id=? "
            "AND assignment_id=? AND generation=? AND revision=? AND state='completed'",
            (mid, data["assignment_id"], data["generation"], data["revision"]),
        ).fetchone()
        if not row or mid != data["report_id"] or (row[0] and tuple(row) != ("accepted", reason, evidence)):
            context = self._report_context(data, requirements(conn, data))
            raise ValueError(
                f"Stale or conflicting report. {context} "
                "Only a completed project-msg-... matching this report_id, revision and generation can be accepted. "
                "A null report_id means no report is ready. Never accept an agent-mail ID."
            )
        if not row[0]:
            remaining = requirements(conn, data)
            if remaining["open_children"] or remaining["missing_steps"]:
                context = self._report_context(data, remaining)
                raise ValueError(f"Cannot accept a report while steps are outstanding. {context}")
            conn.execute(
                "UPDATE delegated_project_messages SET decision='accepted',reason=?,evidence=? WHERE message_id=?",
                (reason, evidence, mid),
            )
            progress(conn, data, ["accepted", evidence])
            escalation = account_attempt(conn, data["assignment_id"], report=mid)
            if escalation:
                data["escalation"] = escalation
        data["accepted_id"] = mid

    def _changes(self, conn, data, fields):
        editable = {"title", "goal", "criteria", "constraints", "stage", "blocker", "unblock", "revision", "result"}
        changes = {key: _text(fields, key) for key in editable & fields.keys() if fields[key] is not None}
        if "required_steps" in fields:
            changes["required_steps"] = validate_steps(fields["required_steps"])
            if not set(data["required_steps"]) <= set(fields["required_steps"]):
                raise ValueError("Cannot remove mandatory steps")
        if fields.get("requires_human"):
            changes["requires_human"] = 1
        if changes.get("revision", data["revision"]) != data["revision"]:
            if fields.get("accept_report_id"):
                raise ValueError("Cannot accept a report for another revision")
            changes.update(human_input=None, result=None)
        if "result" in changes and not data["executor_id"] and changes["result"]:
            progress(conn, data, ["result", _text(fields, "evidence") or data["revision"] or "completed"])
        if fields.get("human_approved"):
            if not owns_main(self.actor) or not getattr(self.actor, "_assignment_human", False):
                raise ValueError("Human confirmation requires a user turn")
            if fields.get("revision") != data["revision"] or not data["requires_human"]:
                raise ValueError("Confirm the current revision")
            remaining = requirements(conn, data)
            if remaining["open_children"] or remaining["missing_steps"]:
                raise ValueError("Confirm the current revision")
            changes["human_input"] = 1
            if data["status"] == "waiting":
                changes.update(status="active", blocker="", unblock="")
            progress(conn, data, "human acceptance")
        self._decision(conn, data, fields)
        if fields.get("accept_report_id"):
            changes["accepted_id"] = data["accepted_id"]
        return changes

    def update(self, assignment_id: str, **fields: Any) -> dict[str, Any]:
        cid = canonical_assignment_id(assignment_id)
        now = time.time()
        status = fields.get("status")
        if status is not None and status not in ALL_STATUSES:
            raise ValueError("Invalid assignment status")
        with resources_store.changes(_transaction(), enroll=True) as conn:
            migrate_legacy_goals(conn)
            current = assignment(conn, cid)
            check_owner(
                conn,
                self.actor,
                current,
                human_decision=fields.keys() == {"human_approved", "revision"} and fields["human_approved"] is True,
                self_update=(
                    fields.keys() <= {"stage", "blocker", "unblock", "status", "required_steps", "requires_human"}
                    and status not in TERMINAL_STATUSES | {"paused"}
                ),
            )
            if current["status"] in TERMINAL_STATUSES:
                if "depends_on" in fields:
                    raise ValueError("Assignment is already closed")
                if status == current["status"] and fields.get("accept_report_id") == current["accepted_id"]:
                    self._decision(conn, current, fields)
                    return current
                raise ValueError("Assignment is already closed")
            deps.replace(conn, self.actor, current, fields.get("depends_on", deps.UNSET))
            changes = self._changes(conn, current, fields)
            if fields.get("accept_report_id") and assignment(conn, cid)["idle_count"] >= ASSIGNMENT_NO_PROGRESS_LIMIT:
                status = None
                changes.pop("blocker", None)
                changes.pop("unblock", None)
            if status:
                changes["status"] = status
                if status in {"active", "waiting", "done", "cancelled"}:
                    changes.setdefault("blocker", "")
                    changes.setdefault("unblock", "")
            if status in TERMINAL_STATUSES:
                changes["closed_at"] = now
            changes["updated_at"] = now
            cols = ", ".join(f"{key}=?" for key in changes)
            conn.execute(f"UPDATE assignments SET {cols} WHERE assignment_id=?", (*changes.values(), cid))
            updated = assignment(conn, cid)
            deps.sync_revision(conn, updated)
            if current.get("escalation"):
                updated["escalation"] = current["escalation"]
            if status == "done":
                check_finish(conn, updated)
                progress(conn, updated, "done")
            if status in {"blocked", "paused", "waiting"}:
                retire_continuation(conn, cid)
            if status in {"blocked", "paused"}:
                from tools.delegate_project_store import retire_mail_wakes

                retire_mail_wakes(conn, assignment_id=cid)
            affected = [cid]
            if status == "cancelled":
                for parent in affected:
                    affected.extend(
                        r[0]
                        for r in conn.execute(
                            "SELECT assignment_id FROM assignments "
                            "WHERE parent_assignment_id=? AND status NOT IN ('done','cancelled')",
                            (parent,),
                        )
                    )
                conn.executemany(
                    "UPDATE assignments SET status='cancelled',closed_at=?,updated_at=? WHERE assignment_id=?",
                    [(now, now, aid) for aid in affected],
                )
            for aid in affected:
                if status in TERMINAL_STATUSES:
                    self._cancel(conn, aid, now)
            mail = status in TERMINAL_STATUSES and deps.notify(conn, affected, self.actor)
            wake = deps.affected_inputs(conn, cid)
            updated = deps.describe(conn, updated, self.actor)
        deps.publish(wake, mail or (current["status"] in {"paused", "blocked"} and status in {"active", "waiting"}))
        if status in TERMINAL_STATUSES:
            for aid in affected:
                self._remove_cron_jobs(aid)
        elif status == "paused" and current["status"] != "paused":
            self._sync_cron_pause(cid, True)
        elif current["status"] in {"paused", "blocked"} and status in {"active", "waiting"}:
            self._sync_cron_pause(cid, False)
        return updated

    def close(self, assignment_id, *, outcome="done", stage=None, **fields):
        if outcome not in TERMINAL_STATUSES:
            raise ValueError("Close outcome must be 'done' or 'cancelled'")
        return self.update(assignment_id, status=outcome, stage=stage, **fields)

    @staticmethod
    def _cancel(conn, cid, now):
        from tools.delegate_project_store import cancel_assignment_inputs

        cancel_assignment_inputs(conn, cid)
        conn.execute(
            "UPDATE delegated_project_messages SET state=CASE WHEN state='running' THEN 'cancelled' ELSE state END,"
            "claim_token=NULL,published=1 WHERE assignment_id=? AND generation IS NOT NULL",
            (cid,),
        )
        retire_continuation(conn, cid)
        conn.execute(
            """UPDATE async_delegations SET delivery_state='suppressed',updated_at=?,delivery_claim=NULL
                        WHERE delegation_id IN (SELECT message_id FROM delegated_project_messages WHERE assignment_id=?)
                        AND state NOT IN ('running','finalizing') AND delivery_state IN ('pending','delivered')""",
            (now, cid),
        )

    def pause(self, assignment_id: str) -> dict[str, Any]:
        current = self.get(assignment_id)
        if current["status"] in TERMINAL_STATUSES:
            raise ValueError("Cannot pause a closed assignment")
        if current["status"] == "paused":
            raise ValueError("Assignment is already paused")
        return self.update(current["assignment_id"], status="paused")

    def resume(self, assignment_id: str) -> dict[str, Any]:
        current = self.get(assignment_id)
        if current["status"] in TERMINAL_STATUSES:
            raise ValueError("Cannot resume a closed assignment")
        if current["status"] not in {"paused", "blocked"}:
            raise ValueError("Assignment is not paused or blocked")
        return self.update(current["assignment_id"], status="active", blocker="", unblock="")

    def activity(self, assignment_id: str) -> dict[str, Any]:
        cid = canonical_assignment_id(assignment_id)
        with _transaction() as conn:
            conn.row_factory = sqlite3.Row
            running = any(deps.admissible(conn, row) for row in conn.execute(
                "SELECT m.* FROM delegated_project_messages m JOIN delegated_projects p USING(subagent_id) "
                "WHERE m.assignment_id=? AND m.state IN ('pending', 'running') AND p.paused=0 AND p.archived=0",
                (cid,),
            ))
        jobs = self._active_cron_jobs(cid)
        next_runs = sorted(j["next_run_at"] for j in jobs if isinstance(j.get("next_run_at"), str))
        return {"running_workers": running, "active_timers": bool(jobs), "next_check_at": next_runs[0] if next_runs else None}

    @staticmethod
    def _active_cron_jobs(assignment_id: str) -> list[dict[str, Any]]:
        try:
            from cron.jobs import list_assignment_jobs

            return list_assignment_jobs(assignment_id, active_only=True)
        except (OSError, ValueError, RuntimeError):
            logger.debug("Could not inspect assignment cron jobs for %s", assignment_id, exc_info=True)
            return []

    @staticmethod
    def _sync_cron_pause(assignment_id: str, paused: bool) -> None:
        try:
            from cron.jobs import set_assignment_jobs_paused

            set_assignment_jobs_paused(assignment_id, paused)
        except (OSError, ValueError, RuntimeError):
            logger.warning("Could not %s cron jobs for %s", "pause" if paused else "resume", assignment_id, exc_info=True)

    @staticmethod
    def _remove_cron_jobs(assignment_id: str) -> None:
        try:
            from cron.jobs import remove_assignment_jobs

            remove_assignment_jobs(assignment_id)
        except (OSError, ValueError, RuntimeError):
            logger.warning("Could not remove cron jobs for %s", assignment_id, exc_info=True)


def _touch(agent: Any, assignment_id: str) -> None:
    from hermes_runtime.adapters.assignments_turn import touch_assignment

    touch_assignment(agent, assignment_id)
    cb = getattr(agent, "tool_progress_callback", None)
    if cb is not None:
        from tools.delegate_tool_progress import _safe_progress

        _safe_progress(cb, "subagent.changed")


def _handle_open(agent: Any, store: AssignmentStore, args: dict[str, Any]) -> dict[str, Any]:
    saved = store.open(
        **{k: args[k] for k in _OPEN if k in args},
        title=_text(args, "title", limit=300),
        goal=_text(args, "goal", limit=4000),
        criteria=_text(args, "criteria", limit=2000),
        constraints=_text(args, "constraints", limit=2000),
        tracker_ref=_text(args, "tracker_ref", limit=600) or None,
    )
    _touch(agent, saved["assignment_id"])
    return {"success": True, "assignment": saved}


def _handle_update(agent: Any, store: AssignmentStore, args: dict[str, Any]) -> dict[str, Any]:
    aid = _text(args, "assignment_id", required=True, limit=128)
    fields: dict[str, Any] = {}
    for key, limit in (("title", 300), ("goal", 4000), ("criteria", 2000), ("constraints", 2000),
                       ("stage", 1000), ("blocker", 1500), ("unblock", 1500)):
        if key in args and args[key] is not None:
            fields[key] = _text(args, key, limit=limit)
    if "status" in args and args["status"] is not None:
        fields["status"] = _text(args, "status", required=True, limit=64)
    prev_status = None if args.get("human_approved") else store.get(aid)["status"]
    saved = store.update(aid, **fields, **{k: args[k] for k in _UPDATE if k in args})
    _touch(agent, saved["assignment_id"])
    if prev_status in {"paused", "blocked"} and saved["status"] in {"active", "waiting"}:
        _recover_held_inputs(agent, store, saved["assignment_id"])
    return {"success": True, "assignment": saved}


def _recover_held_inputs(agent: Any, store: AssignmentStore, assignment_id: str) -> None:
    """Start worker inputs and mail the claim loop held while the assignment was paused or blocked.

    Best effort: the status update is already committed, and inputs stay saved for the next
    turn's recovery. Like the turn-start recovery, inputs without a wake route run inline here."""
    from tools.delegate_projects import recover_project_work

    try:
        rows = store.db._read_all(
            "SELECT p.subagent_id FROM delegated_projects p JOIN delegation_mail m ON m.target_session_id=p.session_id "
            "WHERE p.archived=0 AND m.delivered_at IS NULL "
            "AND COALESCE(json_extract(m.origin_json,'$.assignment_id'),p.assignment_id)=? "
            "UNION SELECT subagent_id FROM delegated_project_messages WHERE assignment_id=? AND state='pending'",
            (assignment_id, assignment_id),
        )
        if rows:
            recover_project_work(agent, {row[0] for row in rows})
    except sqlite3.Error:
        logger.warning("Could not start held inputs for assignment %s", assignment_id, exc_info=True)


def _handle_close(agent: Any, store: AssignmentStore, args: dict[str, Any]) -> dict[str, Any]:
    aid = _text(args, "assignment_id", required=True, limit=128)
    outcome = _text(args, "outcome", limit=32) or "done"
    stage = _text(args, "stage", limit=1000) if "stage" in args and args["stage"] is not None else None
    saved = store.close(aid, outcome=outcome, stage=stage, **{k: args[k] for k in _DECIDE if k in args})
    _touch(agent, saved["assignment_id"])
    return {"success": True, "assignment": saved}


def _handle_list(_agent: Any, store: AssignmentStore, args: dict[str, Any]) -> dict[str, Any]:
    include_closed = bool(args.get("include_closed", False))
    return {"success": True, "assignments": store.list(include_closed=include_closed)}


_OP_HANDLERS = {
    "open": _handle_open,
    "update": _handle_update,
    "close": _handle_close,
    "list": _handle_list,
}
_DECIDE = {"accept_report_id", "reason", "evidence", "result"}
_UPDATE = _DECIDE | {"depends_on", "required_steps", "revision", "requires_human", "human_approved"}
_OPEN = {"resources", "depends_on", "parent_assignment_id", "step_key", "required_steps", "revision", "requires_human"}
_SCHEMA_FIELDS.update({key: {"type": "string"} for key in _UPDATE | _OPEN | {"report_id"}})
_SCHEMA_FIELDS.update(resources={"type": "array", "items": {"type": "string"}},
                      depends_on={"type":"array", "items":{"type":"string"}, "uniqueItems":True,
                                 "description":"Open/update only. Replace required assignment IDs before first start."},
                      required_steps={"type": "array", "items": {"type": "string"},
                                      "description": "Stable step_key values of mandatory direct children only. "
                                      "Leave empty for a leaf. Put local work and checks in criteria. Keys cannot be removed."},
                      step_key={"type": "string", "description": "Open only. Exact child key from the parent's "
                                "required_steps for a mandatory step. Match the parent's revision."},
                      accept_report_id={"type": "string", "description": "Use the assignment list report_id (project-msg-...) "
                                        "only after reviewing a completed result for this revision and generation. "
                                        "Null means no report. Never use an agent-mail ID."},
                      requires_human={"type":"boolean"}, human_approved={"type":"boolean"},
                      replace_generation={"type":"integer"})
_OP_FIELDS = {
    "open": _OPEN | {"title", "goal", "criteria", "constraints", "tracker_ref"},
    "update": _UPDATE | {"assignment_id", "title", "goal", "criteria", "constraints", "status", "stage", "blocker", "unblock"},
    "close": _DECIDE | {"assignment_id", "outcome", "stage"},
    "list": {"include_closed"},
}


def dispatch(agent: Any, args: dict[str, Any]) -> str:
    if not owns_main(agent) and not (getattr(agent, "_assignment_claim", None) and getattr(agent, "_delegate_depth", 0)):
        return tool_error("Assignments are available only in the owning main conversation")
    op = args.get("op")
    if "delegate_task" not in getattr(agent, "valid_tool_names", ()):
        return tool_error("Assignment management requires delegate_task")
    if not isinstance(op, str) or op not in _OP_HANDLERS:
        return tool_error("Invalid assignment operation; expected open, update, close, or list")
    extra = args.keys() - (_OP_FIELDS[op] | {"action", "op"})
    if extra:
        return tool_error(f"Unexpected fields for assignment {op}: {', '.join(sorted(extra))}")
    try:
        if "resources" in args and not isinstance(args["resources"], list):
            raise ValueError("resources must be an array")
        for key in ("parent_assignment_id", "step_key", "revision", "accept_report_id", "reason", "evidence", "result"):
            if key in args:
                _text(args, key, required=True)
        for key in ("requires_human", "human_approved"):
            if key in args and type(args[key]) is not bool:
                raise ValueError(f"{key} must be boolean")
        with AssignmentStore(agent) as store:
            return json.dumps(_OP_HANDLERS[op](agent, store, args), ensure_ascii=False)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        return tool_error(str(exc))


def native_schema(agent: Any, tool_defs=None, *, enabled_toolsets=None, disabled_toolsets=None):
    """Attach assignment fields onto delegate_task and cronjob_manage for the owning main agent."""
    tool_defs = agent.tools if tool_defs is None else tool_defs
    names = {tool["function"]["name"] for tool in tool_defs}
    if "delegate_task" not in names or not (owns_main(agent) or getattr(agent, "_assignment_claim", None)):
        return tool_defs
    if "cronjob_manage" not in names and owns_main(agent):
        from model_tools import get_tool_definitions

        available = get_tool_definitions(
            enabled_toolsets=enabled_toolsets if enabled_toolsets is not None else agent.enabled_toolsets,
            disabled_toolsets=disabled_toolsets if disabled_toolsets is not None else agent.disabled_toolsets,
            quiet_mode=True,
            skip_tool_search_assembly=True,
        )
        tool_defs = [*tool_defs, *(tool for tool in available if tool["function"]["name"] == "cronjob_manage")]

    result = []
    for tool in tool_defs:
        fn = tool["function"]
        if fn["name"] == "delegate_task":
            params = fn["parameters"]
            props = {**params["properties"], **_SCHEMA_FIELDS}
            action = props["action"]
            props["action"] = {
                **action,
                "enum": list(dict.fromkeys([*action["enum"], "assignment"])),
                "description": action["description"]
                + " 'assignment' manages user/tracker assignments (op=open/update/close/list). "
                "Pass assignment_id when spawning or messaging a worker for an assignment.",
            }
            tool = {**tool, "function": {**fn, "parameters": {**params, "properties": props}}}
        elif fn["name"] == "cronjob_manage":
            params = fn["parameters"]
            props = {
                **params["properties"],
                "assignment_id": _SCHEMA_FIELDS["assignment_id"],
                "expires_at": {
                    "type": "string",
                    "description": "Optional ISO-8601 timezone-aware deadline after which the timer stops automatically.",
                },
            }
            tool = {**tool, "function": {**fn, "parameters": {**params, "properties": props}}}
        result.append(tool)
    return result
