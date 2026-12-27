"""Render the managed decision catalog through Telegram Bot API Rich Messages."""
from __future__ import annotations

import asyncio
from bisect import bisect_right
from html import escape
from io import BytesIO


def chart_png(chart: dict) -> BytesIO:
    from PIL import Image, ImageDraw, ImageFont
    from hermes_platform.host.facts import os_family

    # The Linux runtime ships DejaVu. Pillow's built-in font lacks Cyrillic.
    regular, bold = {
        "darwin": ("Arial.ttf", "Arial Bold.ttf"),
        "win32": ("arial.ttf", "arialbd.ttf"),
    }.get(os_family(), ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"))
    label_font = ImageFont.truetype(regular, 38)
    value_font = ImageFont.truetype(bold, 38)
    width, margin, line_height = 1000, 40, 48
    track = width - 2 * margin
    maximum = max(chart["values"]) or 1
    rows = []
    for label, value in zip(chart["labels"], chart["values"], strict=True):
        number = str(int(value) if value == int(value) else value)
        available = track - value_font.getlength(number) - 28
        # Wrap by rendered width, including identifiers with no word breaks.
        remaining = " ".join(label.split())
        lines = []
        while label_font.getlength(remaining) > available:
            fit = bisect_right(range(1, len(remaining) + 1), available,
                               key=lambda n: label_font.getlength(remaining[:n]))
            space = remaining.rfind(" ", 0, fit + 1)
            end = space if space > 0 else max(1, fit)
            lines.append(remaining[:end])
            remaining = remaining[end:].lstrip()
        rows.append(([*lines, remaining], number, round(track * value / maximum)))

    height = 32 + sum(line_height * len(lines) + 60 for lines, _, _ in rows)
    image = Image.new("RGB", (width, height), "#fafbf9")
    draw = ImageDraw.Draw(image)
    y = 32
    for lines, number, length in rows:
        draw.text((width - margin, y + 24), number, font=value_font, anchor="rm", fill="#1e211f")
        for line in lines:
            draw.text((margin, y + 24), line, font=label_font, anchor="lm", fill="#1e211f")
            y += line_height
        draw.rounded_rectangle((margin, y + 10, width - margin - 1, y + 31), radius=8, fill="#e4eaf0")
        if length:
            draw.rounded_rectangle((margin, y + 10, margin + length - 1, y + 31), radius=8, fill="#496a8b")
        y += 60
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
        elif kind == "McpApp":
            data = c["structuredContent"]
            def money(amount):
                return f'{amount // 100}.{amount % 100:02d} {data["currency"]}'
            pieces.append(f'<p><b>{escape(c["title"])}</b></p>')
            for pos in data["positions"]:
                pieces.append(f'<p>{escape(pos["label"])} · {pos["quantity"]} × {money(pos["priceMinor"])}</p>')
            pieces.append(f'<p><b>Σ {money(data["totalMinor"])}</b></p>')
        elif kind == "Metric":
            pieces.append(f'<p>{escape(c["title"])} · <b>{escape(c["value"])}</b></p>')
        elif kind == "Progress":
            pieces.append(f'<p><b>{escape(c["title"])}</b> · {c["completed"]} / {c["total"]}</p>')
        elif kind == "Steps":
            pieces.append(f'<p><b>{escape(c["title"])}</b></p>')
            for i, step in enumerate(c["steps"]):
                marker = "✓" if i < c["completed"] else "›" if i == c["completed"] else "○"
                pieces.append(f"<p>{marker} {escape(step)}</p>")
        elif kind == "Text":
            pieces.append(f'<p>{escape(c["text"])}</p>')
        elif kind == "AnswerForm":
            pieces.append(f'<p><b>{escape(c["label"])}</b></p>')
    if status:
        pieces.append(f"<p>{escape(status[:600])}</p>")
    return "".join(pieces)


async def deliver_card(adapter, chat_id: str, surface: list[dict], receipt: dict,
                       metadata: dict | None, clarify_id: str | None = None) -> dict:
    routing = adapter._compute_single_send_routing(chat_id, None, metadata, adapter._metadata_thread_id(metadata))
    if routing is None:
        raise ValueError("No route for decision")
    reply, thread = routing
    target = {"chat_id": chat_id, **{k: v for k, v in thread.items() if v is not None},
              **adapter._notification_kwargs(metadata)}
    if reply is not None:
        target["reply_parameters"] = {"message_id": reply}
    components = surface[1]["updateComponents"]["components"]
    chart = next((block for block in components if block["component"] == "BarChart"), None)
    html = rich_html(surface)
    if "message_id" in receipt and not html:
        raise ValueError("Keep at least one text block alongside the chart")
    if receipt.get("photo_id") and not chart:
        raise ValueError("Keep the chart when updating a live card")
    # The catalog assigns positional ids. Moving a chart must not re-upload identical media.
    if chart:
        chart = {key: value for key, value in chart.items() if key != "id"}
    if chart and chart != receipt.get("chart"):
        photo = await asyncio.to_thread(chart_png, chart)
        if "photo_id" in receipt:
            from telegram import InputMediaPhoto
            await adapter._bot.edit_message_media(chat_id=chat_id, message_id=receipt["photo_id"],
                                                  media=InputMediaPhoto(photo, caption=chart["title"]))
        else:
            posted = await adapter._bot.send_photo(**target, photo=photo, caption=chart["title"])
            receipt["photo_id"] = posted.message_id
        receipt["chart"] = chart

    if not html or (not clarify_id and html == receipt.get("html")):
        return receipt
    payload = {"rich_message": {"html": html}}
    if clarify_id and (choices := components[-1]["choices"]):
        payload["reply_markup"] = {"inline_keyboard": [
            [{"text": label, "callback_data": f"cl:{clarify_id}:{idx}"}]
            for idx, label in enumerate(choices)
        ]}
    if "message_id" in receipt:
        await adapter._bot.do_api_request("editMessageText", api_kwargs={
            "chat_id": chat_id, "message_id": receipt["message_id"], **payload})
    else:
        msg = await adapter._bot.do_api_request("sendRichMessage", api_kwargs={**target, **payload})
        receipt["message_id"] = msg["message_id"]
    receipt["html"] = html
    return receipt


async def send_decision(adapter, chat_id: str, surface: list[dict], clarify_id: str,
                        session_key: str, metadata: dict | None) -> str:
    receipt = (metadata or {}).get("decision_receipt") or {}
    await deliver_card(adapter, chat_id, surface, receipt, metadata, clarify_id)
    message_id = receipt["message_id"]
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
