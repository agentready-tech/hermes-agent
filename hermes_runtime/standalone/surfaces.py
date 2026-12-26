"""Small A2UI v1 catalog for managed main-chat decisions. No executable model output."""
from __future__ import annotations

import json
import math
from copy import deepcopy
from uuid import uuid4

CATALOG = "https://agent-see.ai/catalogs/decisions/v1"
HINT = (
    "For an interactive decision (especially comparing options), use clarify with one question, "
    "choices and blocks. Compose Text, Metric, Progress, Steps, Table and BarChart in reading order. Prefer actual data, "
    "label units, and keep the question short. Example blocks: "
    '[{"component":"Table","title":"Offers","columns":["Name","Price"],"rows":[["A","12"],["B","9"]]},'
    '{"component":"BarChart","title":"Price, EUR","labels":["A","B"],"values":[12,9]}]. '
    "For a live work card call clarify with questions=[{display_only:true,blocks:[...]}] without a question. "
    "This returns immediately. To update it in this turn, include the returned surface_id and ALL current blocks. "
    "Show meaningful milestones only. Keep an existing chart present. To finish with a choice use the same "
    "surface_id with question and choices instead of display_only. "
    "Ask only if input is needed. Use a new card for a revised decision. Never ask for secrets or "
    "use a decision as a privileged action approval."
)


def clarify_schema(definition: dict) -> dict:
    from hermes_runtime.adapters.hermes import enabled
    if not enabled():
        return definition
    result = deepcopy(definition)
    entry = result["function"]["parameters"]["properties"]["questions"]["items"]
    entry.pop("required", None)
    item = entry["properties"]
    item["display_only"] = {"type": "boolean", "description": "True for a nonblocking card with blocks only, no question or choices."}
    item["surface_id"] = {"type": "string", "description": "Update a live card from this turn using its returned id."}
    result["function"]["description"] += (
        " For a decision card with blocks, offer up to 8 distinct choices in a single question. "
        "These choices are shown verbatim without automatic recommendations. "
        "For a nonblocking display_only card, omit question and choices and include blocks."
    )
    item["choices"]["maxItems"] = 8
    strings = {"type": "array", "items": {"type": "string"}}
    item["blocks"] = {
        "type": "array", "minItems": 1, "maxItems": 6,
        "description": "Optional A2UI decision card. One question, single selection or free text.",
        "items": {"type": "object", "required": ["component"], "properties": {
            "component": {"type": "string", "enum": ["Text", "Table", "BarChart", "Metric", "Progress", "Steps"]},
            "text": {"type": "string"}, "title": {"type": "string"},
            "value": {"type": "string", "description": "Metric value with units"},
            "completed": {"type": "integer", "minimum": 0, "description": "Finished count for Progress or Steps"},
            "total": {"type": "integer", "minimum": 1, "description": "Total count for Progress"},
            "steps": {**strings, "description": "Ordered labels for Steps, up to 12"},
            "columns": strings, "rows": {"type": "array", "items": strings},
            "labels": strings, "values": {"type": "array", "items": {"type": "number"}},
        }},
    }
    return result


def _text(value: object, size: int = 120) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > size or "\x00" in value:
        raise ValueError(f"Expected non-empty text up to {size} characters")
    return value.strip()


def _strings(items: object, limit: int) -> list[str]:
    if not isinstance(items, list) or not 1 <= len(items) <= limit:
        raise ValueError(f"Expected 1 to {limit} labels")
    return [_text(v) for v in items]


def _block(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Invalid A2UI block")
    kind = raw.get("component")
    if kind == "Text":
        return {"component": kind, "text": _text(raw.get("text"), 600)}
    title = _text(raw.get("title"))
    if kind == "Metric":
        return {"component": kind, "title": title, "value": _text(raw.get("value"), 48)}
    if kind in {"Progress", "Steps"}:
        steps = _strings(raw.get("steps"), 12) if kind == "Steps" else None
        total = len(steps) if steps else raw.get("total")
        done = raw.get("completed")
        if type(total) is not int or type(done) is not int or not 0 <= done <= total or not 1 <= total <= 10**9:
            raise ValueError("Expected a completed count between zero and a positive total")
        return {"component": kind, "title": title, "completed": done,
                **({"steps": steps} if steps else {"total": total})}
    if kind == "Table":
        columns = _strings(raw.get("columns"), 6)
        rows = raw.get("rows")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
            raise ValueError("Expected 1 to 12 rows")
        rows = [_strings(row, 6) for row in rows]
        if any(len(row) != len(columns) for row in rows):
            raise ValueError("Each row must match columns")
        return {"component": kind, "title": title, "columns": columns, "rows": rows}
    if kind == "BarChart":
        labels = _strings(raw.get("labels"), 12)
        values = raw.get("values")
        if not isinstance(values, list) or len(values) != len(labels) or not all(
            type(n) in (float, int) and 0 <= n <= 1e15 and math.isfinite(n) for n in values
        ):
            raise ValueError("Expected a non-negative number for each chart label")
        return {"component": kind, "title": title, "labels": labels, "values": values}
    raise ValueError("Allowed A2UI blocks: Text, Table, BarChart, Metric, Progress, Steps")


def decision(item: dict) -> list[dict]:
    blocks = item["blocks"]
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 6 or item.get("multi_select"):
        raise ValueError("Expected 1 to 6 blocks and a single answer")
    components = [{"id": f"b{i}", **_block(raw)} for i, raw in enumerate(blocks)]
    if sum(c["component"] == "BarChart" for c in components) > 1:
        raise ValueError("Only one chart per decision")
    if item.get("display_only") is True:
        if "choices" in item or "question" in item:
            raise ValueError("A display card cannot ask for input")
    else:
        choices = _strings(item["choices"], 8) if item.get("choices") else []
        if len(set(choices)) != len(choices):
            raise ValueError("Use unique choices")
        components.append({"id": "answer", "component": "AnswerForm", "label": _text(item.get("question"), 500),
                           "choices": choices, "action": {"event": {"name": "answer"}}})
    root = {"component": "Card", "id": "root", "children": [c["id"] for c in components]}
    surface = uuid4().hex
    messages = [
        {"version": "1.0", "createSurface": {"surfaceId": surface, "catalogId": CATALOG}},
        {"version": "1.0", "updateComponents": {"surfaceId": surface, "components": [root, *components]}},
    ]
    if len(json.dumps(messages, ensure_ascii=False).encode()) > 12000:
        raise ValueError("Decision exceeds 12 KB. Use fewer rows or shorter labels.")
    return messages
