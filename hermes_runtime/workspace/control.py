"""Protected settings-only stdin transport; never exposes agent tools to Panel."""

import argparse
import json
import re
import sys
from pathlib import Path

from agent.skill_library import SkillLibraryError
from hermes_runtime.skill_inventory import SkillReadError
from hermes_constants import get_hermes_home
from hermes_runtime.workspace import CAPABILITY
from hermes_runtime.workspace.service import Workspace
from hermes_runtime.workspace.store import SERVICES, WorkspaceError, now, rules, validate_connection, validate_credential, validate_google_settings

OPERATIONS = {
    "list": set(), "import": {"connections", "google"}, "upsert": {"connection", "credential"},
    "upsert_brokered_google": {"connectionId", "authMode", "address", "services", "accessToken", "expiresAt"},
    "verify": {"connectionId"}, "disconnect": {"connectionId"},
    "rules": {"connectionId", "proactive", "senderPolicy", "allowedSenders"}, "discover": {"address"},
    "google_exchange": {"connectionId", "environmentId", "code", "verifier", "redirectUri", "clientId", "clientSecret", "services"},
    "settings": {"google"},
}


def environment_id(home):
    from hermes_runtime.standalone.config import settings
    value = settings(home).get("workspace", {}).get("environment_id")
    if not isinstance(value, str) or not re.fullmatch(r"env_[a-f0-9]{32}", value):
        raise WorkspaceError("INVALID_WORKSPACE_ENVIRONMENT_NOT_PINNED")
    return value


def import_connections(workspace, request, environment):
    entries = request.get("connections")
    if not isinstance(entries, list) or len(entries) > 5:
        raise WorkspaceError("INVALID_WORKSPACE_CONNECTION_LIMIT")
    prepared = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"connection", "credential"}:
            raise WorkspaceError("INVALID_WORKSPACE_CONNECTION")
        connection = validate_connection(entry["connection"], environment)
        prepared.append({"connection": connection, "credential": validate_credential(connection["provider"], entry["credential"])})
    imported = 0
    with workspace.store.transaction() as state:
        if len(set(state["connections"]) | {row["connection"]["id"] for row in prepared}) > 5:
            raise WorkspaceError("INVALID_WORKSPACE_CONNECTION_LIMIT")
        for record in prepared:
            identity = record["connection"]["id"]
            existing = state["connections"].get(identity)
            if existing and existing != record:
                raise WorkspaceError("INVALID_WORKSPACE_IMPORT_CONFLICT")
        for record in prepared:
            identity = record["connection"]["id"]
            imported += identity not in state["connections"]
            state["connections"][identity] = record
        if "google" in request:
            google = request["google"]
            if not isinstance(google, dict) or set(google) != {"clientId", "clientSecret"} or any(not isinstance(v, str) or not v or len(v) > 8192 for v in google.values()):
                raise WorkspaceError("INVALID_GOOGLE_OAUTH_NOT_CONFIGURED")
            if state["google"] and state["google"] != google:
                raise WorkspaceError("INVALID_WORKSPACE_IMPORT_CONFLICT")
            state["google"] = google
    return {"connections": workspace.store.list(), "imported": imported, "capability": CAPABILITY}


def google_exchange(workspace, request, environment):
    if environment and request.get("environmentId") != environment:
        raise WorkspaceError("FORBIDDEN")
    services = request.get("services")
    if not isinstance(services, list) or any(not isinstance(item, str) for item in services) or len(services) != len(SERVICES) or set(services) != SERVICES:
        raise WorkspaceError("INVALID_WORKSPACE_PERMISSIONS")
    if not re.fullmatch(r"connection_[a-f0-9]{32}", str(request.get("connectionId", ""))):
        raise WorkspaceError("INVALID_WORKSPACE_CONNECTION")
    google = validate_google_settings({"clientId": request["clientId"], "clientSecret": request["clientSecret"]})
    current = workspace.store.read()
    previous = current["connections"].get(request["connectionId"])
    if previous and (previous["connection"]["provider"] != "google" or previous["connection"]["environmentId"] != environment):
        raise WorkspaceError("FORBIDDEN")
    if current["google"].get("clientId") not in {None, google["clientId"]} and any(record["connection"]["provider"] == "google" for record in current["connections"].values()):
        raise WorkspaceError("INVALID_GOOGLE_CLIENT_IN_USE")
    result = workspace.runner(workspace.home, "sandbox_google", {**request, "operation": "exchange", "google": google})
    moment = now()
    connection = {"id": request["connectionId"], "environmentId": request["environmentId"], "provider": "google",
        "name": result["address"], "address": result["address"], "services": request["services"], "proactive": False,
        "senderPolicy": "allowlist", "allowedSenders": [], "since": moment, "enabled": True, "status": "connected",
        "createdAt": moment, "verifiedAt": moment}
    if result.get("gmailHistoryId"):
        connection["gmailHistoryId"] = result["gmailHistoryId"]
    return {"connection": workspace.store.reconnect_google(connection, result["credential"], google, current["google"], environment_id=environment)}


