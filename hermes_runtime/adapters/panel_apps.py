"""Approved MCP UI resources. Only the active viewer receives the app, never the model."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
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
    """Publish only to live viewers. Never retain the turn or wait for the UI."""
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
    authority, sid, _ = turn._approval_owner
    live = authority.sessions[sid]
    events = live.event_stream
    with events.lock:
        if not events.fanout.transports():
            raise ValueError("No active viewer")
        if len(live.panel_apps) >= 8:
            oldest = next(
                (key for key, entry in live.panel_apps.items() if not entry.task), None
            )
            if oldest is None:
                raise ValueError("Too many active apps")
            del live.panel_apps[oldest]
            events.fanout.write(
                _event(
                    sid, event_type="surface.app.closed", payload={"instance": oldest}
                )
            )
        live.panel_apps[app["instance"]] = _App(server, session, rule)
        events.fanout.write(
            _event(sid, event_type="surface.app.open", payload={"app": app})
        )
    return text


def _event(sid, *, event_type, payload):
    from tui_gateway.contracts.registry import check_payload

    check_payload(event_type, payload)
    return {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {
            "type": event_type,
            "session_id": sid,
            "payload": payload,
        },
    }


@dataclass
class _App:
    server: object
    session: object
    rule: dict
    task: asyncio.Task | None = None

    def call(self, name, arguments):
        from tools.mcp_tool_handlers import _make_tool_handler

        server = self.server
        if (
            server.session is not self.session
            or self.rule not in rules(server)
            or name not in {t["name"] for t in approved_tools(server, self.rule)}
        ):
            raise ValueError("Unapproved MCP app call")
        captured = []
        handler = _make_tool_handler(
            server.name,
            name,
            server.tool_timeout,
            app_session=self.session,
            app_results=captured,
        )
        handler(arguments)
        if not captured:
            raise ValueError("MCP tool unavailable")
        response = view_result(captured[0])
        if len(json.dumps(response, ensure_ascii=False).encode()) > 128000:
            raise ValueError("MCP response too large")
        return response


async def rpc(connection, ref, params):
    """The gateway reads its socket serially. A slow app must not queue chat behind it."""
    from hermes_runtime.adapters.main_history import require_history_owner
    from hermes_state_runtime import RuntimeStoreError

    require_history_owner(connection, ref)
    sid = ref.session_id
    if (
        sid not in connection.subscriptions
        or "session:respond" not in connection.actor.capabilities
    ):
        raise RuntimeStoreError("permission_denied")
    connection.authority.authorize(connection.actor, ref, "session:respond")
    instance, token = params.get("instance"), params.get("token")
    name, arguments = params.get("name"), params.get("arguments")
    if (
        set(params)
        != {"session_id", "instance", "token", "name", "arguments", "approved"}
        or params["approved"] is not True
        or not isinstance(arguments, dict)
        or not isinstance(name, str)
        or not name
        or len(name) > 256
        or not all(
            isinstance(v, str) and re.fullmatch("[a-f0-9]{32}", v)
            for v in (instance, token)
        )
        or len(json.dumps(arguments, ensure_ascii=False).encode()) > 128000
    ):
        raise RuntimeStoreError("invalid_params")
    live = connection.authority.sessions[sid]

    async def execute():
        payload = {"instance": instance, "token": token}
        try:
            payload["result"] = await asyncio.to_thread(app.call, name, arguments)
        except Exception:
            payload["failed"] = True
        finally:
            app.task = None
        if (
            sid in connection.subscriptions
            and connection.authority.sessions.get(sid) is live
        ):
            connection.transport.write(
                _event(sid, event_type="surface.app.result", payload=payload)
            )

    with live.event_stream.lock:
        app = live.panel_apps.get(instance)
        if app is None or app.task is not None:
            raise RuntimeStoreError("invalid_params")
        app.task = asyncio.create_task(execute())
    return {"accepted": True}
