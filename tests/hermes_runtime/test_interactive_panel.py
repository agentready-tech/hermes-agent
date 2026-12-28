import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hermes_runtime.adapters import hermes, panel_apps, panel_interaction
from hermes_runtime.standalone.surfaces import decision
from tools.clarify_tool import clarify_tool


def test_template_layout_and_one_pass_recovery(monkeypatch):
    monkeypatch.setattr(hermes, "enabled", lambda: True)

    def display(items):
        return {"outcome": "displayed"}

    for kind, data, expected in [
        (
            "summary",
            dict(title="Total", value="500", note="3 items"),
            ["Metric", "Text"],
        ),
        (
            "comparison",
            dict(title="Supplier", unit="EUR", labels=["A", "B"], values=[1, 2]),
            ["Table", "BarChart"],
        ),
        (
            "checklist",
            dict(title="Plan", steps=["One", "Two"], completed=1),
            ["Progress", "Steps"],
        ),
    ]:
        out = json.loads(
            clarify_tool([dict(template=kind, display_only=True, data=data)], display)
        )
        blocks = out["responses"][0]["surface"][1]["updateComponents"]["components"][1:]
        assert [b["component"] for b in blocks] == expected
    item = dict(
        display_only=True,
        blocks=[
            dict(component="Table", title="Prices", columns=["A"], rows=[[22]]),
            dict(component="Metric", title="Price", value=22),
        ],
        layout=[dict(component="Tabs", items=[1, 0], labels=["Price", "List"])],
    )
    result = decision(item)[1]["updateComponents"]
    assert result["repaired"] and result["components"][1]["rows"] == [["22"]]
    assert result["components"][0]["layout"][0]["children"] == ["b1", "b0"]
    for indices in [[0, 0], [1], [1, -1], [1, True]]:
        with pytest.raises(ValueError):
            decision(dict(item, layout=[dict(component="Grid", items=indices)]))
    item["blocks"][0]["rows"] = [[22, 33]]
    with pytest.raises(ValueError):
        decision(item)


def test_preview_is_incremental_read_only_and_bounded():
    events = []
    preview = panel_interaction.Preview(lambda kind, payload: events.append(payload))
    preview.feed(
        0,
        "terminal",
        '{"questions":[{"blocks":[{"component":"Text","text":"secret"}]}]}',
    )
    preview.feed(
        1,
        "clarify",
        '{"questions":[{"question":"private","blocks":[{"component":"Metric","title":"A","value":"1"},',
    )
    assert events == [{"blocks": [{"component": "Metric", "title": "A", "value": "1"}]}]
    preview.at = 0
    preview.feed(
        1,
        None,
        '{"component":"Text","text":"B"},{"component":"McpApp","html":"private"}]}]}',
    )
    assert len(events[-1]["blocks"]) == 2 and "private" not in json.dumps(events)
    preview.feed(1, None, "X" * 17000)
    assert not preview.slots


def test_frontend_has_no_general_click_or_navigation(monkeypatch):
    monkeypatch.setattr(hermes, "enabled", lambda: True)
    turn = SimpleNamespace(_work_cards={"a" * 32: (1, {})})
    monkeypatch.setattr(panel_interaction, "request", lambda *args: {"q0": "applied"})

    def run(action):
        return json.loads(
            clarify_tool(
                [{"frontend": action}],
                lambda q: panel_interaction.frontend(turn, q[0]["frontend"]),
            )
        )

    assert run({"name": "show_work"})["outcome"] == "applied"
    assert "error" in run({"name": "click", "selector": "button"})
    assert "error" in run({"name": "focus_card", "surface_id": "b" * 32})
    assert (
        run(
            dict(
                name="sort_table",
                column=0,
                block=1,
                direction="asc",
                surface_id="a" * 32,
            )
        )["outcome"]
        == "applied"
    )


