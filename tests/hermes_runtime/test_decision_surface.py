import json
from itertools import groupby
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hermes_runtime.standalone.surfaces import decision
from tools.clarify_tool import clarify_tool

ITEM = {"question": "Кого выбрать?", "choices": ["A", "B", "C", "D", "E"], "blocks": [
    {"component": "Text", "text": "A < B"},
    {"component": "Table", "columns": ["Кто", "Цена"], "rows": [["A", "12"], ["B", "8"]], "title": "Смета"},
    {"component": "BarChart", "labels": ["A", "B"], "values": [12, 8], "title": "Цена"},
]}


def test_managed_question_roundtrip(monkeypatch):
    from hermes_runtime.adapters import hermes
    from hermes_runtime.standalone.panel_chat import MainChat
    from tui_gateway import server
    monkeypatch.setattr(hermes, "enabled", lambda: True)
    captured = []

    def respond(questions):
        captured.extend(questions)
        return {"outcome": "submitted", "answers": {"q0": "E"}}

    result = clarify_tool([ITEM], respond)
    surface = captured[0]["surface"]
    request = MainChat(None).question(dict(captured[0], kind="clarify", execution_generation=1, prompt_id="abc"))
    assert request["params"]["questions"][0]["surface"] == surface
    args = {"questions": [ITEM]}
    history = server._history_to_messages([
        {"role": "assistant", "tool_calls": [{"id": "test", "function": {"name": "clarify", "arguments": json.dumps(args)}}]},
        {"role": "tool", "content": result, "tool_call_id": "test"},
    ])
    record = json.loads(history[-1]["content"])["responses"][0]
    assert record["surface"] == surface
    assert record["user_response"] == "E"


@pytest.mark.parametrize("block", [
    {"component": "Javascript"}, {"component": "Table", "title": "t", "columns": ["c"], "rows": [["a", "b"]]},
    {"component": "BarChart", "title": "g", "labels": ["a"], "values": [float("nan")]},
])
def test_bad_blocks(block):
    with pytest.raises(ValueError):
        decision(dict(ITEM, blocks=[block]))


@pytest.mark.asyncio
async def test_telegram_decision():
    from plugins.platforms.telegram.decision import send_decision, settle_decision
    bot = SimpleNamespace(send_photo=AsyncMock(), do_api_request=AsyncMock(return_value={"message_id": 88}))
    adapter = SimpleNamespace(_bot=bot, _metadata_thread_id=lambda meta: 3,
                              _compute_single_send_routing=lambda *args: (None, {"message_thread_id": 3}),
                              _notification_kwargs=lambda meta: {}, _clarify_state={}, _decisions={})
    assert await send_decision(adapter, "42", decision(ITEM), "q", "test", {}) == "88"
    assert bot.send_photo.await_args.kwargs["caption"] == "Цена"
    assert bot.send_photo.await_args.kwargs["photo"].read(8) == b"\x89PNG\r\n\x1a\n"
    payload = bot.do_api_request.await_args.kwargs["api_kwargs"]
    assert payload["message_thread_id"] == 3
    assert payload["reply_markup"]["inline_keyboard"][4][0]["callback_data"] == "cl:q:4"
    assert "<table" in payload["rich_message"]["html"] and "A &lt; B" in payload["rich_message"]["html"]
    assert "1. A (12)" not in payload["rich_message"]["html"]
    await settle_decision(adapter, "q", "E")
    await settle_decision(adapter, "q", "D")
    assert bot.do_api_request.await_count == 2
    assert "✓ E" in bot.do_api_request.await_args.kwargs["api_kwargs"]["rich_message"]["html"]


