"""Render the managed decision catalog through Telegram Bot API Rich Messages."""
from __future__ import annotations

from html import escape
from io import BytesIO


def chart_png(chart: dict) -> BytesIO:
    from PIL import Image, ImageDraw, ImageFont
    values = chart["values"]
    scale = max(values) or 1
    image = Image.new("RGB", (880, 48 + 60 * len(values)), "#f7f9fc")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=22)
    for i, value in enumerate(values):
        y = 24 + i * 60
        # The legend lives in the message: numbering also works for non-Latin labels.
        draw.text((22, y + 6), str(i + 1), font=font, fill="#293d56")
        width = round(500 * value / scale)
        if width:
            draw.rounded_rectangle((70, y, 70 + width, y + 34), radius=7, fill="#277464")
        draw.text((85 + width, y + 6), f"{value:.9g}", font=font, fill="#182739")
    photo = BytesIO()
    image.save(photo, format="PNG")
    photo.seek(0)
    return photo


def rich_html(surface: list[dict], status: str | None = None) -> str:
    pieces = []
    for c in surface[1]["updateComponents"]["components"][1:]:
        kind = c["component"]
        if kind == "Table":
            def row(tag: str, values: list[str]) -> str:
                return "<tr>" + "".join(f"<{tag}>{escape(x)}</{tag}>" for x in values) + "</tr>"
            rows = row("th", c["columns"]) + "".join(row("td", cells) for cells in c["rows"])
            pieces.append(f'<table compact striped><caption>{escape(c["title"])}</caption>{rows}</table>')
        elif kind == "BarChart":
            legend = " · ".join(f"{i}. {escape(label)} ({value})" for i, (label, value) in
                                enumerate(zip(c["labels"], c["values"]), 1))
            pieces.append(f'<p><b>{escape(c["title"])}</b> {legend}</p>')
        elif kind == "Text":
            pieces.append(f'<p>{escape(c["text"])}</p>')
        elif kind == "AnswerForm":
            pieces.append(f'<p><b>{escape(c["label"])}</b></p>')
    if status:
        pieces.append(f"<p>{escape(status[:600])}</p>")
    return "".join(pieces)


async def send_decision(adapter, chat_id: str, surface: list[dict], clarify_id: str,
                        session_key: str, metadata: dict | None) -> str:
    routing = adapter._compute_single_send_routing(chat_id, None, metadata, adapter._metadata_thread_id(metadata))
    if routing is None:
        raise ValueError("No route for decision")
    reply, thread = routing
    target = {"chat_id": chat_id, **{k: v for k, v in thread.items() if v is not None},
              **adapter._notification_kwargs(metadata)}
    if reply is not None:
        target["reply_parameters"] = {"message_id": reply}
    components = surface[1]["updateComponents"]["components"]
    for block in components:
        if block["component"] == "BarChart":
            await adapter._bot.send_photo(**target, photo=chart_png(block), caption=block["title"])
    payload = {**target, "rich_message": {"html": rich_html(surface)}}
    choices = components[-1]["choices"]
    if choices:
        payload["reply_markup"] = {"inline_keyboard": [
            [{"text": label, "callback_data": f"cl:{clarify_id}:{idx}"}]
            for idx, label in enumerate(choices)
        ]}
    msg = await adapter._bot.do_api_request("sendRichMessage", api_kwargs=payload)
    message_id = msg["message_id"]
    adapter._clarify_state[clarify_id] = session_key
    adapter._decisions[clarify_id] = (chat_id, message_id, surface)
    return str(message_id)


async def settle_decision(adapter, clarify_id: str, answer: str | None) -> None:
    saved = adapter._decisions.pop(clarify_id, None)
    if saved is None:
        return
    adapter._clarify_state.pop(clarify_id, None)
    chat_id, message_id, surface = saved
    status = f"✓ {answer}" if answer else "Вопрос закрыт"
    await adapter._bot.do_api_request("editMessageText", api_kwargs={
        "chat_id": chat_id, "message_id": message_id, "rich_message": {"html": rich_html(surface, status)},
        "reply_markup": {"inline_keyboard": []},
    })
