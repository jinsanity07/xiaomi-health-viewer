"""Offline parent-service tests using an injectable fake subprocess transport."""
import ast
import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import weight_service as service_module
from weight_service import WeightService, WeightServiceError


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, output=b"", *, eof=True, hang=False, ignore_terminate=False, pid=424242):
        self.stdin = FakeStdin()
        self.stdout = asyncio.StreamReader(limit=service_module.MAX_RESPONSE_BYTES + 1)
        if output:
            self.stdout.feed_data(output)
        if eof:
            self.stdout.feed_eof()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(b"https://stderr.invalid/?token=private-stderr")
        self.stderr.feed_eof()
        self.returncode = None
        self.pid = pid
        self.hang = hang
        self.ignore_terminate = ignore_terminate
        self.done = asyncio.Event()
        self.terminated = False
        self.killed = False

    async def wait(self):
        if self.returncode is None:
            if self.hang:
                await self.done.wait()
            else:
                self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.ignore_terminate:
            self.returncode = -15
            self.done.set()

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.done.set()


def success_result(operation="refresh"):
    result = {} if operation == "login" else {
        "end_date": "2026-01-31",
        "measured_days": 1,
        "latest_date": "2026-01-31",
        "latest_weight": 72.5,
    }
    return {"version": 1, "type": "result", "ok": True, "result": result}


