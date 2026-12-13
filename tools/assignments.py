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

    def _owned(self, row: Any) -> dict[str, Any]:
        if row is None:
            raise ValueError("Unknown assignment")
        data = _row_to_dict(row)
        if self.resolve(data["parent_session_id"]) != self.resolve(self.parent_id):
            raise ValueError("This assignment belongs to another conversation")
        return data

    def ensure_migrated(self) -> None:
        with _transaction() as conn:
            migrate_legacy_goals(conn)

    def get(self, assignment_id: str) -> dict[str, Any]:
        cid = canonical_assignment_id(assignment_id)
        if not is_assignment_id(cid):
            raise ValueError("Unknown assignment")
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE assignment_id=?", (cid,)).fetchone()
        return self._owned(row)

    def open(self, *, title: str = "", goal: str = "", criteria: str = "",
             constraints: str = "", tracker_ref: str | None = None) -> dict[str, Any]:
        title_clean = title.strip()[:300]
        goal_clean = goal.strip()
        if not title_clean and not goal_clean:
            raise ValueError("Provide title or goal to open an assignment")
        title_clean = title_clean or goal_clean[:300]
        goal_clean = goal_clean or title_clean
        tracker = tracker_ref.strip() if isinstance(tracker_ref, str) and tracker_ref.strip() else None
        lineage = self.lineage()
        marks = ",".join("?" for _ in lineage)
        now = time.time()
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            if tracker is not None:
                existing = conn.execute(
                    f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE parent_session_id IN ({marks}) "
                    "AND tracker_ref=? AND status NOT IN ('done', 'cancelled') LIMIT 1",
                    (*lineage, tracker),
                ).fetchone()
                if existing is not None:
                    return _row_to_dict(existing)
            aid = "asgn-" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO assignments(assignment_id,parent_session_id,title,goal,criteria,constraints,"
                "tracker_ref,status,stage,blocker,unblock,created_at,updated_at,closed_at) "
                "VALUES (?,?,?,?,?,?,?,'active','','','',?,?,NULL)",
                (aid, self.parent_id, title_clean, goal_clean, criteria.strip(), constraints.strip(), tracker, now, now),
            )
            row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE assignment_id=?", (aid,)).fetchone()
        return _row_to_dict(row)

    def list(self, *, include_closed: bool = False, limit: int = 30) -> list[dict[str, Any]]:
        lineage = self.lineage()
        marks = ",".join("?" for _ in lineage)
        where_closed = "" if include_closed else " AND status NOT IN ('done', 'cancelled')"
        with _transaction() as conn:
            migrate_legacy_goals(conn)
            rows = conn.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE parent_session_id IN ({marks}){where_closed} "
                "ORDER BY CASE WHEN status IN ('done','cancelled') THEN 1 ELSE 0 END, updated_at DESC LIMIT ?",
                (*lineage, limit),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def update(self, assignment_id: str, **fields: Any) -> dict[str, Any]:
        current = self.get(assignment_id)
        cid = current["assignment_id"]
        status = fields.get("status")
        if status is not None:
            if status in TERMINAL_STATUSES:
                return self.close(cid, outcome=status, stage=fields.get("stage"))
            if status not in OPEN_STATUSES:
                raise ValueError(f"Invalid assignment status: {status}")
        if current["status"] in TERMINAL_STATUSES:
            raise ValueError("Assignment is already closed")
        updates: dict[str, Any] = {}
        for key in ("title", "goal", "criteria", "constraints", "stage", "blocker", "unblock"):
            if key in fields and fields[key] is not None:
                updates[key] = str(fields[key]).strip()
        if status is not None:
            updates["status"] = status
            if status in {"active", "waiting"}:
                updates.setdefault("blocker", "")
                updates.setdefault("unblock", "")
        if not updates:
            return current
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in updates)
        with _transaction() as conn:
            conn.execute(f"UPDATE assignments SET {cols} WHERE assignment_id=?", (*updates.values(), cid))
            if status in {"blocked", "paused"}:
                from tools.delegate_project_store import retire_mail_wakes

                retire_mail_wakes(conn, assignment_id=cid)
            row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE assignment_id=?", (cid,)).fetchone()
        updated = _row_to_dict(row)
        if status == "paused" and current["status"] != "paused":
            self._sync_cron_pause(cid, True)
        elif current["status"] in {"paused", "blocked"} and status in {"active", "waiting"}:
            self._sync_cron_pause(cid, False)
        return updated

    def close(self, assignment_id: str, *, outcome: str = "done", stage: str | None = None) -> dict[str, Any]:
        if outcome not in TERMINAL_STATUSES:
            raise ValueError("Close outcome must be 'done' or 'cancelled'")
        current = self.get(assignment_id)
        cid = current["assignment_id"]
        now = time.time()
        stage_val = stage.strip() if isinstance(stage, str) else current["stage"]
        with _transaction() as conn:
            conn.execute(
                "UPDATE assignments SET status=?, stage=?, blocker='', unblock='', updated_at=?, closed_at=COALESCE(closed_at, ?) "
                "WHERE assignment_id=?",
                (outcome, stage_val, now, now, cid),
            )
            from tools.delegate_project_store import cancel_assignment_inputs

            cancel_assignment_inputs(conn, cid)
            msg_rows = conn.execute(
                "SELECT message_id FROM delegated_project_messages WHERE assignment_id=? AND state NOT IN ('pending', 'running')",
                (cid,),
            ).fetchall()
            done_ids = [r[0] for r in msg_rows if r and r[0]]
            if done_ids and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='async_delegations'"
            ).fetchone():
                placeholders = ",".join("?" for _ in done_ids)
                conn.execute(
                    f"""UPDATE async_delegations
                           SET delivery_state='suppressed', updated_at=?, delivery_claim=NULL
                         WHERE delegation_id IN ({placeholders})
                           AND state NOT IN ('running', 'finalizing')
                           AND delivery_state IN ('pending', 'delivered')""",
                    (now, *done_ids),
                )
            row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM assignments WHERE assignment_id=?", (cid,)).fetchone()
        self._remove_cron_jobs(cid)
        return _row_to_dict(row)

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
            running = bool(conn.execute(
                "SELECT 1 FROM delegated_project_messages m JOIN delegated_projects p USING(subagent_id) "
                "WHERE m.assignment_id=? AND m.state IN ('pending', 'running') AND p.paused=0 AND p.archived=0 LIMIT 1",
                (cid,),
            ).fetchone())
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
    prev_status = store.get(aid)["status"]
    saved = store.update(aid, **fields)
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
    saved = store.close(aid, outcome=outcome, stage=stage)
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
_OP_FIELDS = {
    "open": {"title", "goal", "criteria", "constraints", "tracker_ref"},
    "update": {"assignment_id", "title", "goal", "criteria", "constraints", "status", "stage", "blocker", "unblock"},
    "close": {"assignment_id", "outcome", "stage"},
    "list": {"include_closed"},
}


def dispatch(agent: Any, args: dict[str, Any]) -> str:
    if not owns_main(agent):
        return tool_error("Assignments are available only in the owning main conversation")
    op = args.get("op")
    if not isinstance(op, str) or op not in _OP_HANDLERS:
        return tool_error("Invalid assignment operation; expected open, update, close, or list")
    extra = args.keys() - (_OP_FIELDS[op] | {"action", "op"})
    if extra:
        return tool_error(f"Unexpected fields for assignment {op}: {', '.join(sorted(extra))}")
    try:
        with AssignmentStore(agent) as store:
            return json.dumps(_OP_HANDLERS[op](agent, store, args), ensure_ascii=False)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        return tool_error(str(exc))


def native_schema(agent: Any, tool_defs=None, *, enabled_toolsets=None, disabled_toolsets=None):
    """Attach assignment fields onto delegate_task and cronjob_manage for the owning main agent."""
    tool_defs = agent.tools if tool_defs is None else tool_defs
    names = {tool["function"]["name"] for tool in tool_defs}
    if "delegate_task" not in names or not owns_main(agent):
        return tool_defs
    if "cronjob_manage" not in names:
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
