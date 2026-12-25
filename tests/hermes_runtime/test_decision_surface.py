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
