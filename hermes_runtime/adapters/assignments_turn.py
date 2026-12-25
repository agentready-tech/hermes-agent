"""Turn context injection and deterministic stop-gate check for Assignments."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from typing import Any

from tools.assignments import OPEN_STATUSES, AssignmentStore, is_assignment_id, owns_main

logger = logging.getLogger(__name__)

_PROJECT_MSG_RE = re.compile(r"\bproject-msg-[a-f0-9]{32}\b")


def reset_turn_state(agent: Any) -> None:
    agent._touched_assignment_ids = set()
    agent._assignment_nudges = 0
    agent._assignment_reply = None


def touch_assignment(agent: Any, assignment_id: str | None) -> None:
    if not is_assignment_id(assignment_id):
        return
    touched = getattr(agent, "_touched_assignment_ids", None)
    if not isinstance(touched, set):
        touched = set()
        agent._touched_assignment_ids = touched
    touched.add(assignment_id)


def _event_assignment_ids(prompt: str) -> list[str]:
    found: list[str] = []
    marker = "[AgentReady event]\n"
    pos = 0
    while True:
        idx = prompt.find(marker, pos)
        if idx == -1:
            break
        start = idx + len(marker)
        end = prompt.find("\n", start)
        raw = prompt[start:] if end == -1 else prompt[start:end]
        pos = start if end == -1 else end + 1
        try:
            header = json.loads(raw)
        except ValueError:
            continue
        if isinstance(header, dict):
            meta = header.get("metadata")
            if isinstance(meta, dict) and is_assignment_id(meta.get("assignment_id")):
                found.append(meta["assignment_id"])
    return found


def _wake_assignment_ids(agent: Any, prompt: str, kwargs: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    meta = kwargs.get("persist_user_display_metadata")
    if isinstance(meta, dict) and is_assignment_id(meta.get("assignment_id")):
        ids.append(meta["assignment_id"])
    ids.extend(_event_assignment_ids(prompt))
    msg_ids = list(dict.fromkeys(_PROJECT_MSG_RE.findall(prompt)))
    if msg_ids:
        db = getattr(agent, "_session_db", None)
        if db is not None:
            marks = ",".join("?" for _ in msg_ids)
            try:
                rows = db._read_all(
                    f"SELECT DISTINCT assignment_id FROM delegated_project_messages "
                    f"WHERE message_id IN ({marks}) AND assignment_id IS NOT NULL",
                    tuple(msg_ids),
                )
                for (aid,) in rows:
                    if is_assignment_id(aid):
                        ids.append(aid)
            except sqlite3.Error:
                logger.debug("Could not resolve assignment_id from project messages", exc_info=True)
    return list(dict.fromkeys(ids))


def record_wake_assignments(agent: Any, prompt: str, kwargs: dict[str, Any]) -> str:
    """Record woken assignments and append a concise state header for the model."""
    if not owns_main(agent) or not isinstance(prompt, str):
        return prompt
    ids = _wake_assignment_ids(agent, prompt, kwargs)
    if not ids:
        return prompt
    blocks: list[str] = []
    try:
        with AssignmentStore(agent) as store:
            for aid in ids:
                try:
                    data = store.get(aid)
                except ValueError:
                    continue
                if data["status"] not in OPEN_STATUSES:
                    continue
                touch_assignment(agent, data["assignment_id"])
                lines = [
                    f"[Assignment {data['assignment_id']} | status={data['status']} | title={data['title']}]",
                    f"Goal: {data['goal']}",
                ]
                if data["criteria"]:
                    lines.append(f"Criteria: {data['criteria']}")
                lines.append(f"step_key={data['step_key']!r}, revision={data['revision']!r}, generation={data['generation']}, "
                             f"missing_steps={data['missing_steps']}, open_children={data['open_children']}, "
                             f"report_id={data['report_id'] or 'null'}, accepted_id={data['accepted_id'] or 'null'}")
                if data.get("pending_reason"):
                    lines.append(data["message"])
                if "dependency_state" in data:
                    lines.append(f"Dependencies: {data['dependency_state']}, held={data['dependency_held']}, inputs={data['depends_on']}, "
                                 f"waiting={data['waiting_for']}, message={data['dependency_message_id']}, "
                                 f"reports={data['dependency_reports']}, issue={data['dependency_issue']}")
                if data["blocker"]:
                    lines.append(f"Blocked: {data['blocker']}. Next: {data['unblock']}")
                if data["stage"]:
                    lines.append(f"Stage: {data['stage']}")
                blocks.append("\n".join(lines))
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.debug("Could not hydrate wake assignment context", exc_info=True)
        return prompt
    if not blocks:
        return prompt
    return prompt + "\n\n" + "\n\n".join(blocks)


def run_turn_segment(agent: Any, proceed, *args, inbox_records=None, **kwargs):
    """Run one main turn segment with assignment state attached and zero hidden muting."""
    from hermes_runtime.adapters.turns import _human_followup, _input_text, allows_human_input, internal_prompt

    reset_turn_state(agent)
    prompt = args[0] if args else kwargs.get("user_message")
    text = _input_text(prompt)
    # Inspect continuation records before concatenation. An internal wake can precede a user input.
    human_input = (any(_human_followup(content) for _, content in inbox_records)
                   if inbox_records is not None else
                   isinstance(text, str) and text and not internal_prompt(text))
    agent._assignment_human = bool(human_input and allows_human_input(kwargs))
    if isinstance(prompt, str):
        enriched = record_wake_assignments(agent, prompt, kwargs)
        if enriched != prompt:
            kwargs.setdefault("persist_user_message", prompt)
            if args:
                args = (enriched, *args[1:])
            else:
                kwargs["user_message"] = enriched
    try:
        result = proceed(*args, **kwargs)
    finally:
        agent._assignment_human = False
    if result.get("completed") and not result.get("interrupted") and agent._assignment_nudges:
        _account_main(agent, kwargs.get("persist_user_platform_id"), result)
    # The gate already persisted the answer. Only change what the gateway delivers,
    # so the transcript keeps one copy and the normal stream deduplication applies.
    reply = agent._assignment_reply
    if reply and result.get("completed") and not result.get("interrupted"):
        from gateway.response_filters import is_intentional_silence_agent_result

        if is_intentional_silence_agent_result(result, result.get("final_response")):
            result["final_response"] = reply
    return result


def review_open_assignments(agent: Any, final_response: Any = None) -> str | None:
    """Deterministic stop check: nudge once if an active assignment has no worker or timer."""
    from agent.tool_continuation import can_reassess_turn

    from tools.assignments import active_input, assignment, finish_state, _transaction

    assigned = bool(getattr(agent, "_assignment_claim", None))
    if not (assigned or owns_main(agent)) or not can_reassess_turn(agent, assigned=assigned):
        return None
    if getattr(agent, "_assignment_nudges", 0) >= 1:
        return None
    touched = sorted(aid for aid in (getattr(agent, "_touched_assignment_ids", None) or ()) if is_assignment_id(aid))
    if assigned:
        with _transaction() as conn:
            active = active_input(conn, agent)
        if not active:
            return None
        touched = [active]
    if not touched:
        return None
    turn = getattr(agent, "_agentready_active_turn", None)
    current = agent._delegation_id if assigned else None
    stalled: list[dict[str, Any]] = []
    try:
        with AssignmentStore(agent) as store:
            for aid in touched:
                try:
                    data = store.get(aid)
                except ValueError:
                    continue
                with _transaction() as conn:
                    if finish_state(conn, assignment(conn, aid), current, turn=turn) == "work":
                        stalled.append(data)
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.debug("Assignment stop-gate check skipped", exc_info=True)
        return None
    if not stalled:
        return None
    from gateway.response_filters import is_intentional_silence_response

    if (isinstance(final_response, str) and final_response.strip()
            and not getattr(agent, "_mute_notification_reply", False)
            and not is_intentional_silence_response(final_response)):
        agent._assignment_reply = final_response
    agent._assignment_nudges = getattr(agent, "_assignment_nudges", 0) + 1
    agent._assignment_stalled = [item["assignment_id"] for item in stalled]
    items = ", ".join(f"{item['assignment_id']} ({item['title']}), step_key={item['step_key']!r}, "
                      f"revision={item['revision']!r}, missing_steps={item['missing_steps']}, "
                      f"open_children={item['open_children']}, report_id={item['report_id'] or 'null'}"
                      for item in stalled)
    if any(item["missing_steps"] for item in stalled):
        items += (". Only done children with matching step_key and revision satisfy missing_steps. "
                  "If local criteria were recorded as child keys, flag the planning error instead of inventing child work")
    if assigned:
        return (f"[Assignment check] {items}. Review your children's reports or explain the blocker. "
                "Submit your own result in the final reply. Your parent handles acceptance and closure.")
    return (
        f"[Assignment check] Active assignment(s) have no running subagent and no scheduled timer: {items}. "
        "Continue with the next step, delegate to a subagent with assignment_id, schedule a follow-up timer "
        "with cronjob_manage(assignment_id=...), update status to waiting/blocked, or close with "
        "delegate_task(action='assignment', op='close', assignment_id=...)."
    )


def _account_main(agent, input_id, result):
    from hermes_runtime.events import event_prompt
    from tools.assignments import _transaction, account_attempt, assignment, finish_state

    if not owns_main(agent) or getattr(agent, "_tool_guardrail_halt_decision", None):
        return
    with AssignmentStore(agent) as store:
        lineage = store.lineage()
        marks = ",".join("?" for _ in lineage)
        with _transaction() as conn:
            row = conn.execute(f"SELECT MIN(id) FROM messages WHERE session_id IN ({marks}) AND role='user' "
                               "AND platform_message_id=?", (*lineage, input_id)).fetchone()
            if not row[0]:
                return
            turn = getattr(agent, "_agentready_active_turn", None)
            # Do not let the first continuation mask other stalls from this same attempt.
            continuations = []
            for aid in getattr(agent, "_assignment_stalled", ()):
                data = assignment(conn, aid)
                if data["last_input"] >= row[0] or data["executor_id"] or finish_state(conn, data, turn=turn) != "work":
                    continue
                escalation = account_attempt(conn, aid, position=row[0])
                if escalation:
                    result["final_response"] = escalation
                elif assignment(conn, aid)["status"] != "blocked":
                    continuations.append(aid)
            for aid in continuations:
                key = f"continue:{aid}:{row[0]}"
                content = event_prompt("Continue unfinished assignment", "assignment", key, {"assignment_id": aid})
                conn.execute("""INSERT OR IGNORE INTO agentready_inbox
                    (message_id,event_key,content,accepted_at,accepted_after_row_id)
                    SELECT ?,?,?,strftime('%s','now'),MAX(id) FROM messages""",
                    (key, json.dumps(["assignment", key]), json.dumps(content)))
