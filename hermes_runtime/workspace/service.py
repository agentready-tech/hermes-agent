"""The agent owns grants, native tool execution and proactive collection."""

import base64
from datetime import UTC, datetime
import json
import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from dotenv import dotenv_values

from hermes_runtime.workspace.mail import gmail_headers, gmail_text, mime_message, parse_text_mime
from hermes_runtime.workspace.store import ConnectionStore, WorkspaceError, now
from hermes_runtime.workspace.transport import sandbox_request

_BROKER_REFRESH_LEEWAY_SECONDS = 300


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are disabled", headers, fp)


def search_options(args):
    folder = args.get("folder", "INBOX")
    if (not isinstance(folder, str) or not folder or len(folder) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in folder)):
        raise WorkspaceError("INVALID_MAIL_FOLDER")
    if "hasAttachment" in args and type(args["hasAttachment"]) is not bool:
        raise WorkspaceError("INVALID_MAIL_QUERY")
    if "folderExact" in args and type(args["folderExact"]) is not bool:
        raise WorkspaceError("INVALID_MAIL_FOLDER")
    return folder, args.get("hasAttachment")


def imap_message_id(value):
    if not re.fullmatch(r"(?:\d{1,10}:\d{1,10}|imap-v1:[A-Za-z0-9_-]{1,1400}:\d{1,10}:\d{1,10})", value):
        raise WorkspaceError("INVALID_MESSAGE_ID")
    return value


