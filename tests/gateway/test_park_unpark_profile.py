"""Tests for live ``park-profile`` / ``unpark-profile`` control verbs (``gateway/run_profile_reconcile.py``)."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from gateway.config import GatewayConfig, Platform
from gateway.control_socket import (
    GatewayControlServer,
    request_park_profile,
    request_unpark_profile,
)
from gateway.run import GatewayRunner
from gateway.run_profile_reconcile import park_profile_verb, unpark_profile_verb
from gateway.status import flush_runtime_status
from hermes_cli.profiles import (
    parked_marker_path,
    profile_is_parked,
    profiles_to_serve,
    suspended_marker_path,
)


class _Adapter:
    platform = Platform.TELEGRAM

    def __init__(self, token: str):
        self.token = token
        self.disconnected = False
        self.cancelled = False

    async def disconnect(self) -> None:
        self.disconnected = True

    async def cancel_background_tasks(self) -> None:
        self.cancelled = True


def _mkprofile(home: Path, name: str, env: str = "TELEGRAM_BOT_TOKEN=tok\n") -> Path:
    profile_dir = home / "profiles" / name
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "config.yaml").write_text("model: {default: m}\n", encoding="utf-8")
    (profile_dir / ".env").write_text(env, encoding="utf-8")
    (profile_dir / "MEMORY.md").write_text("important agent memory\n", encoding="utf-8")
    (profile_dir / "workspace").mkdir(exist_ok=True)
    (profile_dir / "workspace" / "notes.txt").write_text("important user notes\n", encoding="utf-8")
    return profile_dir


class ParkUnparkProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # Short /tmp root ensures AF_UNIX socket paths stay well below macOS sun_path limit.
        self._tmpdir = tempfile.TemporaryDirectory(dir="/tmp", prefix="hermes_park_")
        self.tmp_path = Path(self._tmpdir.name)
        self.home = self.tmp_path / ".hermes"
        (self.home / "profiles").mkdir(parents=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.home),
                "HERMES_GATEWAY_STATUS_DIR": str(self.home),
            },
            clear=False,
        )
        self._env_patch.start()
        self._home_patch = patch.object(Path, "home", return_value=self.tmp_path)
        self._home_patch.start()
        self._active_patch = patch("hermes_cli.profiles.get_active_profile_name", return_value="default")
        self._active_patch.start()

    async def asyncTearDown(self) -> None:
        from gateway.runtime_ownership import process_ownership

        for reserved in list(process_ownership.homes):
            process_ownership.release(reserved)
        self._active_patch.stop()
        self._home_patch.stop()
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def _make_runner(self) -> GatewayRunner:
        runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig(multiplex_profiles=True)
        runner.session_authorities = None
        runner._running = True
        runner._primary_profile_name = "default"
        runner.adapters = {}
        runner._profile_adapters = {}
        runner._profile_failed_platforms = {}
        runner._failed_platforms = {}
        runner._agent_cache = {}
        runner._agent_cache_lock = None
        runner.pairing_store = MagicMock()
        runner.pairing_stores = {}
        runner._adapter_disconnect_timeout_secs = lambda: 0.5
        started: list[str] = []

        async def _start(profile_name: str, profile_home: Path, _claimed) -> int:
            started.append(profile_name)
            env_text = (profile_home / ".env").read_text(encoding="utf-8") if (profile_home / ".env").exists() else ""
            if "TELEGRAM_BOT_TOKEN" not in env_text:
                return 0
            runner._profile_adapters.setdefault(profile_name, {})[Platform.TELEGRAM] = _Adapter(env_text)
            return 1

        runner._start_one_profile_adapters = _start
        runner._adapter_credential_fingerprint = lambda adapter: getattr(adapter, "token", None)
        runner._started = started
        runner.session_runtime_descriptor = {"state": "ready", "served_profiles": [], "capabilities": []}
        runner.session_ticket_store = None
        return runner

    def _served_record(self) -> list[str]:
        flush_runtime_status()
        state = json.loads((self.home / "gateway_state.json").read_text(encoding="utf-8"))
        return state.get("served_profiles")

    async def test_park_and_unpark_preserve_data_and_update_served_profiles(self) -> None:
        alpha = _mkprofile(self.home, "alpha", "TELEGRAM_BOT_TOKEN=alpha-tok\n")
        beta = _mkprofile(self.home, "beta", "TELEGRAM_BOT_TOKEN=beta-tok\n")
        runner = self._make_runner()

        await runner._start_secondary_profile_adapters()
        alpha_adapter = runner._profile_adapters["alpha"][Platform.TELEGRAM]
        beta_adapter = runner._profile_adapters["beta"][Platform.TELEGRAM]
        self.assertEqual(self._served_record(), ["default", "alpha", "beta"])

        park_handler = park_profile_verb(runner)
        unpark_handler = unpark_profile_verb(runner)

        res = await asyncio.to_thread(park_handler, {"name": "alpha"})
        self.assertEqual(res["parked"], "alpha")
        self.assertFalse(res["already_parked"])
        self.assertEqual(res["served_profiles"], ["default", "beta"])

        self.assertTrue(suspended_marker_path(alpha).is_file())
        self.assertTrue(profile_is_parked(alpha))
        self.assertTrue(alpha_adapter.disconnected)
        self.assertFalse(beta_adapter.disconnected)
        self.assertNotIn("alpha", runner._profile_adapters)
        self.assertEqual(self._served_record(), ["default", "beta"])

        # Cron/reconcile enumerators skip parked profiles unless include_parked=True.
        self.assertEqual([n for n, _ in profiles_to_serve(True)], ["default", "beta"])
        self.assertEqual([n for n, _ in profiles_to_serve(True, include_parked=True)], ["default", "alpha", "beta"])

        # Data files are untouched.
        self.assertEqual((alpha / "MEMORY.md").read_text(encoding="utf-8"), "important agent memory\n")
        self.assertEqual((alpha / "workspace" / "notes.txt").read_text(encoding="utf-8"), "important user notes\n")

        # Periodic reconcile does not revive the parked profile.
        reconcile_res = await runner.reconcile_served_profiles(reason="test")
        self.assertEqual(reconcile_res["served_profiles"], ["default", "beta"])
        self.assertNotIn("alpha", runner._profile_adapters)

        # Idempotent re-park succeeds without touching healthy siblings.
        res_again = await asyncio.to_thread(park_handler, {"name": "alpha"})
        self.assertTrue(res_again["already_parked"])
        self.assertEqual(res_again["served_profiles"], ["default", "beta"])

        # Unpark removes .suspended and serves alpha again with its data intact.
        unpark_res = await asyncio.to_thread(unpark_handler, {"name": "alpha"})
        self.assertEqual(unpark_res["unparked"], "alpha")
        self.assertFalse(unpark_res["already_served"])
        self.assertEqual(unpark_res["served_profiles"], ["default", "alpha", "beta"])
        self.assertFalse(suspended_marker_path(alpha).exists())
        self.assertFalse(profile_is_parked(alpha))
        self.assertIn(Platform.TELEGRAM, runner._profile_adapters["alpha"])
        self.assertEqual((alpha / "MEMORY.md").read_text(encoding="utf-8"), "important agent memory\n")

        # Idempotent re-unpark reports already_served.
        unpark_again = await asyncio.to_thread(unpark_handler, {"name": "alpha"})
        self.assertTrue(unpark_again["already_served"])

    async def test_control_socket_round_trip_and_error_guards(self) -> None:
        alpha = _mkprofile(self.home, "alpha", "TELEGRAM_BOT_TOKEN=alpha-tok\n")
        runner = self._make_runner()
        await runner._start_secondary_profile_adapters()

        server = GatewayControlServer(
            self.home,
            verb_handlers={
                "park-profile": park_profile_verb(runner),
                "unpark-profile": unpark_profile_verb(runner),
            },
        )
        started = await server.start()
        self.assertTrue(started)
        try:
            parked = await asyncio.to_thread(request_park_profile, self.home, "alpha")
            self.assertEqual(parked, {"parked": "alpha", "already_parked": False, "served_profiles": ["default"]})
            self.assertTrue(suspended_marker_path(alpha).exists())

            unparked = await asyncio.to_thread(request_unpark_profile, self.home, "alpha")
            self.assertEqual(unparked, {"unparked": "alpha", "already_served": False, "served_profiles": ["default", "alpha"]})
            self.assertFalse(suspended_marker_path(alpha).exists())

            # Launch profile, unknown profile, and symlinked .suspended are rejected.
            self.assertIn("error", await asyncio.to_thread(request_park_profile, self.home, "default"))
            self.assertIn("error", await asyncio.to_thread(request_park_profile, self.home, "missing"))

            await asyncio.to_thread(request_park_profile, self.home, "alpha")
            suspended_marker_path(alpha).unlink()
            parked_marker_path(alpha).write_text("legacy", encoding="utf-8")
            unpark_legacy = await asyncio.to_thread(request_unpark_profile, self.home, "alpha")
            self.assertIn("gateway.parked", unpark_legacy["error"])

            parked_marker_path(alpha).unlink()
            suspended_marker_path(alpha).symlink_to(self.tmp_path / "elsewhere")
            symlink_err = await asyncio.to_thread(request_park_profile, self.home, "alpha")
            self.assertIn("unsafe suspended marker", symlink_err["error"])
        finally:
            await server.stop()

    async def test_park_refuses_to_confirm_when_turn_retains_ownership(self) -> None:
        from types import SimpleNamespace
        from gateway.session_authorities import SessionAuthorities

        alpha = _mkprofile(self.home, "alpha", "TELEGRAM_BOT_TOKEN=alpha-tok\n")
        runner = self._make_runner()
        authorities = SessionAuthorities(self.home, multiplexed=True)
        launch_auth = SimpleNamespace(
            profile_id=str(self.home.resolve()),
            runner=runner,
            retiring=False,
            retired=False,
            sessions={},
            adopted={},
            pending_stops={},
            native_waiters={},
            waiters={},
        )
        alpha_auth = SimpleNamespace(
            profile_id=str(alpha.resolve()),
            runner=runner,
            retiring=False,
            retired=False,
            sessions={},
            adopted={},
            pending_stops={},
            native_waiters={},
            waiters={},
        )
        authorities.add(self.home, launch_auth, name="default")
        authorities.add(alpha, alpha_auth, name="alpha")
        runner.session_authorities = authorities
        await runner._start_secondary_profile_adapters()

        park_handler = park_profile_verb(runner)
        turn_busy = True
        unserve_calls = 0
        released: list[Path] = []

        async def _fake_join(_authority, _timeout):
            nonlocal unserve_calls
            unserve_calls += 1
            if turn_busy:
                raise TimeoutError("turn still running")

        with patch("gateway.session_runtime_workers.stop_authority_work"), \
                patch("gateway.session_runtime_workers.join_authority_work", side_effect=_fake_join), \
                patch("gateway.session_cron.unbind_owner"), \
                patch("gateway.run_runtime._publish_served_set"), \
                patch("gateway.run_runtime.release_profile_home", side_effect=lambda _r, h: released.append(Path(h))):
            # 1. Initial park fails to settle while turn runs; ownership stays in SessionAuthorities.
            res = await asyncio.to_thread(park_handler, {"name": "alpha"})
            self.assertTrue(res["ownership_retained"])
            self.assertIn("ownership retained", res["error"])
            self.assertNotIn("parked", res)
            self.assertIsNotNone(authorities.for_home(alpha))
            self.assertEqual(released, [])

            # 2. Retry while writer still busy triggers teardown again and still refuses confirmation.
            retry_busy = await asyncio.to_thread(park_handler, {"name": "alpha"})
            self.assertTrue(retry_busy["ownership_retained"])
            self.assertNotIn("parked", retry_busy)
            self.assertEqual(unserve_calls, 2)
            self.assertIsNotNone(authorities.for_home(alpha))
            self.assertEqual(released, [])

            # 3. Once writer finishes (WITHOUT manual registry mutation), retry completes teardown!
            turn_busy = False
            finished = await asyncio.to_thread(park_handler, {"name": "alpha"})
            self.assertEqual(finished["parked"], "alpha")
            self.assertFalse(finished["already_parked"])
            self.assertEqual(unserve_calls, 3)
            self.assertIsNone(authorities.for_home(alpha))
            self.assertEqual([p.resolve() for p in released], [alpha.resolve()])

            # 4. Subsequent park after clean teardown is idempotent.
            already = await asyncio.to_thread(park_handler, {"name": "alpha"})
            self.assertEqual(already["parked"], "alpha")
            self.assertTrue(already["already_parked"])
            self.assertEqual(unserve_calls, 3)


if __name__ == "__main__":
    unittest.main()