def test_approved_mcp_resource_and_single_use_callback(monkeypatch, tmp_path):
    from mcp.types import CallToolResult, TextResourceContents, Tool
    from tools import mcp_tool_handlers as handlers, mcp_tool_loop
    from tools.mcp_tool_transport import MCPServerTransportMixin

    uri = "ui://vendor/catalog"
    policy = tmp_path / "policy.json"
    rule = dict(
        server="catalog",
        id="catalog",
        tool="find",
        endpoint="https://example.org/mcp",
        uri=uri,
        calls=["select"],
    )
    policy.write_text(json.dumps({"apps": [rule]}))
    monkeypatch.setattr(panel_apps, "CATALOG", policy)
    monkeypatch.setattr(hermes, "enabled", lambda: True)

    def tool(name):
        return Tool(
            name=name,
            inputSchema={"type": "object"},
            _meta={"ui": {"resourceUri": uri}},
        )

    result = CallToolResult(content=[], structuredContent={"count": 3})
    read = AsyncMock(
        return_value=SimpleNamespace(
            contents=[
                TextResourceContents(
                    uri=uri, mimeType=panel_apps.MIME, text="<b>App</b>"
                )
            ]
        )
    )
    session = SimpleNamespace(
        read_resource=read, call_tool=AsyncMock(return_value=result)
    )
    server = SimpleNamespace(
        name="catalog",
        _config={"url": rule["endpoint"]},
        session=session,
        _sampling=None,
        _elicitation=None,
        _tools=[tool("find"), tool("select"), tool("drop")],
        _rpc_lock=asyncio.Lock(),
        tool_timeout=10,
    )
    assert MCPServerTransportMixin._session_kwargs(server)["extensions"][
        "io.modelcontextprotocol/ui"
    ]
    monkeypatch.setattr(panel_interaction, "active", lambda turn: True)
    monkeypatch.setattr(
        mcp_tool_loop, "_run_on_mcp_loop", lambda call, timeout: asyncio.run(call())
    )
    monkeypatch.setattr(
        handlers, "_acquire_call_server", lambda *a, **kw: (server, None)
    )
    monkeypatch.setattr(handlers, "_with_sandbox_call", lambda name, fn: fn(None))
    monkeypatch.setattr(
        handlers,
        "_call_tool_racing_stdio_death",
        lambda srv, name, tool, args: srv.session.call_tool(tool, arguments=args),
    )
    frames = []
    live, turn = app_viewer(frames)
    handler = handlers._make_tool_handler("catalog", "find", 10, native_images=True)
    with panel_apps.viewer_scope(turn):
        text = handler({"query": "item"})
        assert "<b>" not in text and "uiError" not in text
        assert session.call_tool.await_count == 1
        assert frames[0]["params"]["type"] == "surface.app.open"
        app = frames[0]["params"]["payload"]["app"]
        assert app["html"] == "<b>App</b>"
        assert [t["name"] for t in app["tools"]] == ["select"]
        assert not panel_apps.match(server, "drop")
    handle = live.panel_apps[app["instance"]]
    assert handle.call("select", {"item": 2})["structuredContent"] == {"count": 3}
    with pytest.raises(ValueError):
        handle.call("drop", {})
    server._config["url"] = "https://other.invalid"
    with pytest.raises(ValueError):
        handle.call("select", {})
    assert session.call_tool.await_count == 2 and read.await_count == 1


def app_viewer(frames):
    from gateway.session_authority import LiveSession
    from hermes_runtime.sessions import HOME_SESSION_ID

    live = LiveSession(source=None, route="test")
    live.event_stream.fanout = SimpleNamespace(
        transports=lambda: [1], write=frames.append
    )
    authority = SimpleNamespace(sessions={HOME_SESSION_ID: live})
    return live, SimpleNamespace(_approval_owner=(authority, HOME_SESSION_ID, 1))


def test_preview_streams_template_as_the_note_arrives():
    events = []
    preview = panel_interaction.Preview(lambda kind, payload: events.append(payload))
    preview.feed(
        0,
        "clarify",
        '{"questions":[{"template":"summary","data":{"title":"Total","value":"5","note":"So',
    )
    assert events[-1]["blocks"][-1]["text"] == "So"
    preview.at = 0
    preview.feed(0, None, ' far"}}]}')
    assert events[-1]["blocks"][-1]["text"] == "So far"


