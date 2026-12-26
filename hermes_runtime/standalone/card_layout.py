"""Compile declarative layouts and fixed templates into the same validated card catalog."""

from copy import deepcopy
import math
import re

FRONTEND = ("show_work", "hide_work", "focus_card", "sort_table")


def schema(properties: dict) -> None:
    text = {"type": "string"}
    index = {"type": "integer", "minimum": 0, "maximum": 5}
    properties.update(
        template={"type": "string", "enum": ["summary", "comparison", "checklist"]},
        data={
            "type": "object",
            "description": "Template inputs only",
            "properties": {
                "title": text,
                "value": text,
                "note": text,
                "unit": text,
                "labels": {"type": "array", "items": text},
                "values": {"type": "array", "items": {"type": "number"}},
                "steps": {"type": "array", "items": text},
                "completed": {"type": "integer"},
            },
        },
        layout={
            "type": "array",
            "maxItems": 6,
            "items": {
                "type": "object",
                "required": ["component", "items"],
                "properties": {
                    "component": {
                        "type": "string",
                        "enum": ["Grid", "Stack", "Tabs", "Disclosure"],
                    },
                    "title": text,
                    "items": {"type": "array", "items": index},
                    "labels": {"type": "array", "items": text},
                },
            },
        },
        frontend={
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "enum": list(FRONTEND)},
                "surface_id": text,
                "column": index,
                "block": index,
                "direction": {"type": "string", "enum": ["asc", "desc"]},
            },
        },
    )


def frontend_command(item: dict) -> dict:
    action = item["frontend"]
    if (
        set(item) != {"frontend"}
        or not isinstance(action, dict)
        or action.get("name") not in FRONTEND
    ):
        raise ValueError("Expected one frontend action")
    keys = {"name"}
    if action["name"] in ("focus_card", "sort_table"):
        keys.add("surface_id")
        if not isinstance(action.get("surface_id"), str) or not re.fullmatch(
            "[a-f0-9]{32}", action["surface_id"]
        ):
            raise ValueError("Expected a live surface_id")
    if action["name"] == "sort_table":
        keys.update(("block", "column", "direction"))
        if any(
            type(action.get(k)) is not int or not 0 <= action[k] < 6
            for k in ("block", "column")
        ) or action.get("direction") not in ("asc", "desc"):
            raise ValueError("Invalid table sort")
    if set(action) != keys:
        raise ValueError("Unexpected frontend parameters")
    return action


def fixed(item: dict) -> dict:
    template, data = item.get("template"), item.get("data")
    if not isinstance(data, dict) or "blocks" in item or "layout" in item:
        raise ValueError("Use template with data instead of blocks or layout")
    title = data.get("title")
    if template == "summary":
        blocks = [
            {"component": "Metric", "title": title, "value": data.get("value")},
            {"component": "Text", "text": data.get("note")},
        ]
    elif template == "checklist":
        steps = data.get("steps")
        blocks = [
            {
                "component": "Progress",
                "title": title,
                "total": len(steps) if isinstance(steps, list) else 0,
                "completed": data.get("completed"),
            },
            {
                "component": "Steps",
                "title": title,
                "steps": steps,
                "completed": data.get("completed"),
            },
        ]
    elif template == "comparison":
        labels, values = data.get("labels"), data.get("values")
        if (
            not isinstance(labels, list)
            or not isinstance(values, list)
            or len(labels) != len(values)
            or len(labels) > 12
        ):
            raise ValueError("Comparison needs paired labels and values")
        blocks = [
            {
                "component": "Table",
                "columns": [title, data.get("unit")],
                "title": title,
                "rows": [[label, str(value)] for label, value in zip(labels, values)],
            },
            {
                "component": "BarChart",
                "title": data.get("unit"),
                "labels": labels,
                "values": values,
            },
        ]
    else:
        raise ValueError("Unknown template. Use summary, comparison or checklist")
    return {**item, "blocks": blocks}


def layout(groups: object, count: int, text) -> list:
    if not isinstance(groups, list) or not 1 <= len(groups) <= count:
        raise ValueError("Expected layout groups")
    out, used = [], set()
    for group in groups:
        if not isinstance(group, dict) or group.get("component") not in (
            "Grid",
            "Stack",
            "Tabs",
            "Disclosure",
        ):
            raise ValueError("Invalid group")
        indices = group.get("items")
        if not isinstance(indices, list) or not 1 <= len(indices) <= count:
            raise ValueError("Expected block indices in items")
        for i in indices:
            if type(i) is not int or not 0 <= i < count or i in used:
                raise ValueError(
                    "Place each block exactly once using zero-based indices"
                )
            used.add(i)
        result = {
            "component": group["component"],
            "children": [f"b{i}" for i in indices],
        }
        if "title" in group or group["component"] == "Disclosure":
            result["title"] = text(group.get("title"), 100)
        if group["component"] == "Tabs":
            labels = group.get("labels")
            if not isinstance(labels, list) or len(labels) != len(indices):
                raise ValueError("Each tab needs a label")
            result["labels"] = [text(label, 60) for label in labels]
        out.append(result)
    if len(used) != count:
        raise ValueError("Layout must include every block")
    return out


def repair(item: dict) -> dict:
    """One bounded repair pass for representation errors. Never invent business values."""
    copy = deepcopy(item)
    blocks = copy.get("blocks")
    if not isinstance(blocks, list):
        return copy

    def cell(value):
        return (
            str(value)
            if (type(value) is int or (type(value) is float and math.isfinite(value)))
            else value
        )

    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("component")
        if kind == "Table" and isinstance(block.get("rows"), list):
            block["rows"] = [
                [cell(v) for v in row] if isinstance(row, list) else row
                for row in block["rows"]
            ]
        if kind == "Metric":
            block["value"] = cell(block.get("value"))
        if kind in ("Progress", "Steps"):
            for key in ("completed", "total"):
                if isinstance(block.get(key), str) and re.fullmatch(
                    "[0-9]{1,10}", block[key]
                ):
                    block[key] = int(block[key])
        if kind == "BarChart" and isinstance(block.get("values"), list):
            block["values"] = [
                float(v)
                if isinstance(v, str)
                and re.fullmatch("[0-9]{1,15}(?:[.][0-9]{1,8})?", v)
                and str(float(v)).removesuffix(".0") == v.removesuffix(".0")
                else v
                for v in block["values"]
            ]
    return copy
