"""Offline tests for the parent portal's JogLog running-status probe."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

import portal_status


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _limit):
        return self.payload


class FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload or json.dumps({"utilities": []}).encode("utf-8")
        self.error = error
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return FakeResponse(self.payload)


def _request(session_id="session-token"):
    cookies = {} if session_id is None else {"session_id": session_id}
    return SimpleNamespace(request=SimpleNamespace(cookies=cookies))


class PortalStatusTests(unittest.TestCase):
    def test_running_joglog_entry_is_true(self):
        opener = FakeOpener(
            json.dumps(
                {
                    "utilities": [
                        {"key": "other", "status": "running"},
                        {"key": "joglog", "status": "running", "runtime": "in_process"},
                    ]
                }
            ).encode("utf-8")
        )
        with mock.patch.dict(os.environ, {"MACAPP_PORTAL_URL": "http://127.0.0.1:8095/"}):
            self.assertTrue(portal_status.joglog_is_running(_request(), opener=opener))

        request, timeout = opener.calls[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8095/api/utilities/status")
        self.assertEqual(request.get_header("Cookie"), "session_id=session-token")
        self.assertEqual(timeout, portal_status.STATUS_TIMEOUT_SECONDS)

    def test_stopped_starting_and_error_states_are_false(self):
        for status in ("stopped", "starting", "stopping", "error", "unknown"):
            with self.subTest(status=status):
                opener = FakeOpener(
                    json.dumps(
                        {"utilities": [{"key": "joglog", "status": status}]}
                    ).encode("utf-8")
                )
                self.assertFalse(portal_status.joglog_is_running(_request(), opener=opener))

    def test_missing_cookie_never_calls_portal(self):
        opener = FakeOpener()
        self.assertFalse(portal_status.joglog_is_running(_request(None), opener=opener))
        self.assertEqual(opener.calls, [])

    def test_auth_network_and_json_failures_are_false(self):
        errors = (
            HTTPError("http://portal", 401, "unauthorized", {}, None),
            OSError("offline"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                opener = FakeOpener(error=error)
                self.assertFalse(portal_status.joglog_is_running(_request(), opener=opener))

        for payload in (b"not-json", b"[]", b'{"utilities": {}}'):
            with self.subTest(payload=payload):
                opener = FakeOpener(payload)
                self.assertFalse(portal_status.joglog_is_running(_request(), opener=opener))

    def test_proxy_handler_is_disabled_for_status_request(self):
        response = FakeResponse(b'{"utilities": []}')

        class ContextOpener:
            def open(self, _request, timeout):
                return response

        with mock.patch.object(
            portal_status, "build_opener", return_value=ContextOpener()
        ) as build:
            portal_status.joglog_is_running(_request())

        handler = build.call_args.args[0]
        self.assertIsInstance(handler, portal_status.ProxyHandler)
        self.assertEqual(handler.proxies, {})

    def test_invalid_portal_url_falls_back_to_local_default(self):
        for value in ("file:///tmp/status", "https://user:pass@example.test", "not a url"):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {"MACAPP_PORTAL_URL": value}
            ):
                self.assertEqual(portal_status.portal_base_url(), portal_status.DEFAULT_PORTAL_URL)


if __name__ == "__main__":
    unittest.main()