class Workspace:
    def __init__(self, home, *, runner=None, panel_token_fetcher=None):
        self.home, self.store = home, ConnectionStore(home)
        self.runner = runner or sandbox_request
        self._panel_token_fetcher = panel_token_fetcher or self._fetch_brokered_google_token

    def _panel_broker_config(self):
        from hermes_runtime.standalone.config import read_config
        from hermes_runtime.standalone.panel import panel_url

        cfg = read_config(self.home)
        autonomous = cfg.get("autonomous") if isinstance(cfg.get("autonomous"), dict) else {}
        panel_cfg = autonomous.get("panel") if isinstance(autonomous.get("panel"), dict) else {}
        workspace_cfg = autonomous.get("workspace") if isinstance(autonomous.get("workspace"), dict) else {}
        raw_origin = panel_cfg.get("url")
        if not isinstance(raw_origin, str) or not raw_origin:
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED")
        try:
            origin = panel_url(raw_origin)
        except ValueError:
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED") from None
        env_id = panel_cfg.get("environment_id") or workspace_cfg.get("environment_id")
        if not isinstance(env_id, str) or not re.fullmatch(r"env_[a-f0-9]{32}", env_id):
            raise WorkspaceError("INVALID_WORKSPACE_ENVIRONMENT_NOT_PINNED")
        env_file = self.home / ".env"
        credential = dotenv_values(env_file).get("HERMES_PANEL_CREDENTIAL") if env_file.is_file() else None
        if not credential:
            credential = os.environ.get("HERMES_PANEL_CREDENTIAL")
        if not isinstance(credential, str) or not credential.strip() or any(ch in credential for ch in "\r\n"):
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED")
        return origin, env_id, credential.strip()

    def _fetch_brokered_google_token(self, panel_origin, environment_id, connection_id, computer_credential):
        url = f"{panel_origin}/app/api/environments/{environment_id}/workspace/google/token"
        request = urllib.request.Request(
            url,
            data=json.dumps({"connectionId": connection_id}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {computer_credential}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(request, timeout=15) as response:
                raw = response.read(64 * 1024 + 1)
                if len(raw) > 64 * 1024:
                    raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED")
                data = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise WorkspaceError("FORBIDDEN") from None
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED") from None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError):
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED") from None
        if (
            not isinstance(data, dict)
            or data.get("connectionId") != connection_id
            or data.get("authMode") != "panel_broker"
            or not isinstance(data.get("accessToken"), str)
            or not data["accessToken"]
            or not isinstance(data.get("expiresAt"), str)
            or not data["expiresAt"]
        ):
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED")
        return {"accessToken": data["accessToken"], "expiresAt": data["expiresAt"]}

    def _broker_access_token(self, record, *, force_refresh=False):
        credential = record.get("credential") or {}
        token = credential.get("accessToken")
        expires_at = credential.get("expiresAt")
        if not force_refresh and isinstance(token, str) and token and isinstance(expires_at, str) and expires_at:
            try:
                parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                if parsed.timestamp() - time.time() >= _BROKER_REFRESH_LEEWAY_SECONDS:
                    return token
            except ValueError:
                pass
        panel_origin, env_id, computer_credential = self._panel_broker_config()
        refreshed = self._panel_token_fetcher(
            panel_origin, env_id, record["connection"]["id"], computer_credential
        )
        if not isinstance(refreshed, dict) or not isinstance(refreshed.get("accessToken"), str) or not refreshed["accessToken"]:
            raise WorkspaceError("INVALID_GOOGLE_RECONNECT_REQUIRED")
        self.store.update_brokered_token(
            record["connection"]["id"], refreshed["accessToken"], refreshed.get("expiresAt")
        )
        return refreshed["accessToken"]

    def _google_auth_payload(self, record, *, force_refresh=False):
        if record["connection"].get("authMode") == "panel_broker":
            return {
                "authMode": "panel_broker",
                "accessToken": self._broker_access_token(record, force_refresh=force_refresh),
            }
        return {"credential": record["credential"], "google": self.store.read()["google"]}

    def mail(self, record, operation, **args):
        connection = record["connection"]
        return self.runner(self.home, "sandbox_mail", {**args, "operation": operation, "services": connection["services"],
            "inbound": connection.get("inbound"), "outbound": connection.get("outbound"), "credential": record["credential"]})

    def google(self, record, service, method, path, body=None):
        return self.runner(self.home, "sandbox_google", {"operation": "request", "services": record["connection"]["services"],
            **self._google_auth_payload(record), "service": service, "method": method, "path": path, "body": body})

    def folders(self, args):
        record = self.store.get(args.get("connectionId"), "mailRead")
        if record["connection"]["provider"] == "imap_smtp":
            return self.mail(record, "folders")
        labels = self.google(record, "gmail", "GET", "labels").get("labels", [])
        if not isinstance(labels, list) or len(labels) > 10000:
            raise WorkspaceError("INVALID_MAIL_FOLDER_LIST_FAILED")
        roles = {"INBOX": "inbox", "SENT": "sent", "DRAFT": "drafts", "TRASH": "trash",
                 "SPAM": "junk", "STARRED": "flagged", "IMPORTANT": "important"}
        folders = []
        for row in labels:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise WorkspaceError("INVALID_MAIL_FOLDER_LIST_FAILED")
            name, _ = search_options({"folder": row.get("name")})
            folders.append({"name": name, "role": roles.get(row["id"]), "selectable": True, "delimiter": None})
        return {"folders": folders}

    def search(self, args):
        record = self.store.get(args.get("connectionId"), "mailRead")
        folder, has_attachment = search_options(args)
        if record["connection"]["provider"] == "imap_smtp":
            return self.mail(record, "search", **{key: args[key] for key in ("query", "since", "before", "cursor", "limit", "folder", "folderExact", "hasAttachment") if key in args})
        query = str(args.get("query", ""))[:500]
        if args.get("since"):
            query += " after:" + str(args["since"])
        if args.get("before"):
            query += " before:" + str(args["before"])
        params = {"maxResults": min(50, max(1, int(args.get("limit", 50)))), "q": query}
        self.gmail_search_folder(record, params, folder, args.get("folderExact", False))
        if has_attachment is not None:
            params["q"] = "(" + params["q"] + ") " + ("has:attachment" if has_attachment else "-has:attachment") if params["q"] else ("has:attachment" if has_attachment else "-has:attachment")
        if args.get("cursor"):
            params["pageToken"] = str(args["cursor"])
        listing = self.google(record, "gmail", "GET", "messages?" + urlencode(params))
        messages = []
        for reference in listing.get("messages", []):
            message = self.google(record, "gmail", "GET", "messages/" + quote(reference["id"], safe="") + "?format=metadata&metadataHeaders=From&metadataHeaders=To&metadataHeaders=Cc&metadataHeaders=Subject&metadataHeaders=Date&metadataHeaders=Message-ID")
            messages.append(gmail_headers(message))
        return {"messages": messages, "folder": folder, "nextCursor": listing.get("nextPageToken"), "hasMore": bool(listing.get("nextPageToken")), "totalMatches": listing.get("resultSizeEstimate")}

    def gmail_search_folder(self, record, params, folder, exact=False):
        label = {"inbox": "INBOX", "sent": "SENT", "drafts": "DRAFT"}.get(folder.lower()) if not exact else None
        if not exact and folder.lower() == "archive":
            # Gmail has no Archive label: this is its non-INBOX view, including
            # sent mail with no INBOX label, but excluding Spam and Trash.
            params["q"] = ("(" + params["q"] + ") " if params["q"] else "") + "-in:inbox -in:spam -in:trash"
        elif label:
            params["labelIds"] = label
        else:
            labels = self.google(record, "gmail", "GET", "labels").get("labels", [])
            matches = {row["id"] for row in labels if row.get("name") == folder and isinstance(row.get("id"), str)}
            if len(matches) != 1:
                raise WorkspaceError("INVALID_MAIL_FOLDER_AMBIGUOUS" if matches else "INVALID_MAIL_FOLDER_NOT_FOUND")
            params["labelIds"] = matches.pop()

    def read(self, args):
        record = self.store.get(args.get("connectionId"), "mailRead")
        identity = str(args.get("messageId", ""))
        if record["connection"]["provider"] == "google":
            return gmail_text(self.google(record, "gmail", "GET", "messages/" + quote(identity, safe="") + "?format=full"))
        imap_message_id(identity)
        message = self.mail(record, "read", messageId=identity, format="text-v1")
        if message.get("format") != "text-v1":
            raise WorkspaceError("INVALID_MAIL_CONTENT")
        return parse_text_mime(message)

    def attachment(self, args):
        record = self.store.get(args.get("connectionId"), "mailRead")
        identity, attachment = str(args.get("messageId", "")), str(args.get("attachmentId", ""))
        if record["connection"]["provider"] == "google":
            value = self.google(record, "gmail", "GET", "messages/" + quote(identity, safe="") + "/attachments/" + quote(attachment, safe=""))
            data = value.get("data", "")
            if not isinstance(data, str) or len(data) > 14_000_000 or len(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))) > 10 * 1024 * 1024:
                raise WorkspaceError("INVALID_MAIL_TOO_LARGE")
            return {"data": data, "encoding": "base64url"}
        imap_message_id(identity)
        if not re.fullmatch(r"\d+", attachment):
            raise WorkspaceError("INVALID_MESSAGE_ID")
        return self.mail(record, "read", messageId=identity, attachmentId=attachment, format="attachment-v1")

    def send(self, args):
        record = self.store.get(args.get("connectionId"), "mailSend")
        message, to = mime_message(record["connection"], args)
        raw = message.as_bytes()
        if record["connection"]["provider"] == "google":
            body = {"raw": base64.urlsafe_b64encode(raw).decode().rstrip("=")}
            if args.get("threadId"):
                body["threadId"] = str(args["threadId"])
            return self.google(record, "gmail", "POST", "messages/send", body)
        result = self.mail(record, "send", **{"from": record["connection"]["address"], "to": to, "raw": base64.b64encode(raw).decode()})
        return {"messageId": str(message["Message-ID"]), "accepted": result.get("accepted") is True}

    def tool(self, name, args):
        handlers = {"workspace_connections": lambda: self.store.list(), "mail_folders": lambda: self.folders(args), "mail_search": lambda: self.search(args),
            "mail_read": lambda: self.read(args), "mail_attachment": lambda: self.attachment(args), "mail_send": lambda: self.send(args),
            "google_workspace": lambda: self.google(self.store.get(args.get("connectionId"), args.get("service")), args.get("service"), args.get("method"), args.get("path"), args.get("body")),
            "google_schema": lambda: self.runner(self.home, "sandbox_google", {**args, "operation": "schema"}),
            "google_gws": lambda: self.gws(args)}
        if name not in handlers:
            raise WorkspaceError("INVALID_WORKSPACE_TOOL")
        return handlers[name]()

    def gws(self, args):
        record = self.store.get(args.get("connectionId"), args.get("service"))
        if record["connection"]["provider"] != "google":
            raise WorkspaceError("FORBIDDEN")
        clean_args = {
            k: v for k, v in args.items()
            if k not in {"google", "credential", "clientSecret", "refreshToken", "computerCredential"}
        }
        return self.runner(self.home, "sandbox_google", {**clean_args, "operation": "gws",
            **self._google_auth_payload(record), "services": record["connection"]["services"]})

    def verify(self, identity):
        record = self.store.get(identity)
        if record["connection"]["provider"] == "imap_smtp":
            self.mail(record, "verify")
        else:
            # Userinfo is verified during OAuth. Token refresh checks existing grants without reading mailbox contents.
            force_refresh = record["connection"].get("authMode") == "panel_broker"
            self.runner(self.home, "sandbox_google", {"operation": "verify", **self._google_auth_payload(record, force_refresh=force_refresh)})
        return {"verified": True, "connection": self.store.update(identity, {"status": "connected", "verifiedAt": now(), "lastError": None})}

    def events(self, cursors):
        from hermes_runtime.workspace.events import incoming
        batches = []
        for record in self.store.read()["connections"].values():
            connection = record["connection"]
            if not connection.get("enabled", True) or not connection.get("proactive"):
                continue
            try:
                value = incoming(self, record, cursors.get(connection["id"], {}))
                batches.append({"connectionId": connection["id"], **value})
                update = {"lastCheckedAt": now(), "lastError": None}
                if connection.get("verifiedAt"):
                    update["status"] = "connected"
            except (WorkspaceError, ValueError, TypeError, KeyError):
                batches.append({"connectionId": connection["id"], "error": "Mailbox could not be read; cursor was not advanced."})
                update = {"lastCheckedAt": now(), "lastError": "INVALID_MAIL_COLLECTION_FAILED"}
                if connection.get("verifiedAt"):
                    update["status"] = "needs_attention"
            self.store.update(connection["id"], update)
        return {"batches": batches}