def jsonl(event):
    return json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.runtime = Path(self.temporary.name)
        self.worker_python = Path(sys.executable)
        self.processes = []
        self.calls = []
        self.factory_started = asyncio.Event()

    def tearDown(self):
        self.temporary.cleanup()

    def make_service(self, process):
        self.processes.append(process)

        async def factory(*argv, **kwargs):
            self.calls.append((argv, kwargs))
            self.factory_started.set()
            return process

        return WeightService(
            self.runtime, worker_python=self.worker_python, subprocess_factory=factory,
        )

    def assert_sanitized(self, value):
        text = repr(value)
        self.assertNotIn("private-stderr", text)
        self.assertNotIn("private-token", text)
        self.assertNotIn("https://", text)

    async def test_refresh_fixed_argv_request_environment_and_result(self):
        process = FakeProcess(jsonl(success_result()))
        service = self.make_service(process)
        result = await service.refresh("2026-01-31")
        self.assertEqual(result, success_result()["result"])
        self.assertTrue(process.stdin.closed)
        request = json.loads(process.stdin.data.decode("utf-8"))
        self.assertEqual(request, {
            "version": 1, "operation": "refresh", "end_date": "2026-01-31",
        })
        argv, kwargs = self.calls[0]
        self.assertEqual(list(argv), [
            str(self.worker_python),
            str(Path(service_module.__file__).with_name("weijianwei_worker.py")),
        ])
        self.assertEqual(kwargs["stdin"], asyncio.subprocess.PIPE)
        self.assertEqual(kwargs["stdout"], asyncio.subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], asyncio.subprocess.PIPE)
        self.assertEqual(kwargs["start_new_session"], os.name != "nt")
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["env"]["WEIJIANWEI_RUNTIME_DIR"], str(self.runtime))
        self.assertNotIn("uv", argv[0])

    async def test_login_yields_json_safe_qr_without_bytes_urls_or_stderr(self):
        qr = {
            "version": 1,
            "type": "qr",
            "mime_type": "image/png",
            "image_base64": base64.b64encode(b"png").decode("ascii"),
            "expires_in_seconds": 300,
            "qr_image_url": "https://qr.invalid/private-token",
            "login_url": "https://login.invalid/private-token",
        }
        process = FakeProcess(jsonl(qr) + jsonl(success_result("login")))
        service = self.make_service(process)
        events = [event async for event in service.login()]
        self.assertEqual(len(events), 2)
        self.assertNotIn("image_bytes", events[0])
        self.assertEqual(events[0]["image_base64"], base64.b64encode(b"png").decode("ascii"))
        json.dumps(events)
        self.assertNotIn("qr_image_url", events[0])
        self.assertNotIn("login_url", events[0])
        self.assertTrue(events[1]["ok"])
        self.assert_sanitized(events)

    async def test_missing_interpreter_is_clean_for_refresh_and_login(self):
        async def factory(*args, **kwargs):
            self.fail("subprocess must not be created")

        service = WeightService(
            self.runtime,
            worker_python=self.runtime / "missing-python",
            subprocess_factory=factory,
        )
        with self.assertRaises(WeightServiceError) as caught:
            await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "worker_missing")
        events = [event async for event in service.login()]
        self.assertEqual(events[0]["error"]["code"], "worker_missing")

    async def test_malformed_jsonl_is_protocol_error(self):
        process = FakeProcess(b'{"version":1,broken\n')
        service = self.make_service(process)
        with self.assertRaises(WeightServiceError) as caught:
            await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "protocol_error")

    async def test_oversized_jsonl_is_bounded_protocol_error(self):
        process = FakeProcess(b'"' + b"x" * (service_module.MAX_RESPONSE_BYTES + 10) + b'"\n')
        service = self.make_service(process)
        with self.assertRaises(WeightServiceError) as caught:
            await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "protocol_error")

    async def test_worker_error_and_stderr_are_redacted(self):
        event = {
            "version": 1,
            "type": "result",
            "ok": False,
            "error": {
                "code": "refresh_failed",
                "message": "https://api.invalid/?token=private-token",
            },
        }
        process = FakeProcess(jsonl(event))
        service = self.make_service(process)
        with self.assertRaises(WeightServiceError) as caught:
            await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "refresh_failed")
        self.assertEqual(str(caught.exception), service_module.ERROR_MESSAGES["refresh_failed"])
        self.assert_sanitized(str(caught.exception))

    async def test_shared_lock_is_nonblocking_and_cancel_reaps_process(self):
        process = FakeProcess(eof=False, hang=True)
        service = self.make_service(process)
        first = asyncio.create_task(service.refresh("2026-01-31"))
        await asyncio.wait_for(self.factory_started.wait(), timeout=1)
        with self.assertRaises(WeightServiceError) as caught:
            await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "operation_in_progress")
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertTrue(process.terminated or process.killed)
        self.assertIsNotNone(process.returncode)
        # A new operation can acquire the same service lock immediately.
        second_process = FakeProcess(jsonl(success_result()))

        async def second_factory(*argv, **kwargs):
            return second_process

        service._subprocess_factory = second_factory
        self.assertEqual((await service.refresh("2026-01-31"))["measured_days"], 1)

    async def test_refresh_timeout_terminates_and_reaps(self):
        process = FakeProcess(eof=False, hang=True)
        service = self.make_service(process)
        with patch.object(service_module, "REFRESH_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(WeightServiceError) as caught:
                await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "refresh_timeout")
        self.assertTrue(process.terminated or process.killed)
        self.assertIsNotNone(process.returncode)

    async def test_subprocess_creation_timeout_is_not_misreported_as_missing(self):
        async def hanging_factory(*args, **kwargs):
            await asyncio.Event().wait()

        service = WeightService(
            self.runtime, worker_python=self.worker_python,
            subprocess_factory=hanging_factory,
        )
        with patch.object(service_module, "REFRESH_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(WeightServiceError) as caught:
                await service.refresh("2026-01-31")
        self.assertEqual(caught.exception.code, "refresh_timeout")

    async def test_login_timeout_is_terminal_sanitized_event(self):
        process = FakeProcess(eof=False, hang=True)
        service = self.make_service(process)
        with patch.object(service_module, "LOGIN_TIMEOUT_SECONDS", 0.01):
            events = [event async for event in service.login()]
        self.assertEqual(events[-1]["error"]["code"], "login_timeout")
        self.assertTrue(process.terminated or process.killed)
        self.assert_sanitized(events)

    async def test_closing_login_generator_after_qr_kills_and_reaps(self):
        qr = {
            "version": 1,
            "type": "qr",
            "mime_type": "image/png",
            "image_base64": base64.b64encode(b"png").decode("ascii"),
            "expires_in_seconds": 300,
        }
        process = FakeProcess(jsonl(qr), eof=False, hang=True)
        service = self.make_service(process)
        events = service.login()
        first = await events.__anext__()
        self.assertEqual(first["type"], "qr")
        await events.aclose()
        self.assertTrue(process.terminated or process.killed)
        self.assertIsNotNone(process.returncode)

    async def test_process_group_escalates_to_sigkill(self):
        process = FakeProcess(eof=False, hang=True, ignore_terminate=True)
        service = self.make_service(process)
        service._terminate_grace_seconds = 0.001
        signals = []

        def killpg(pid, sig):
            signals.append((pid, sig))
            if sig == service_module.signal.SIGKILL:
                process.kill()

        with patch.object(service_module.os, "killpg", side_effect=killpg):
            await service._reap(process, True)
        self.assertEqual([item[1] for item in signals], [
            service_module.signal.SIGTERM, service_module.signal.SIGKILL,
        ])
        self.assertTrue(process.killed)
        self.assertEqual(process.returncode, -9)

    async def test_lazy_runtime_dir_resolution_and_environment_override(self):
        service = WeightService(worker_python=self.worker_python)
        with patch.dict(os.environ, {"WEIJIANWEI_RUNTIME_DIR": str(self.runtime)}):
            self.assertEqual(service.runtime_dir, self.runtime)
            self.assertEqual(service.snapshot_path, self.runtime / "weight_snapshot.json")

    def test_parent_source_is_python_310_syntax_and_has_no_sdk_import(self):
        source = Path(service_module.__file__).read_text(encoding="utf-8")
        ast.parse(source, filename=service_module.__file__, feature_version=(3, 10))
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertNotIn("mi_fitness", imported)
        self.assertNotIn("xiaomi_health", imported)
        self.assertNotIn("gradio", imported)


if __name__ == "__main__":
    unittest.main()
