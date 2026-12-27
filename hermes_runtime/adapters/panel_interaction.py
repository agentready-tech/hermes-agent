"""Turn-bound messages for a managed Panel admission. No secrets or HTML in model history."""

from gateway.session_sudo_prompt import ask_viewer_result
from hermes_runtime.sessions import HOME_SESSION_ID


def active(turn) -> bool:
    from gateway.run_turn_progress import local_viewer_turn

    owner = turn._approval_owner
    agent = (getattr(turn._ctx, "agent_holder", None) or [None])[0] if owner else None
    return bool(
        owner
        and owner[1] == HOME_SESSION_ID
        and not getattr(agent, "_interrupt_requested", False)
        and local_viewer_turn(turn)
        and turn._ctx._run_still_current()
    )


def request(turn, params: dict, timeout: int) -> dict:
    if not active(turn):
        return {}
    authority, session_id, _ = turn._approval_owner
    events = authority.sessions[session_id].event_stream
    result = ask_viewer_result(
        events,
        session_id,
        "clarify",
        {"questions": [{"qid": "q0", "question": "", **params}]},
        cancelled=lambda: not active(turn),
        timeout=timeout,
    )
    if (
        not active(turn)
        or not isinstance(result, dict)
        or result.get("outcome") != "submitted"
    ):
        return {}
    answers = result.get("answers")
    return answers if isinstance(answers, dict) else {}


def frontend(turn, action: dict) -> dict:
    sid = action.get("surface_id")
    if sid and sid not in turn._work_cards:
        return {"outcome": "unknown_surface"}
    answer = request(turn, {"frontend": action}, 8)
    return {
        "outcome": "applied" if answer.get("q0") == "applied" else "unavailable",
        "action": action["name"],
    }


class Preview:
    """One bounded decoder per provider attempt. No raw arguments or actions on the display channel."""

    def __init__(self, emit):
        self.emit = emit
        self.slots = {}
        self.last = None
        self.at = 0.0

    def feed(self, key, name, delta):
        import time

        if not isinstance(key, (int, str)):
            return
        if name:
            if name != "clarify":
                self.slots.pop(key, None)
                return
            if len(self.slots) < 6:
                self.slots.setdefault(key, "")
        if key not in self.slots or not isinstance(delta, str) or not delta:
            return
        if len(self.slots[key]) + len(delta) > 16000:
            del self.slots[key]
            return
        self.slots[key] += delta
        now = time.monotonic()
        if now - self.at < 0.075:
            return
        from pydantic_core import from_json
        from hermes_runtime.standalone.surfaces import _block

        try:
            data = from_json(self.slots[key], allow_partial="trailing-strings")
            question = data["questions"][0]
            if "template" in question:
                from hermes_runtime.standalone.card_layout import fixed

                question = fixed(question)
            raw = question.get("blocks", [])
            if not isinstance(raw, list) or "frontend" in question:
                return
            blocks = []
            for block in raw[:6]:
                if not isinstance(block, dict) or block.get("component") not in (
                    "Text",
                    "Table",
                    "Steps",
                    "Metric",
                    "Progress",
                    "BarChart",
                ):
                    continue
                try:
                    clean = _block(block)
                except ValueError:
                    break
                clean.pop("editable", None)
                blocks.append(clean)
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            OverflowError,
        ):
            return
        payload = {"blocks": blocks}
        if isinstance(question.get("surface_id"), str):
            payload["surfaceId"] = question["surface_id"]
        if blocks and payload != self.last:
            self.last, self.at = payload, now
            self.emit("surface.preview", payload)
