"""Turn standalone Mermaid fences in a managed reply into native Telegram photos."""
from __future__ import annotations

import asyncio
from pathlib import Path
import re
import subprocess
import sys

_OPEN = re.compile(r"(?im)^ {0,3}(?:`{3,}|~{3,})[ \t]*mermaid[ \t]*\r?$")


def diagram_parts(text: str) -> list[tuple[bool, str]]:
    """Use Markdown block boundaries so examples inside longer fences stay literal."""
    if not _OPEN.search(text):
        return []
    from hermes_runtime.adapters.hermes import enabled
    if not enabled():
        return []
    from markdown_it import MarkdownIt

    lines = text.splitlines(keepends=True)
    parts = []
    pos = 0
    for token in MarkdownIt("commonmark").parse(text):
        if token.type != "fence" or token.level or token.info.strip().lower() != "mermaid":
            continue
        start, end = token.map
        if before := "".join(lines[pos:start]).strip():
            parts.append((False, before))
        parts.append((True, token.content))
        pos = end
    if not parts:
        return []
    if after := "".join(lines[pos:]).strip():
        parts.append((False, after))
    return parts


def preview(text: str) -> str:
    parts = diagram_parts(text)
    return "\n\n".join("⏳" if diagram else part for diagram, part in parts) if parts else text


def render_png(source: str) -> bytes:
    # Bound native layout time and isolate parse failures from the shared gateway.
    if len(source) > 4000 or len(source.splitlines()) > 80:
        raise ValueError("Diagram too large")
    result = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve())],
                            input=source.encode(), capture_output=True, timeout=5, check=True)
    if not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid diagram image")
    return result.stdout


async def send_diagrams(adapter, chat_id, parts, reply_to, metadata):
    """Called under the adapter chat lock. Never replay a partially delivered answer."""
    from gateway.platforms.base import SendResult

    delivered = []
    for is_diagram, body in parts:
        if is_diagram:
            try:
                photo = await asyncio.to_thread(render_png, body)
            except (ValueError, OSError, subprocess.SubprocessError):
                result = await adapter._send_text_locked(chat_id, "Не удалось отобразить схему Mermaid.", reply_to, metadata)
            else:
                result = await adapter._claim_send_slot(chat_id)
            if result is None:
                try:
                    msg = await adapter._send_media(adapter._bot.send_photo, chat_id, reply_to, metadata,
                                                    "Mermaid", photo=photo)
                except Exception as exc:
                    result = adapter._classify_send_exception(exc, adapter._telegram_error_types())
                else:
                    result = SendResult(success=True, message_id=str(msg.message_id))
        else:
            result = await adapter._send_text_locked(chat_id, body, reply_to, metadata)
        if not result.success:
            if delivered:
                result.retryable = False
                return adapter._with_partial_send(result, [], delivered, tail_certain=False)
            return result
        ids = result.raw_response.get("message_ids") if isinstance(result.raw_response, dict) else None
        delivered.extend(ids or [result.message_id])
    return SendResult(success=True, message_id=delivered[-1], raw_response={"message_ids": delivered},
                      continuation_message_ids=tuple(delivered[1:]))


if __name__ == "__main__":
    import xml.etree.ElementTree as ET

    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
    import mmdr

    source = sys.stdin.buffer.read().decode()
    if not re.match(r"^(flowchart|graph|sequenceDiagram|stateDiagram(?:-v2)?|classDiagram|erDiagram)\b", source.strip()):
        sys.exit(1)
    diagram = mmdr.render(source)
    svg = diagram.svg()
    if re.search(r'<(?:image|script|foreignObject)\b|(?:href|src)\s*=\s*["\'](?!#)|@import|url\(\s*[^#]', svg, re.I):
        sys.exit(1)
    _, _, width, height = map(float, ET.fromstring(svg).attrib["viewBox"].split())
    if not 0.05 <= width / height <= 20:
        sys.exit(1)
    scale = min(3, 2048 / max(width, height))
    sys.stdout.buffer.write(diagram.png(width=width * scale, height=height * scale, background="#ffffff"))