def test_sdk_app_roundtrip(monkeypatch, tmp_path):
    from mcp import ClientSession
    from mcp.client._memory import InMemoryTransport
    from mcp.server.mcpserver import MCPServer
    from mcp.types import CallToolResult
    from tools import (
        mcp_tool_loop,
        mcp_tool_registration,
        mcp_tool_handlers as handlers,
    )

    uri = "ui://vendor/catalog"
    config = dict(
        id="catalog",
        server="store",
        endpoint="https://store.example/mcp",
        tool="browse",
        uri=uri,
        calls=["select", "private"],
    )
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"apps": [config]}))
    monkeypatch.setattr(panel_apps, "CATALOG", policy)
    monkeypatch.setattr(hermes, "enabled", lambda: True)
    from gateway.config import Platform
    from hermes_runtime.sessions import HOME_SESSION_ID

    sdk = MCPServer("store")
    calls = []

    @sdk.resource(uri, mime_type=panel_apps.MIME)
    def catalog() -> str:
        return "<main>Catalog</main>"

    @sdk.tool(meta={"ui": {"resourceUri": uri}})
    def browse() -> CallToolResult:
        return CallToolResult(
            content=[], structuredContent={"count": 2}, _meta={"uiOnly": "hidden"}
        )

    @sdk.tool(meta={"ui": {"visibility": ["app"]}})
    def select(item: str) -> str:
        calls.append(item)
        return "selected"

    @sdk.tool(meta={"ui": {"visibility": ["model"]}})
    def private() -> str:
        raise AssertionError("not for app")

    frames = []
    live, viewer = app_viewer(frames)
    authority = viewer._approval_owner[0]
    agent = SimpleNamespace(_interrupt_requested=False)
    ctx = SimpleNamespace(
        source=SimpleNamespace(platform=Platform.LOCAL),
        _run_still_current=lambda: True,
        agent_holder=[agent],
    )
    turn = SimpleNamespace(
        _approval_owner=(authority, HOME_SESSION_ID, 1),
        _ctx=ctx,
        _publish_execution=lambda *args: True,
    )

    async def exercise():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(mcp_tool_loop, "_running_loop", lambda: loop)
        async with (
            InMemoryTransport(sdk) as streams,
            ClientSession(
                *streams,
                extensions={
                    "io.modelcontextprotocol/ui": {"mimeTypes": [panel_apps.MIME]}
                },
            ) as session,
        ):
            await session.initialize()
            assert "error" in handlers._render_read_resource(
                await session.read_resource(uri), "store"
            )
            tools = (await session.list_tools()).tools
            server = SimpleNamespace(
                name="store",
                _config={"url": config["endpoint"]},
                session=session,
                _tools=tools,
                _rpc_lock=asyncio.Lock(),
                tool_timeout=10,
            )
            monkeypatch.setattr(
                handlers, "_acquire_call_server", lambda *a, **kw: (server, None)
            )
            monkeypatch.setattr(
                handlers, "_with_sandbox_call", lambda name, fn: fn(None)
            )
            candidates = mcp_tool_registration._tool_candidates(
                "store", tools, lambda name: True, 10
            )
            assert len(candidates) == 2
            with panel_apps.viewer_scope(turn):
                handler = next(
                    c.handler for c in candidates if c.registry_name.endswith("browse")
                )
                text = await asyncio.to_thread(handler, {})
                assert (
                    "uiError" not in text
                    and "hidden" not in text
                    and "Catalog" not in text
                )
                assert not calls
                agent._interrupt_requested = True
                assert not panel_interaction.active(turn)
            app = frames[0]["params"]["payload"]["app"]
            assert app["html"] == "<main>Catalog</main>"
            assert app["result"]["_meta"]["uiOnly"] == "hidden"
            assert [t["name"] for t in app["tools"]] == ["select"]
            from hermes_runtime.adapters import main_history
            from hermes_state_runtime import RuntimeStoreError

            monkeypatch.setattr(
                main_history, "require_history_owner", lambda c, r: None
            )
            authority.authorize = lambda *args: None
            replies = []
            conn = SimpleNamespace(
                authority=authority,
                subscriptions={HOME_SESSION_ID: True},
                actor=SimpleNamespace(capabilities={"session:respond"}),
                transport=SimpleNamespace(write=replies.append),
            )
            ref = SimpleNamespace(session_id=HOME_SESSION_ID)
            params = dict(
                session_id=HOME_SESSION_ID,
                instance=app["instance"],
                token="a" * 32,
                name="select",
                arguments={"item": "A"},
                approved=True,
            )
            for invalid in (dict(approved=False), dict(instance="b" * 32)):
                with pytest.raises(RuntimeStoreError):
                    await panel_apps.rpc(conn, ref, {**params, **invalid})
            assert await panel_apps.rpc(conn, ref, params) == {"accepted": True}
            assert not calls
            with pytest.raises(RuntimeStoreError):
                await panel_apps.rpc(conn, ref, params)
            await live.panel_apps[app["instance"]].task
            assert calls == ["A"]
            assert replies[0]["params"]["type"] == "surface.app.result"
            payload = replies[0]["params"]["payload"]
            assert payload["token"] == params["token"]
            assert payload["result"]["content"][0]["text"] == "selected"
            assert len(frames) == 1

    asyncio.run(exercise())
