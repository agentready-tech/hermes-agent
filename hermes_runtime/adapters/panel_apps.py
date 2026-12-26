"""Approved MCP UI resources. Only the active viewer receives the app, never the model."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

CATALOG = Path("/etc/agentsee/mcp-apps.json")
MIME = "text/html;profile=mcp-app"
_turn = ContextVar("agentsee_mcp_app_turn", default=None)


def rules(server) -> list[dict]:
    from hermes_runtime.adapters.hermes import enabled

    if not enabled() or not CATALOG.is_file():
        return []
    endpoint = server._config.get("url")
    if (
        server._config.get("command")
        or not isinstance(endpoint, str)
        or not endpoint.startswith("https://")
    ):
        return []
    try:
        config = json.loads(CATALOG.read_text())
        apps = config["apps"]
        if not isinstance(apps, list) or len({r["id"] for r in apps}) != len(apps):
            return []
        return [
            r
            for r in apps
            if r["server"] == server.name
            and r["endpoint"] == endpoint
            and re.fullmatch(r"[a-z0-9-]{1,48}", r["id"])
            and isinstance(r["uri"], str)
            and r["uri"].startswith("ui://")
            and isinstance(r["tool"], str)
            and isinstance(r["calls"], list)
            and all(isinstance(v, str) for v in r["calls"])
        ]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def visible(tool, audience: str) -> bool:
    meta = getattr(tool, "meta", None)
    if not isinstance(meta, dict) or "ui" not in meta:
        return True
    ui = meta["ui"]
    if not isinstance(ui, dict):
        return False
    visibility = ui.get("visibility", ["model", "app"])
    return isinstance(visibility, list) and audience in visibility


@contextmanager
def viewer_scope(turn):
    from hermes_runtime.adapters.panel_interaction import active

    token = _turn.set(turn if active(turn) else None)
    try:
        yield
    finally:
        _turn.reset(token)


def match(server, name: str):
    from hermes_runtime.adapters.panel_interaction import active

    turn = _turn.get()
    if turn is None or not active(turn):
        return None
    catalog = rules(server)
    if not catalog:
        return None
    for tool in server._tools:
        if tool.name != name:
            continue
        meta = getattr(tool, "meta", None)
        ui = meta.get("ui") if isinstance(meta, dict) else None
        if not isinstance(ui, dict):
            return None
        for rule in catalog:
            if rule["tool"] == name and ui.get("resourceUri") == rule["uri"]:
                return rule
    return None


def view_result(result) -> dict:
    wire = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    return {
        key: wire[key]
        for key in ("content", "structuredContent", "_meta", "isError")
        if key in wire
    }


def resource(server, session, rule: dict) -> str:
    from tools.mcp_tool_loop import _run_on_mcp_loop

    async def read():
        async with server._rpc_lock:
            if server.session is not session:
                raise ValueError("MCP session changed")
            return await session.read_resource(rule["uri"])

    response = _run_on_mcp_loop(read, timeout=15)
    (part,) = response.contents
    if (
        str(part.uri) != rule["uri"]
        or part.mime_type != MIME
        or not isinstance(part.text, str)
        or not 1 <= len(part.text.encode()) <= 2_000_000
    ):
        raise ValueError("Invalid MCP UI resource")
    return part.text


def approved_tools(server, rule: dict) -> list[dict]:
    from tools.mcp_tool_registration import _make_tool_filter

    allowed = _make_tool_filter(server.name, server._config)
    return [
        {
            "name": t.name,
            "inputSchema": t.input_schema,
            "description": t.description or "",
        }
        for t in server._tools
        if t.name in rule["calls"] and allowed(t.name) and visible(t, "app")
    ]


def interact(server, rule, args, result, text):
    """A series of single-use viewer replies. Tools stay on the original authorized server."""
    turn = _turn.get()
    session = server.session
    app = {
        "instance": uuid4().hex,
        "id": rule["id"],
        "uri": rule["uri"],
        "server": server.name,
        "tool": rule["tool"],
        "endpoint": rule["endpoint"],
        "arguments": args,
        "result": view_result(result),
        "html": resource(server, session, rule),
        "tools": approved_tools(server, rule),
    }
    if len(json.dumps(app, ensure_ascii=False).encode()) > 2_500_000:
        raise ValueError("MCP UI payload exceeds 2.5 MB")
    try:
        return _converse(turn, app, rule, server, session, text)
    finally:
        turn._publish_execution("surface.app.closed", {"instance": app["instance"]})


def _converse(turn, app, rule, server, session, text):
    from hermes_runtime.adapters.panel_interaction import request
    from tools.mcp_tool_handlers import _make_tool_handler

    for _ in range(24):
        reply = request(turn, {"mcpApp": app}, 300).get("q0")
        if not reply or reply == "close":
            return text
        if not isinstance(reply, str) or len(reply) > 8000:
            raise ValueError("Invalid app reply")
        action = json.loads(reply)
        if not isinstance(action, dict) or action.get("instance") != app["instance"]:
            raise ValueError("Stale app reply")
        if action.get("type") == "context":
            return json.dumps(
                {
                    "toolResult": json.loads(text),
                    "userSubmittedAppData": action["data"],
                },
                ensure_ascii=False,
            )
        name, params = action.get("name"), action.get("arguments")
        if (
            action.get("type") != "call"
            or action.get("approved") is not True
            or not isinstance(params, dict)
            or server.session is not session
            or rule not in rules(server)
            or name not in {t["name"] for t in approved_tools(server, rule)}
        ):
            raise ValueError("Unapproved MCP app call")
        captured = []
        handler = _make_tool_handler(
            server.name,
            name,
            server.tool_timeout,
            app_session=session,
            app_results=captured,
        )
        handler(params)
        if not captured:
            raise ValueError("MCP tool unavailable")
        response = view_result(captured[0])
        if len(json.dumps(response, ensure_ascii=False).encode()) > 128000:
            raise ValueError("MCP response too large")
        app["reply"] = {"id": action["id"], "result": response}
    raise ValueError("MCP app interaction limit reached")
