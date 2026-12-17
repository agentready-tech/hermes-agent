"""Stop checks for managed receipts, based on the owning operation and durable inbox."""

import logging
import sqlite3
from typing import Any

logger = logging.getLogger(__name__)


def continuation_limit() -> int:
    """Keep the native recheck cap configured by existing profiles."""
    from hermes_cli.config import load_config

    settings = (load_config().get("agent") or {}).get("continuation_guard")
    if not isinstance(settings, dict):
        return 3
    try:
        return max(0, int(settings.get("max_continuations", 3)))
    except (TypeError, ValueError):
        return 3


def can_reassess_turn(agent: Any, *, assigned: bool = False) -> bool:
    from agent.delegation_context import is_delegated_child_process_context
    from agent.estop import is_engaged
    from hermes_cli.goals import load_goal

    if (
        getattr(agent, "_interrupt_requested", False)
        or (not assigned and getattr(agent, "side_agent", False))
        or getattr(agent, "_persist_disabled", False)
        or getattr(agent, "_run_budget_wrapup_injected", False)
        or getattr(agent, "_tool_guardrail_halt_decision", None)
        or getattr(agent, "platform", "") == "cron"
        or (not assigned and (getattr(agent, "platform", "") == "subagent" or is_delegated_child_process_context()))
        or is_engaged()
    ):
        return False
    budget = getattr(agent, "iteration_budget", None)
    if budget is not None and budget.remaining <= 0:
        return False
    sid = getattr(agent, "session_id", None)
    goal = load_goal(sid) if sid else None
    # An active goal already has its own reviewer; a paused goal must stay paused.
    return goal is None or goal.status not in {"active", "paused"}


def continuation_evidence(agent):
    """Only native receipts from this turn's latest batch may witness a pending call."""
    if getattr(agent, "_agentready_active_turn", None) is None:
        return []
    receipts = getattr(agent, "_managed_tool_receipts", None) or []
    if not receipts:
        return []
    from hermes_runtime.adapters.hermes import managed_home
    from hermes_runtime.adapters.tool_operations import ToolOperationStore

    store = ToolOperationStore(managed_home())
    evidence = []
    for receipt in receipts:
        identity = receipt.get("operation_id") or receipt.get("waiting_for")
        state = {"state": "not_registered", "return_path": None}
        if identity:
            try:
                state = store.continuation_state(identity, agent.session_id)
            except (OSError, sqlite3.Error):
                logger.warning("Cannot confirm managed tool continuation", exc_info=True)
                state = {"state": "unavailable", "return_path": None}
        evidence.append({"tool": receipt["tool"], "tool_call_id": receipt["tool_call_id"],
            "status": receipt["status"], "reason": receipt.get("reason"),
            "operation_id": identity, **state, "return_guaranteed": bool(state["return_path"])})
    return evidence


def review_tool_continuation(agent) -> tuple[str | None, bool]:
    """Return the internal correction and whether rechecking is exhausted.

    Give each skipped batch one reassessment, bounded by the existing turn limit.
    Leave unresolved receipts in the execution log for reconciliation.
    """
    evidence = continuation_evidence(agent)
    missing = [item for item in evidence if not item["return_guaranteed"]]
    if not missing:
        return None, False
    names = ", ".join(dict.fromkeys(item["tool"] for item in missing))
    if not can_reassess_turn(agent):
        budget = getattr(agent, "iteration_budget", None)
        if budget is not None and budget.remaining <= 0 and not getattr(agent, "_interrupt_requested", False):
            logger.warning("Unconfirmed tool continuation at budget limit (session=%s tools=%s)", agent.session_id, names)
            return None, True
        return None, False
    if (getattr(agent, "_managed_tool_recheck_requested", False)
            or getattr(agent, "_continuation_nudges", 0) >= continuation_limit()):
        logger.warning("Tool continuation remains unresolved (session=%s tools=%s)", agent.session_id, names)
        return None, True
    agent._managed_tool_recheck_requested = True
    logger.info("Native tool continuation recheck required (session=%s tools=%s)", agent.session_id, names)
    return (
        "[Continuation check] Native tool state does not confirm a future return for " + names + ". "
        "A not_started call has not performed its work. Handle the latest user input, then "
        "re-evaluate the skipped work under the current instructions. If it is still required, "
        "perform the next authorized step now. For a busy resource or an uncertain earlier "
        "operation, establish its actual outcome first; do not repeat an unknown external action. "
        "Do not promise a completion notification without a confirmed owning operation and "
        "return path. If blocked or superseded, explain that clearly instead of promising later work.",
        False,
    )
