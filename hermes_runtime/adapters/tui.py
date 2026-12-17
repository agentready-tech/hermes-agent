"""Hermes TUI wire and attachment translation."""

import time
import uuid
from hermes_runtime.adapters.state import belongs_to_home_lineage
from hermes_runtime.adapters.turns import forward_to_active_turn, mark_internal


def stamp_event(frame):
    if frame.get("method") == "event":
        frame.setdefault("params", {}).setdefault(
            "agentready_event_id", uuid.uuid4().hex
        )


def busy_submit(
    proceed, rid, sid, session, text, transport, queued=False, turn_author=None, display_kind=None
):
    from tui_gateway import server

    if not belongs_to_home_lineage(session.get("session_key")) or queued:
        return proceed(
            rid, sid, session, text, transport, queued=queued, turn_author=turn_author, display_kind=display_kind
        )
    with session["history_lock"]:
        if not session.get("running"):
            return None
        images = list(session.get("attached_images", []))
    content = mark_internal(text) if display_kind or (turn_author or {}).get("is_bot") else text
    if images:
        from agent.image_routing import build_native_content_parts

        content, skipped = build_native_content_parts(content, images)
        if skipped:
            return server._err(
                rid, 4004, "Cannot read attached images: " + ", ".join(skipped)
            )
    try:
        accepted = forward_to_active_turn(content)
    except (OSError, RuntimeError) as error:
        return server._err(rid, 5000, str(error))
    with session["history_lock"]:
        if not accepted and not session.get("running"):
            return None
        session["attached_images"] = [
            path for path in session.get("attached_images", []) if path not in images
        ]
        session["last_active"] = time.time()
        if not accepted:
            # Preserve upstream FIFO envelopes, attachments and authors
            # when no turn owner can accept a steer yet.
            envelope = server._enqueue_prompt(session, content, transport, turn_author=turn_author)
            if envelope is not None:
                server._persist_queued_user_row(session, envelope, display_kind)
    return server._ok(rid, {"status": "steered" if accepted else "queued"})