def test_telegram_chart_draws_labels_and_uses_a_common_scale():
    from PIL import Image, ImageChops
    from plugins.platforms.telegram.decision import chart_png

    def render(label):
        return Image.open(chart_png({"labels": [label, "Лира", "Берег"], "values": [0, 75, 150]}))

    image = render("Янтарь")
    assert ImageChops.difference(image, render("Север")).getbbox()
    blue = (73, 106, 139)
    widths = (image.crop((0, y, image.width, y + 1)).get_flattened_data().count(blue)
              for y in range(image.height))
    # Zero leaves its track empty. The other two bars span half and all of it.
    half, full = [max(group) for filled, group in groupby(widths, bool) if filled]
    assert full > image.width * 0.8
    assert abs(half * 2 - full) <= 1
    assert render("Длинное название " * 7).height > image.height
    assert render("Ш" * 120).height > image.height


def work(done):
    return {"display_only": True, "blocks": [
        {"component": "Metric", "title": "Сумма", "value": "580 ₽"},
        {"component": "Progress", "title": "Сверка", "completed": done, "total": 2},
        {"component": "Steps", "title": "Этапы", "completed": done, "steps": ["A < B", "Отчёт"]}]}


@pytest.mark.parametrize("done", [-1, 3, True, 1.5])
def test_invalid_work_progress(done):
    with pytest.raises(ValueError):
        decision(work(done))


def test_live_card_revisions_are_turn_scoped_and_close_on_answer(monkeypatch):
    from gateway.config import Platform
    from gateway.run_turn_runner import TurnRunner
    from hermes_runtime.adapters import hermes
    from hermes_runtime.sessions import HOME_SESSION_ID

    monkeypatch.setattr(hermes, "enabled", lambda: True)
    events = []
    runner = TurnRunner.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL), _run_still_current=lambda: True)
    runner._approval_owner = (SimpleNamespace(publish_execution=lambda *args: events.append(args)), HOME_SESSION_ID, 1)
    runner._work_cards = {}
    monkeypatch.setattr("gateway.session_clarify_batch.ask_clarify_batch",
                        lambda turn, qs: {"outcome": "submitted", "answers": {"q0": "C"}})

    def call(item):
        return json.loads(clarify_tool([item], runner._clarify_callback_sync))

    sid = call(work(0))["surface_id"]
    assert "error" in call(dict(work(1), surface_id="foreign"))
    assert call(dict(work(1), surface_id=sid))["surface_id"] == sid
    answer = call(dict(ITEM, surface_id=sid))["responses"][0]
    assert answer["user_response"] == "C"
    assert answer["surface"] == events[-1][-1]["surface"]
    assert "error" in call(dict(work(2), surface_id=sid))
    assert [(kind, payload["surface"][1]["updateComponents"]["revision"]) for _, _, kind, payload in events] == [
        ("surface.update", 1), ("surface.update", 2), ("surface.update", 3)]
    assert events[-1][-1]["answer"] == "C"


@pytest.mark.asyncio
async def test_live_telegram_card_edits_existing_rich_message_and_chart_then_settles(monkeypatch):
    import sys
    from unittest.mock import Mock
    photo_type = Mock()
    monkeypatch.setitem(sys.modules, "telegram", SimpleNamespace(InputMediaPhoto=photo_type))
    from plugins.platforms.telegram.decision import deliver_card, send_decision, settle_decision
    bot = SimpleNamespace(send_photo=AsyncMock(return_value=SimpleNamespace(message_id=7)), edit_message_media=AsyncMock(),
                          do_api_request=AsyncMock(return_value={"message_id": 88}))
    adapter = SimpleNamespace(_bot=bot, _metadata_thread_id=lambda meta: 3,
                              _compute_single_send_routing=lambda *args: (None, {"message_thread_id": 3}),
                              _notification_kwargs=lambda meta: {}, _clarify_state={}, _decisions={})
    receipt = {}
    for done in (0, 1, 1):
        item = work(done)
        item["blocks"].append(dict(ITEM["blocks"][-1], values=[12, done]))
        await deliver_card(adapter, "42", decision(item), receipt, {})
    bot.send_photo.assert_awaited_once()
    bot.edit_message_media.assert_awaited_once()
    assert photo_type.call_args.args[0].read(8) == b"\x89PNG\r\n\x1a\n"
    assert bot.edit_message_media.await_args.kwargs["media"] is photo_type.return_value
    assert bot.edit_message_media.await_args.kwargs["message_id"] == 7
    assert bot.do_api_request.await_count == 2
    html = bot.do_api_request.await_args.kwargs["api_kwargs"]["rich_message"]["html"]
    assert "580 ₽" in html and "1 / 2" in html and "✓ A &lt; B" in html
    await send_decision(adapter, "42", decision(ITEM), "q", "test", {"decision_receipt": receipt})
    assert len(bot.do_api_request.await_args.kwargs["api_kwargs"]["reply_markup"]["inline_keyboard"]) == 5
    await settle_decision(adapter, "q", "C")
    assert [call.args[0] for call in bot.do_api_request.await_args_list] == ["sendRichMessage"] + ["editMessageText"] * 3
    assert all(call.kwargs["api_kwargs"]["message_id"] == 88 for call in bot.do_api_request.await_args_list[1:])


