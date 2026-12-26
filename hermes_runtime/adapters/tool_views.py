"""Small display projections shared by live events and the main transcript."""

import json
from urllib.parse import urlsplit


def tool_view(name: str, args: object, result: object) -> dict | None:
    if name == "tool_call" and isinstance(args, dict):
        from tools.tool_search_validation import normalize_tool_call_entries
        entries, error = normalize_tool_call_entries(args)
        if error or len(entries) != 1:
            return None
        name, args = entries[0]["name"], entries[0]["arguments"]
    if name not in ("todo", "todo_list", "web_search", "read_file", "write_file", "patch", "terminal"):
        return None
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return None
    if not isinstance(result, dict) or result.get("error") or result.get("success") is False:
        return None
    if name in ("todo", "todo_list"):
        revision, todos = result.get("revision"), result.get("todos")
        if type(revision) is not int or revision < 0 or not isinstance(todos, list) or len(todos) > 256:
            return None
        items = []
        for item in todos:
            if (not isinstance(item, dict) or not isinstance(item.get("content"), str)
                    or item.get("status") not in ("pending", "in_progress", "completed", "cancelled")):
                return None
            items.append({"title": item["content"][:240], "status": item["status"],
                          "nested": bool(item.get("parent"))})
        return {"kind": "plan", "revision": revision, "items": items}
    if name == "web_search":
        data = result.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("web"), list):
            return None
        sources = []
        for entry in data["web"][:12]:
            if not isinstance(entry, dict):
                continue
            url, title = entry.get("url"), entry.get("title")
            if not isinstance(url, str) or len(url) > 2048 or not isinstance(title, str):
                continue
            try:
                parts = urlsplit(url)
                if parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None:
                    continue
            except ValueError:
                continue
            sources.append({"url": url, "title": title[:180] or parts.hostname})
        if sources:
            return {"kind": "sources", "items": sources}
    if name == "terminal" and type(result.get("exit_code")) is int:
        return {"kind": "command", "exitCode": result["exit_code"]}
    if name in ("read_file", "write_file", "patch"):
        path = args.get("path") if isinstance(args, dict) else None
        if not isinstance(path, str) or not path:
            return None
        view = {"kind": "file", "action": name, "filename": path.rsplit("/", 1)[-1][:180]}
        for key in ("bytes_written", "total_lines"):
            if type(result.get(key)) is int and result[key] >= 0:
                view[key] = result[key]
        return view
