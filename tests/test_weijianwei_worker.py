"""Offline worker tests with fake SDK clients and authentication."""
import base64
import json
import os
import stat
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import weijianwei_worker as worker


def timestamp(day, hour=0):
    return int(datetime(2026, 1, day, hour, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())


class FakeClient:
    def __init__(self, staged_token, replacement=None):
        self.staged_token = Path(staged_token)
        self.replacement = replacement

    async def __aenter__(self):
        if self.replacement is not None:
            self.staged_token.write_bytes(self.replacement)
        return self

    async def __aexit__(self, *args):
        return None


class FakeAuth:
    def __init__(self, fail=False):
        self.fail = fail
        self.login_kwargs = None
        self.saved_path = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def login_qr(self, *, qr_callback, max_wait):
        self.login_kwargs = {"qr_callback": qr_callback, "max_wait": max_wait}
        await qr_callback(
            "https://qr.invalid/image.png?secret=qr-token",
            "https://login.invalid/?secret=login-token",
        )
        if self.fail:
            raise RuntimeError("https://response.invalid/private-token")

    def save_token(self, path):
        self.saved_path = Path(path)
        self.saved_path.write_text('{"fake":"new-token"}', encoding="utf-8")


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.runtime = Path(self.temporary.name)
        (self.runtime / "token.json").write_bytes(b"original-token")

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def refresh_request():
        return {"version": 1, "operation": "refresh", "end_date": "2026-01-31"}

    async def run_refresh(self, client, rows):
        events = []
        opened = []

        def factory(path):
            opened.append(Path(path))
            client.staged_token = Path(path)
            return client

        with patch.object(worker, "fitness_records", new=AsyncMock(return_value=rows)) as fetch:
            with patch.object(worker, "weight_daily", wraps=worker.weight_daily) as daily:
                terminal = await worker.handle_request(
                    self.refresh_request(), self.runtime, events.append,
                    client_factory=factory,
                )
        return terminal, events, opened, fetch, daily

    async def test_refresh_exact_query_sorting_daily_and_staged_token(self):
        client = FakeClient("unused")
        rows = [
            {"time": timestamp(31, 8), "weight": "72"},
            {"time": timestamp(30, 20), "weight": 71},
            {"time": timestamp(30, 8), "weight": 72},
        ]
        terminal, events, opened, fetch, daily = await self.run_refresh(client, rows)
        self.assertTrue(terminal["ok"], terminal)
        self.assertEqual(events, [])
        fetch.assert_awaited_once_with(client, "weight", date(2026, 1, 31), 28)
        daily.assert_called_once()
        self.assertEqual([row["time"] for row in daily.call_args.args[0]],
                         [timestamp(30, 8), timestamp(30, 20), timestamp(31, 8)])
        self.assertEqual(opened[0].parent, self.runtime)
        self.assertNotEqual(opened[0], self.runtime / "token.json")
        self.assertFalse(opened[0].exists())
        self.assertEqual((self.runtime / "token.json").read_bytes(), b"original-token")
        saved = json.loads((self.runtime / "weight_snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual([row["weight"] for row in saved["daily"]], [71, 72])
        self.assertEqual(terminal["result"], {
            "end_date": "2026-01-31",
            "measured_days": 2,
            "latest_date": "2026-01-31",
            "latest_weight": 72,
        })

    async def test_auto_refreshed_staging_token_is_promoted_after_success(self):
        replacement = b"refreshed-token"
        client = FakeClient("unused", replacement=replacement)
        terminal, _, opened, _, _ = await self.run_refresh(client, [])
        self.assertTrue(terminal["ok"])
        client.staged_token = opened[0]
        self.assertEqual((self.runtime / "token.json").read_bytes(), replacement)
        self.assertEqual(stat.S_IMODE((self.runtime / "token.json").stat().st_mode), 0o600)

    async def test_empty_fetch_has_null_latest_fields(self):
        terminal, _, _, _, _ = await self.run_refresh(FakeClient("unused"), [])
        self.assertTrue(terminal["ok"])
        self.assertEqual(terminal["result"]["measured_days"], 0)
        self.assertIsNone(terminal["result"]["latest_date"])
        self.assertIsNone(terminal["result"]["latest_weight"])
        saved = json.loads((self.runtime / "weight_snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["daily"], [])

    async def test_fetch_failure_preserves_token_snapshot_and_redacts_error(self):
        snapshot_path = self.runtime / "weight_snapshot.json"
        snapshot_path.write_text("previous-snapshot", encoding="utf-8")
        secret = "https://api.invalid/private-account?token=secret"
        with patch.object(worker, "fitness_records", new=AsyncMock(side_effect=RuntimeError(secret))):
            terminal = await worker.handle_request(
                self.refresh_request(), self.runtime, lambda event: None,
                client_factory=lambda path: FakeClient(path, replacement=b"must-not-promote"),
            )
        self.assertFalse(terminal["ok"])
        self.assertEqual(terminal["error"]["code"], "refresh_failed")
        self.assertNotIn(secret, repr(terminal))
        self.assertNotIn("private-account", repr(terminal))
        self.assertEqual((self.runtime / "token.json").read_bytes(), b"original-token")
        self.assertEqual(snapshot_path.read_text(encoding="utf-8"), "previous-snapshot")
        self.assertEqual(list(self.runtime.glob("*.tmp")), [])

    async def test_missing_token_is_clean_error_and_does_not_construct_client(self):
        (self.runtime / "token.json").unlink()
        factory = unittest.mock.Mock()
        terminal = await worker.handle_request(
            self.refresh_request(), self.runtime, lambda event: None, client_factory=factory,
        )
        self.assertEqual(terminal["error"]["code"], "not_authenticated")
        factory.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX flock test")
    async def test_cross_process_lock_refusal(self):
        import fcntl

        with (self.runtime / "token.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            terminal = await worker.handle_request(
                self.refresh_request(), self.runtime, lambda event: None,
                client_factory=lambda path: FakeClient(path),
            )
        self.assertEqual(terminal["error"]["code"], "operation_in_progress")

    async def test_login_emits_only_qr_bytes_and_promotes_private_token(self):
        auth = FakeAuth()
        emitted = []
        seen_urls = []

        async def download(url):
            seen_urls.append(url)
            return b"fake-png-bytes"

        terminal = await worker.handle_request(
            {"version": 1, "operation": "login", "max_wait_seconds": 300},
            self.runtime, emitted.append, auth_factory=lambda: auth,
            qr_downloader=download,
        )
        self.assertTrue(terminal["ok"])
        self.assertEqual(auth.login_kwargs["max_wait"], 300)
        self.assertEqual(len(emitted), 1)
        qr = emitted[0]
        self.assertEqual(set(qr), {
            "version", "type", "mime_type", "image_base64", "expires_in_seconds",
        })
        self.assertEqual(base64.b64decode(qr["image_base64"]), b"fake-png-bytes")
        self.assertEqual(qr["expires_in_seconds"], 300)
        self.assertEqual((self.runtime / "token.json").read_text(encoding="utf-8"),
                         '{"fake":"new-token"}')
        self.assertNotEqual(auth.saved_path, self.runtime / "token.json")
        self.assertFalse(auth.saved_path.exists())
        combined = repr(emitted) + repr(terminal)
        self.assertNotIn("https://", combined)
        self.assertNotIn("qr-token", combined)
        self.assertNotIn("login-token", combined)
        self.assertTrue(seen_urls[0].startswith("https://"))

    async def test_login_failure_preserves_existing_token_and_never_emits_urls(self):
        auth = FakeAuth(fail=True)
        emitted = []

        async def download(url):
            return b"png"

        terminal = await worker.handle_request(
            {"version": 1, "operation": "login", "max_wait_seconds": 10},
            self.runtime, emitted.append, auth_factory=lambda: auth,
            qr_downloader=download,
        )
        self.assertEqual(terminal["error"]["code"], "login_failed")
        self.assertEqual((self.runtime / "token.json").read_bytes(), b"original-token")
        self.assertNotIn("https://", repr(emitted) + repr(terminal))
        self.assertEqual(list(self.runtime.glob("*.tmp")), [])

    async def test_invalid_https_qr_url_fails_before_any_network_client(self):
        with self.assertRaises(worker.WorkerError) as caught:
            await worker._download_qr_image("http://qr.invalid/private")
        self.assertEqual(caught.exception.code, "qr_invalid_response")

    async def test_invalid_and_oversized_qr_are_sanitized(self):
        async def oversized(url):
            return b"x" * (worker.MAX_QR_BYTES + 1)

        terminal = await worker.handle_request(
            {"version": 1, "operation": "login", "max_wait_seconds": 300},
            self.runtime, lambda event: None, auth_factory=lambda: FakeAuth(),
            qr_downloader=oversized,
        )
        self.assertEqual(terminal["error"]["code"], "qr_too_large")

    async def test_request_validation_rejects_extra_or_bad_fields(self):
        for request in (
            None,
            {"version": 1, "operation": "unknown"},
            {**self.refresh_request(), "extra": "discard"},
            {**self.refresh_request(), "end_date": "01-31-2026"},
            {"version": 1, "operation": "login", "max_wait_seconds": 301},
        ):
            terminal = await worker.handle_request(request, self.runtime, lambda event: None)
            self.assertEqual(terminal["error"]["code"], "invalid_request")


if __name__ == "__main__":
    unittest.main()