def upsert_brokered_google(workspace, request, environment):
    if any(request.get(key) is not None for key in ("clientSecret", "refreshToken", "computerCredential")):
        raise WorkspaceError("FORBIDDEN")
    if request.get("authMode") != "panel_broker":
        raise WorkspaceError("INVALID_WORKSPACE_OPERATION")
    services = request.get("services")
    if not isinstance(services, list) or not services or any(not isinstance(item, str) or item not in SERVICES for item in services):
        raise WorkspaceError("INVALID_WORKSPACE_PERMISSIONS")
    connection = workspace.store.upsert_brokered_google(
        request.get("connectionId"),
        environment_id=environment,
        address=request.get("address"),
        services=services,
        access_token=request.get("accessToken"),
        expires_at=request.get("expiresAt"),
    )
    return {"connection": connection}


def dispatch(home, request, *, workspace=None):
    if not isinstance(request, dict):
        raise WorkspaceError("INVALID_WORKSPACE_OPERATION")
    operation = request.get("operation")
    if operation == "skills_validate":
        from hermes_runtime.skill_inventory import validate_control
        return validate_control(home, request)
    if operation == "upsert_brokered_google" and any(
        request.get(key) is not None for key in ("clientSecret", "refreshToken", "computerCredential")
    ):
        raise WorkspaceError("FORBIDDEN")
    if operation not in OPERATIONS or set(request) - (OPERATIONS[operation] | {"operation", "environmentId"}):
        raise WorkspaceError("INVALID_WORKSPACE_OPERATION")
    workspace = workspace or Workspace(home)
    environment = environment_id(home)
    if "environmentId" in request and request["environmentId"] != environment:
        raise WorkspaceError("FORBIDDEN")
    if operation == "list":
        return {"connections": workspace.store.list(), "capability": CAPABILITY}
    if operation == "import":
        return import_connections(workspace, request, environment)
    if operation == "upsert":
        return {"connection": workspace.store.upsert(request["connection"], request.get("credential"), environment_id=environment)}
    if operation == "upsert_brokered_google":
        return upsert_brokered_google(workspace, request, environment)
    if operation == "verify":
        return workspace.verify(request["connectionId"])
    if operation == "discover":
        return workspace.runner(home, "sandbox_discovery", {"operation": "discover", "address": request["address"]})
    if operation == "google_exchange":
        return google_exchange(workspace, request, environment)
    if operation == "settings":
        workspace.store.settings(request["google"])
        return {"configured": True}
    if operation == "rules":
        identity = request["connectionId"]
        current = workspace.store.get(identity)
        changes = rules(request)
        if changes["proactive"] and "mailRead" not in current["connection"]["services"]:
            raise WorkspaceError("INVALID_MAIL_READ_REQUIRED")
        return {"connection": workspace.store.update(identity, changes)}
    with workspace.store.transaction() as state:
        if request["connectionId"] not in state["connections"]:
            raise WorkspaceError("NOT_FOUND")
        del state["connections"][request["connectionId"]]
    return {"disconnected": True}


def response(home, request, *, workspace=None):
    try:
        return {"ok": True, "value": dispatch(home, request, workspace=workspace)}
    except (WorkspaceError, SkillLibraryError, SkillReadError) as error:
        return {"ok": False, "error": str(error)}
    except Exception:  # health: allow BLE001 -- no request, credential, vendor body or exception text crosses this protected boundary
        return {"ok": False, "error": "INVALID_WORKSPACE_REQUEST"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, default=None)
    args = parser.parse_args()
    home = (args.home or get_hermes_home()).resolve()
    raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
    try:
        request = json.loads(raw) if len(raw) <= 2 * 1024 * 1024 else None
    except (ValueError, UnicodeDecodeError):
        request = None
    print(json.dumps(response(home, request), ensure_ascii=True))


if __name__ == "__main__":
    main()
