"""Small A2UI v1 catalog for managed main-chat decisions. No executable model output."""
from __future__ import annotations

import json
import math
from copy import deepcopy
from uuid import uuid4

CATALOG = "https://agent-see.ai/catalogs/decisions/v1"
HINT = (
    "For multi-step work use todo_list to maintain the live plan and advance its statuses as work happens. "
    "Do not repeat that plan in a Steps card. Use a display_only card for useful results even when no input "
    "is required. Choose only the blocks needed. Do not repeat their data as prose. "
    "For an interactive decision (especially comparing options), use clarify with one question, "
    "choices and blocks. Compose Text, Metric, Progress, Steps, Table and BarChart in reading order. Prefer actual data, "
    "label units, and keep the question short. Example blocks: "
    '[{"component":"Table","title":"Offers","columns":["Name","Price"],"rows":[["A","12"],["B","9"]]},'
    '{"component":"BarChart","title":"Price, EUR","labels":["A","B"],"values":[12,9]}]. '
    "For a live work card call clarify with questions=[{display_only:true,blocks:[...]}] without a question. "
    "This returns immediately. To update it in this turn, include the returned surface_id and ALL current blocks. "
    "Show meaningful milestones only. Keep an existing chart present. To finish with a choice use the same "
    "surface_id with question and choices instead of display_only. "
    "For an editable Table, specify editable (zero-based column indices) with a question. "
    "For an interactive estimate use McpApp with app=estimate, title, currency (RUB, USD or EUR) and "
    "positions [{label,priceMinor,quantity}] (integer minor units, whole quantities). "
    "A user edit returns state_change with the updated surface. Apply it immediately. "
    "To continue editing, reuse its surface_id and supply the revised blocks and question. "
    "For flexible layouts set layout:[{component:'Grid',items:[0,1]},{component:'Tabs',items:[2,3],"
    "labels:['Details','Trend']}] on the question. Stack and Disclosure (title required) are also available. "
    "Place every block once. For fixed cards replace blocks with template plus data: summary(title,value,note), "
    "comparison(title,unit,labels,values), checklist(title,steps,completed). "
    "Only in Panel, use clarify with a single item {frontend:{name:'show_work'}} or hide_work to control "
    "the work pane when requested. focus_card needs surface_id. sort_table needs surface_id, block and column "
    "(both zero based) and direction asc/desc. Only use IDs returned this turn. "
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
    from hermes_runtime.standalone.card_layout import schema
    schema(item)
    item["display_only"] = {"type": "boolean", "description": "True for a nonblocking card with blocks or template and data, no question or choices."}
    item["surface_id"] = {"type": "string", "description": "Update a live card from this turn using its returned id."}
    result["function"]["description"] += (
        " For a decision card with blocks, offer up to 8 distinct choices in a single question. "
        "These choices are shown verbatim without automatic recommendations. "
        "For a nonblocking display_only card, omit question and choices. Include blocks or a template with data."
    )
    item["choices"]["maxItems"] = 8
    strings = {"type": "array", "items": {"type": "string"}}
    item["blocks"] = {
        "type": "array", "minItems": 1, "maxItems": 6,
        "description": "Optional A2UI decision card. One question, single selection or free text.",
        "items": {"type": "object", "required": ["component"], "properties": {
            "component": {"type": "string", "enum": ["Text", "Table", "BarChart", "Metric", "Progress", "Steps", "McpApp"]},
            "text": {"type": "string"}, "title": {"type": "string"},
            "value": {"type": "string", "description": "Metric value with units"},
            "completed": {"type": "integer", "minimum": 0, "description": "Finished count for Progress or Steps"},
            "total": {"type": "integer", "minimum": 1, "description": "Total count for Progress"},
            "steps": {**strings, "description": "Ordered labels for Steps, up to 12"},
            "editable": {"type": "array", "items": {"type": "integer", "minimum": 0}, "uniqueItems": True},
            "app": {"type": "string", "enum": ["estimate"]},
            "currency": {"type": "string", "enum": ["RUB", "USD", "EUR"]},
            "positions": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                "type": "object", "required": ["label", "priceMinor", "quantity"], "properties": {
                    "label": {"type": "string"}, "priceMinor": {"type": "integer", "minimum": 0, "maximum": 10**10},
                    "quantity": {"type": "integer", "minimum": 0, "maximum": 9999}}}},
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
    if kind in ("Progress", "Steps"):
        steps = _strings(raw.get("steps"), 12) if kind == "Steps" else None
        total = len(steps) if steps else raw.get("total")
        done = raw.get("completed")
        if type(total) is not int or type(done) is not int or not 0 <= done <= total or not 1 <= total <= 10**9:
            raise ValueError("Expected a completed count between zero and a positive total")
        return {"component": kind, "title": title, "completed": done,
                **({"steps": steps} if steps else {"total": total})}
    if kind == "McpApp":
        positions = raw.get("positions")
        if (raw.get("app") != "estimate" or raw.get("currency") not in ("RUB", "USD", "EUR")
                or not isinstance(positions, list) or not 1 <= len(positions) <= 12):
            raise ValueError("Expected estimate with currency and 1 to 12 positions")
        items = []
        for pos in positions:
            if (not isinstance(pos, dict) or type(pos.get("quantity")) is not int or not 0 <= pos["quantity"] <= 9999
                    or type(pos.get("priceMinor")) is not int or not 0 <= pos["priceMinor"] <= 10**10):
                raise ValueError("Invalid estimate quantity or unit price")
            items.append({"label": _text(pos.get("label")), "priceMinor": pos["priceMinor"], "quantity": pos["quantity"]})
        return {"component": kind, "title": title, "_meta": {"ui": {"resourceUri": "ui://agentsee/estimate/v1"}},
                "structuredContent": {"currency": raw["currency"], "positions": items, "totalMinor": _total(items)}}
    if kind == "Table":
        columns = _strings(raw.get("columns"), 6)
        rows = raw.get("rows")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
            raise ValueError("Expected 1 to 12 rows")
        rows = [_strings(row, 6) for row in rows]
        if any(len(row) != len(columns) for row in rows):
            raise ValueError("Each row must match columns")
        editable = raw.get("editable", [])
        if (not isinstance(editable, list) or any(type(i) is not int or not 0 <= i < len(columns) for i in editable)
                or len(editable) != len(set(editable))):
            raise ValueError("Invalid editable columns")
        return {"component": kind, "title": title, "columns": columns, "rows": rows,
                **({"editable": editable} if editable else {})}
    if kind == "BarChart":
        labels = _strings(raw.get("labels"), 12)
        values = raw.get("values")
        if not isinstance(values, list) or len(values) != len(labels) or not all(
            type(n) in (float, int) and 0 <= n <= 1e15 and math.isfinite(n) for n in values
        ):
            raise ValueError("Expected a non-negative number for each chart label")
        return {"component": kind, "title": title, "labels": labels, "values": values}
    raise ValueError("Allowed A2UI blocks: Text, Table, BarChart, Metric, Progress, Steps, McpApp")


def decision(item: dict) -> list[dict]:
    from hermes_runtime.standalone.card_layout import fixed, repair
    if "template" in item or "data" in item:
        item = fixed(item)
    try:
        return _compile(item)
    except ValueError:
        repaired = repair(item)
        if repaired == item:
            raise
        messages = _compile(repaired)
        messages[1]["updateComponents"]["repaired"] = True
        return messages


def _compile(item: dict) -> list[dict]:
    blocks = item.get("blocks")
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 6 or item.get("multi_select"):
        raise ValueError("Expected 1 to 6 blocks and a single answer")
    components = [{"id": f"b{i}", **_block(raw)} for i, raw in enumerate(blocks)]
    if sum(c["component"] == "BarChart" for c in components) > 1:
        raise ValueError("Only one chart per decision")
    if item.get("display_only") is True:
        if any(c.get("editable") or c["component"] == "McpApp" for c in components):
            raise ValueError("Interactive blocks require a question")
        if "choices" in item or "question" in item:
            raise ValueError("A display card cannot ask for input")
    else:
        choices = _strings(item["choices"], 8) if item.get("choices") else []
        if len(set(choices)) != len(choices):
            raise ValueError("Use unique choices")
        components.append({"id": "answer", "component": "AnswerForm", "label": _text(item.get("question"), 500),
                           "choices": choices, "action": {"event": {"name": "answer"}}})
    root = {"component": "Card", "id": "root", "children": [c["id"] for c in components]}
    if "layout" in item:
        from hermes_runtime.standalone.card_layout import layout
        root["layout"] = layout(item["layout"], len(blocks), _text)
    surface = uuid4().hex
    messages = [
        {"version": "1.0", "createSurface": {"surfaceId": surface, "catalogId": CATALOG}},
        {"version": "1.0", "updateComponents": {"surfaceId": surface, "components": [root, *components]}},
    ]
    if len(json.dumps(messages, ensure_ascii=False).encode()) > 12000:
        raise ValueError("Decision exceeds 12 KB. Use fewer rows or shorter labels.")
    return messages


def _total(items: list[dict]) -> int:
    return sum(pos["priceMinor"] * pos["quantity"] for pos in items)


def interactive(surface: list[dict]) -> bool:
    return any(c.get("editable") or c["component"] == "McpApp" for c in surface[1]["updateComponents"]["components"])


def apply_change(surface: list[dict], answer: object) -> tuple[dict, str] | None:
    """Apply one version-bound reply to a copy. Never accept client prices, totals or component definitions."""
    if not isinstance(answer, str) or not answer.startswith("agentsee.edit:"):
        return None
    if len(answer) > 2000:
        raise ValueError("Edit too large")
    patch = json.loads(answer.removeprefix("agentsee.edit:"))
    update = deepcopy(surface[1]["updateComponents"])
    if (not isinstance(patch, dict) or patch.get("surfaceId") != update["surfaceId"]
            or type(patch.get("revision")) is not int or patch["revision"] != update["revision"]):
        raise ValueError("Stale edit")
    block = next((c for c in update["components"] if c["id"] == patch.get("id")), None)
    if not block:
        raise ValueError("Unknown component")
    change = {"id": block["id"], "surfaceId": update["surfaceId"]}
    if block["component"] == "Table":
        row, col = patch.get("row"), patch.get("col")
        if (type(row) is not int or not 0 <= row < len(block["rows"]) or type(col) is not int
                or col not in block.get("editable", [])):
            raise ValueError("Cell is not editable")
        value = _text(patch.get("value"))
        change.update(row=row, col=col, previous=block["rows"][row][col], value=value)
        block["rows"][row][col] = value
        label = f'{block["columns"][col]} · {value}'
    elif block["component"] == "McpApp":
        data = block["structuredContent"]
        quantities = patch.get("quantities")
        if (not isinstance(quantities, list) or len(quantities) != len(data["positions"])
                or any(type(n) is not int or not 0 <= n <= 9999 for n in quantities)):
            raise ValueError("Invalid quantities")
        for pos, qty in zip(data["positions"], quantities):
            pos["quantity"] = qty
        data["totalMinor"] = _total(data["positions"])
        change.update(quantities=quantities, totalMinor=data["totalMinor"], currency=data["currency"])
        label = f'{data["totalMinor"] // 100}.{data["totalMinor"] % 100:02d} {data["currency"]}'
    else:
        raise ValueError("Read-only component")
    update["revision"] += 1
    if len(json.dumps([surface[0], {"version": "1.0", "updateComponents": update}], ensure_ascii=False).encode()) > 12000:
        raise ValueError("Decision exceeds 12 KB")
    surface[1]["updateComponents"] = update
    change["revision"] = update["revision"]
    return change, label