def test_shared_edits_have_identity_revision_and_server_totals(monkeypatch):
    from gateway.config import Platform
    from gateway.run_turn_runner import TurnRunner
    from hermes_runtime.adapters import hermes
    from hermes_runtime.sessions import HOME_SESSION_ID
    from plugins.platforms.telegram.decision import rich_html

    monkeypatch.setattr(hermes, "enabled", lambda: True)
    events = []
    runner = TurnRunner.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL), _run_still_current=lambda: True)
    runner._approval_owner = (SimpleNamespace(publish_execution=lambda *args: events.append(args)), HOME_SESSION_ID, 1)
    runner._work_cards = {}
    patch = dict(id="b0", row=1, col=1, value="19")

    def respond(turn, qs):
        update = qs[0]["surface"][1]["updateComponents"]
        payload = dict(surfaceId=update["surfaceId"], revision=update["revision"])
        payload.update(patch)
        return {"outcome": "submitted", "answers": {"q0": "agentsee.edit:" + json.dumps(payload)}}

    monkeypatch.setattr("gateway.session_clarify_batch.ask_clarify_batch", respond)
    table = dict(ITEM["blocks"][1], editable=[1])
    app = dict(component="McpApp", app="estimate", currency="RUB", title="Смета",
               positions=[dict(label="<деталь>", quantity=3, priceMinor=1234)])

    def send(block, **kwargs):
        return json.loads(clarify_tool([dict(question="Согласовать?", blocks=[block], **kwargs)], runner._clarify_callback_sync))

    result = send(table)
    sid = result["surface_id"]
    assert result["state_change"]["previous"] == "8"
    assert result["responses"][0]["surface"][1]["updateComponents"]["components"][1]["rows"][1][1] == "19"
    assert events[-1][-1]["answer"] == "Цена · 19"
    for patch in [dict(id="b0", col=0, row=0, value="x"), dict(id="b0", row=-1, col=1, value="x"),
                  dict(id="b0", revision=1, col=1, row=0, value="x"), dict(surfaceId="wrong")]:
        assert "error" in send(table, surface_id=sid)
    assert len(events) == 1
    patch = dict(id="b0", quantities=[4], totalMinor=1, priceMinor=1)
    result = send(app, surface_id=sid)
    assert result["state_change"]["totalMinor"] == 4936
    assert result["state_change"]["revision"] == 4
    card = result["responses"][0]["surface"]
    assert card == events[-1][-1]["surface"]
    assert "&lt;деталь&gt;" in rich_html(card) and "49.36 RUB" in rich_html(card)
    for quantities in ([True], [1, 2], [-1], [10000]):
        patch = dict(id="b0", quantities=quantities)
        assert "error" in send(app, surface_id=sid)
    assert "error" in send(dict(app, app="https://untrusted"))
    assert "error" in send(dict(table, editable=[1, 1]))
