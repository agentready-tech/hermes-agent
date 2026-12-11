"""Tests for panel-brokered Google auth in hermes-shared and accessToken-only sandbox_google."""

from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from hermes_runtime.workspace.control import dispatch
from hermes_runtime.workspace.sandbox_google import execute_google
from hermes_runtime.workspace.sandbox_mail import MailError
from hermes_runtime.workspace.service import Workspace
from hermes_runtime.workspace.store import WorkspaceError

ENV_ID = "env_" + "a" * 32
CONN_1 = "connection_" + "1" * 32
CONN_2 = "connection_" + "2" * 32


def _iso_offset(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class PanelBrokerWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name)
        (self.home / "config.yaml").write_text(
            "autonomous:\n"
            "  panel:\n"
            "    url: https://panel.agentsee.test\n"
            f"    environment_id: {ENV_ID}\n"
            "  workspace:\n"
            f"    environment_id: {ENV_ID}\n",
            encoding="utf-8",
        )
        (self.home / ".env").write_text("HERMES_PANEL_CREDENTIAL=comp-secret-token\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_upsert_brokered_google_rules_preservation_duplicate_reconnect_and_secret_rejection(self) -> None:
        first = dispatch(
            self.home,
            {
                "operation": "upsert_brokered_google",
                "environmentId": ENV_ID,
                "connectionId": CONN_1,
                "authMode": "panel_broker",
                "address": "Alice@Example.com",
                "services": ["mailRead", "drive"],
                "accessToken": "tok-1",
                "expiresAt": _iso_offset(3600),
            },
        )
        self.assertEqual(first["connection"]["authMode"], "panel_broker")
        self.assertEqual(first["connection"]["address"], "alice@example.com")
        self.assertNotIn("credential", first["connection"])

        dispatch(
            self.home,
            {
                "operation": "rules",
                "environmentId": ENV_ID,
                "connectionId": CONN_1,
                "proactive": True,
                "senderPolicy": "allowlist",
                "allowedSenders": ["boss@example.com"],
            },
        )

        # Updating the same connectionId preserves delivery rules and stores no local Google app clientSecret.
        updated = dispatch(
            self.home,
            {
                "operation": "upsert_brokered_google",
                "environmentId": ENV_ID,
                "connectionId": CONN_1,
                "authMode": "panel_broker",
                "address": "alice@example.com",
                "services": ["mailRead", "drive", "calendar"],
                "accessToken": "tok-2",
                "expiresAt": _iso_offset(3600),
            },
        )
        self.assertTrue(updated["connection"]["proactive"])
        self.assertEqual(updated["connection"]["allowedSenders"], ["boss@example.com"])
        self.assertEqual(updated["connection"]["services"], ["mailRead", "drive", "calendar"])

        # Reconnecting the same mailbox under a new connectionId keeps both connections until Panel disconnects the old one.
        second = dispatch(
            self.home,
            {
                "operation": "upsert_brokered_google",
                "environmentId": ENV_ID,
                "connectionId": CONN_2,
                "authMode": "panel_broker",
                "address": "alice@example.com",
                "services": ["mailRead", "drive"],
                "accessToken": "tok-3",
                "expiresAt": _iso_offset(3600),
            },
        )
        self.assertEqual(second["connection"]["id"], CONN_2)
        listed = dispatch(self.home, {"operation": "list", "environmentId": ENV_ID})
        self.assertEqual(sorted(c["id"] for c in listed["connections"]), sorted([CONN_1, CONN_2]))

        ws = Workspace(self.home)
        raw_state = ws.store.read()
        self.assertEqual(raw_state["google"], {})
        self.assertEqual(raw_state["connections"][CONN_1]["credential"]["accessToken"], "tok-2")

        for secret_key in ("clientSecret", "refreshToken", "computerCredential"):
            with self.assertRaises(WorkspaceError) as ctx:
                dispatch(
                    self.home,
                    {
                        "operation": "upsert_brokered_google",
                        "environmentId": ENV_ID,
                        "connectionId": CONN_1,
                        "authMode": "panel_broker",
                        "address": "alice@example.com",
                        "services": ["mailRead"],
                        "accessToken": "tok-x",
                        "expiresAt": _iso_offset(3600),
                        secret_key: "forbidden-secret",
                    },
                )
            self.assertEqual(str(ctx.exception), "FORBIDDEN")

    def test_workspace_refresh_leeway_verify_and_no_secrets_sent_to_sandbox(self) -> None:
        sandbox_calls: list[tuple[str, dict]] = []
        fetch_calls: list[tuple[str, str, str, str]] = []

        def fake_runner(_home, script, payload):
            sandbox_calls.append((script, payload))
            return {"ok": True}

        def fake_fetcher(panel_origin, environment_id, connection_id, computer_credential):
            fetch_calls.append((panel_origin, environment_id, connection_id, computer_credential))
            return {"accessToken": "fresh-tok-from-panel", "expiresAt": _iso_offset(3600)}

        ws = Workspace(self.home, runner=fake_runner, panel_token_fetcher=fake_fetcher)
        dispatch(
            self.home,
            {
                "operation": "upsert_brokered_google",
                "environmentId": ENV_ID,
                "connectionId": CONN_1,
                "authMode": "panel_broker",
                "address": "alice@example.com",
                "services": ["mailRead", "drive"],
                "accessToken": "cached-tok",
                "expiresAt": _iso_offset(1800),
            },
            workspace=ws,
        )

        # Cached token (>5 min left) does not call Panel; sandbox payload only carries accessToken.
        ws.tool("google_workspace", {"connectionId": CONN_1, "service": "drive", "method": "GET", "path": "files"})
        self.assertEqual(fetch_calls, [])
        script, payload = sandbox_calls[-1]
        self.assertEqual(script, "sandbox_google")
        self.assertEqual(payload["authMode"], "panel_broker")
        self.assertEqual(payload["accessToken"], "cached-tok")
        for forbidden in ("google", "credential", "clientSecret", "refreshToken", "computerCredential"):
            self.assertNotIn(forbidden, payload)

        # verify always forces a broker refresh even when the cached token still has >5 min left.
        ws.verify(CONN_1)
        self.assertEqual(
            fetch_calls,
            [("https://panel.agentsee.test", ENV_ID, CONN_1, "comp-secret-token")],
        )
        _, verify_payload = sandbox_calls[-1]
        self.assertEqual(verify_payload["operation"], "verify")
        self.assertEqual(verify_payload["authMode"], "panel_broker")
        self.assertEqual(verify_payload["accessToken"], "fresh-tok-from-panel")

        # Near-expiry token (<5 min left) triggers a broker refresh on regular requests/gws too.
        ws.store.update_brokered_token(CONN_1, "expiring-soon-tok", _iso_offset(120))
        ws.tool(
            "google_gws",
            {
                "connectionId": CONN_1,
                "service": "drive",
                "resource": ["files"],
                "method": "list",
                "google": {"clientSecret": "spoof"},
                "computerCredential": "spoof",
            },
        )
        self.assertEqual(len(fetch_calls), 2)
        _, gws_payload = sandbox_calls[-1]
        self.assertEqual(gws_payload["accessToken"], "fresh-tok-from-panel")
        for forbidden in ("google", "credential", "clientSecret", "refreshToken", "computerCredential"):
            self.assertNotIn(forbidden, gws_payload)

    def test_fetch_brokered_google_token_http_contract(self) -> None:
        received: dict[str, object] = {}

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["auth"] = self.headers.get("Authorization")
                received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path.startswith("/forbidden"):
                    self.send_response(403)
                    self.end_headers()
                    return
                if self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example/")
                    self.end_headers()
                    return
                payload = json.dumps(
                    {
                        "connectionId": CONN_1,
                        "authMode": "panel_broker",
                        "accessToken": "http-tok",
                        "expiresAt": _iso_offset(3600),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            ws = Workspace(self.home)
            token_data = ws._fetch_brokered_google_token(origin, ENV_ID, CONN_1, "cred-abc")
            self.assertEqual(received["path"], f"/app/api/environments/{ENV_ID}/workspace/google/token")
            self.assertEqual(received["auth"], "Bearer cred-abc")
            self.assertEqual(received["body"], {"connectionId": CONN_1})
            self.assertEqual(token_data["accessToken"], "http-tok")

            with self.assertRaises(WorkspaceError) as ctx_403:
                ws._fetch_brokered_google_token(origin + "/forbidden", ENV_ID, CONN_1, "cred-abc")
            self.assertEqual(str(ctx_403.exception), "FORBIDDEN")

            with self.assertRaises(WorkspaceError) as ctx_redir:
                ws._fetch_brokered_google_token(origin + "/redirect", ENV_ID, CONN_1, "cred-abc")
            self.assertEqual(str(ctx_redir.exception), "INVALID_GOOGLE_RECONNECT_REQUIRED")
        finally:
            server.shutdown()
            server.server_close()

    def test_sandbox_google_accepts_only_access_token_in_panel_broker_mode(self) -> None:
        seen_calls: list[tuple[str, str, str | None]] = []

        def fake_json_http(url, method="GET", body=None, *, token=None, form=False):
            seen_calls.append((url, method, token))
            return {"ok": True}

        with patch("hermes_runtime.workspace.sandbox_google.json_http", side_effect=fake_json_http):
            res_verify = execute_google(
                {"operation": "verify", "authMode": "panel_broker", "accessToken": "tok-live"}
            )
            self.assertEqual(res_verify, {"verified": True})
            self.assertEqual(
                seen_calls[-1],
                ("https://openidconnect.googleapis.com/v1/userinfo", "GET", "tok-live"),
            )

            res_req = execute_google(
                {
                    "operation": "request",
                    "authMode": "panel_broker",
                    "accessToken": "tok-live",
                    "services": ["drive"],
                    "service": "drive",
                    "method": "GET",
                    "path": "files",
                }
            )
            self.assertEqual(res_req, {"ok": True})
            self.assertEqual(
                seen_calls[-1],
                ("https://www.googleapis.com/drive/v3/files", "GET", "tok-live"),
            )

        with self.assertRaises(MailError) as ctx_exchange:
            execute_google({"operation": "exchange", "authMode": "panel_broker", "accessToken": "tok-live"})
        self.assertEqual(str(ctx_exchange.exception), "FORBIDDEN")

        for leaked_key in ("google", "credential", "clientSecret", "refreshToken", "computerCredential"):
            with self.assertRaises(MailError) as ctx_leak:
                execute_google(
                    {
                        "operation": "verify",
                        "authMode": "panel_broker",
                        "accessToken": "tok-live",
                        leaked_key: "must-not-cross-into-sandbox",
                    }
                )
            self.assertEqual(str(ctx_leak.exception), "FORBIDDEN")


if __name__ == "__main__":
    unittest.main()
