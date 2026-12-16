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
                if data["stage"]:
                    lines.append(f"Stage: {data['stage']}")
                blocks.append("\n".join(lines))
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.debug("Could not hydrate wake assignment context", exc_info=True)
        return prompt
    if not blocks:
        return prompt
    return prompt + "\n\n" + "\n\n".join(blocks)


def run_turn_segment(agent: Any, proceed, *args, **kwargs):
    """Run one main turn segment with assignment state attached and zero hidden muting."""
    reset_turn_state(agent)
    prompt = args[0] if args else kwargs.get("user_message")
    if isinstance(prompt, str):
        enriched = record_wake_assignments(agent, prompt, kwargs)
        if enriched != prompt:
            kwargs.setdefault("persist_user_message", prompt)
            if args:
                args = (enriched, *args[1:])
            else:
                kwargs["user_message"] = enriched
    result = proceed(*args, **kwargs)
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

    if not owns_main(agent) or not can_reassess_turn(agent):
        return None
    if getattr(agent, "_assignment_nudges", 0) >= 1:
        return None
    touched = sorted(aid for aid in (getattr(agent, "_touched_assignment_ids", None) or ()) if is_assignment_id(aid))
    if not touched:
        return None
    stalled: list[dict[str, Any]] = []
    try:
        with AssignmentStore(agent) as store:
            for aid in touched:
                try:
                    data = store.get(aid)
                except ValueError:
                    continue
                if data["status"] != "active":
                    continue
                act = store.activity(aid)
                if not act["running_workers"] and not act["active_timers"]:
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
    items = ", ".join(f"{item['assignment_id']} ({item['title']})" for item in stalled)
    return (
        f"[Assignment check] Active assignment(s) have no running subagent and no scheduled timer: {items}. "
        "Continue with the next step, delegate to a subagent with assignment_id, schedule a follow-up timer "
        "with cronjob_manage(assignment_id=...), update status to waiting/blocked, or close with "
        "delegate_task(action='assignment', op='close', assignment_id=...)."
    )
