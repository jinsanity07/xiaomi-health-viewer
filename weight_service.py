"""Python 3.10-compatible parent service for the isolated weight worker.

This module deliberately imports neither the Xiaomi SDK nor xiaomi_health. It is
safe to import from the macAPP Python 3.10 portal without provisioning mi-fitness.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import math
import os
import signal
from datetime import date
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Optional, Union

Pathish = Union[str, os.PathLike]
SubprocessFactory = Callable[..., Any]

MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_STDOUT_BYTES = 4 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_QR_BYTES = 1024 * 1024
REFRESH_TIMEOUT_SECONDS = 60.0
LOGIN_TIMEOUT_SECONDS = 330.0

ERROR_MESSAGES = {
    "invalid_request": "The worker request is invalid.",
    "runtime_dir_unavailable": "The runtime directory is not configured.",
    "operation_in_progress": "Another weight operation is already in progress.",
    "not_authenticated": "Xiaomi authentication is required.",
    "refresh_failed": "The weight refresh failed.",
    "refresh_timeout": "The weight refresh timed out.",
    "login_failed": "Xiaomi QR login failed.",
    "login_timeout": "Xiaomi QR login timed out.",
    "qr_download_failed": "The QR image could not be downloaded.",
    "qr_invalid_response": "The QR image response was invalid.",
    "qr_too_large": "The QR image exceeded the size limit.",
    "snapshot_write_failed": "The weight snapshot could not be saved.",
    "internal_error": "The worker could not complete the operation.",
    "worker_missing": "The provisioned Python 3.12 worker interpreter is missing.",
    "protocol_error": "The worker returned an invalid protocol response.",
    "worker_failed": "The weight worker exited unsuccessfully.",
}


class WeightServiceError(Exception):
    """A stable, sanitized service error suitable for a Gradio callback."""

    def __init__(self, code: str):
        self.code = code if code in ERROR_MESSAGES else "internal_error"
        self.message = ERROR_MESSAGES[self.code]
        super().__init__(self.message)

    def as_event(self) -> dict[str, Any]:
        return {
            "version": 1,
            "type": "result",
            "ok": False,
            "error": {"code": self.code, "message": self.message},
        }


class WeightService:
    """Run refresh and login operations through the isolated Python 3.12 worker.

    ``refresh`` returns the successful result object or raises
    :class:`WeightServiceError`. ``login`` yields QR and terminal protocol events;
    operational failures are yielded as terminal error events. QR events include
    both ``image_base64`` and decoded ``image_bytes`` for UI convenience.
    """

    def __init__(
        self,
        runtime_dir: Optional[Pathish] = None,
        *,
        worker_python: Optional[Pathish] = None,
        subprocess_factory: Optional[SubprocessFactory] = None,
    ) -> None:
        self._configured_runtime_dir = Path(runtime_dir) if runtime_dir is not None else None
        self._configured_worker_python = Path(worker_python) if worker_python is not None else None
        self._subprocess_factory = subprocess_factory
        self._operation_lock = asyncio.Lock()
        self._terminate_grace_seconds = 2.0

    @property
    def runtime_dir(self) -> Path:
        """Resolve runtime state lazily; no directories are created by the parent."""
        if self._configured_runtime_dir is not None:
            return self._configured_runtime_dir
        configured = os.environ.get("WEIJIANWEI_RUNTIME_DIR", "").strip()
        if configured:
            return Path(configured)
        try:
            from timeith.path_config import DATA_DIR
        except (ImportError, ModuleNotFoundError) as exc:
            raise WeightServiceError("runtime_dir_unavailable") from exc
        return DATA_DIR / ".runtime" / "weijianwei"

    @property
    def snapshot_path(self) -> Path:
        return self.runtime_dir / "weight_snapshot.json"

    def _worker_python(self) -> Path:
        candidate = self._configured_worker_python
        if candidate is None:
            override = os.environ.get("WEIJIANWEI_WORKER_PYTHON", "").strip()
            if override:
                candidate = Path(override)
        if candidate is None:
            utility_dir = Path(__file__).resolve().parent
            candidate = utility_dir / ".venv" / (
                "Scripts/python.exe" if os.name == "nt" else "bin/python"
            )
        try:
            available = candidate.is_file()
        except OSError as exc:
            raise WeightServiceError("worker_missing") from exc
        if not available:
            raise WeightServiceError("worker_missing")
        return candidate

    async def _acquire_shared(self) -> None:
        if self._operation_lock.locked():
            raise WeightServiceError("operation_in_progress")
        await self._operation_lock.acquire()

    def _release(self) -> None:
        if self._operation_lock.locked():
            self._operation_lock.release()

    @staticmethod
    def _end_date(value: str) -> str:
        if not isinstance(value, str):
            raise WeightServiceError("invalid_request")
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise WeightServiceError("invalid_request") from exc
        if parsed.isoformat() != value:
            raise WeightServiceError("invalid_request")
        return value

    @staticmethod
    def _max_wait(value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 300:
            raise WeightServiceError("invalid_request")
        return value

    async def refresh(self, end_date: str) -> dict[str, Any]:
        """Refresh a 28-day snapshot and return its compact result summary."""
        request = {
            "version": 1,
            "operation": "refresh",
            "end_date": self._end_date(end_date),
        }
        await self._acquire_shared()
        try:
            events = self._run_worker(request, REFRESH_TIMEOUT_SECONDS, allow_qr=False)
            try:
                async for event in events:
                    if event.get("ok") is False:
                        raise WeightServiceError(event["error"]["code"])
                    return event["result"]
            finally:
                await events.aclose()
            raise WeightServiceError("protocol_error")
        finally:
            self._release()

    async def login(self, max_wait_seconds: int = 300) -> AsyncGenerator[dict[str, Any], None]:
        """Yield QR events and exactly one terminal login result event."""
        acquired = False
        worker_events = None
        try:
            request = {
                "version": 1,
                "operation": "login",
                "max_wait_seconds": self._max_wait(max_wait_seconds),
            }
            await self._acquire_shared()
            acquired = True
            worker_events = self._run_worker(request, LOGIN_TIMEOUT_SECONDS, allow_qr=True)
            async for event in worker_events:
                yield event
        except WeightServiceError as exc:
            yield exc.as_event()
        finally:
            if worker_events is not None:
                await worker_events.aclose()
            if acquired:
                self._release()

    async def _spawn(self, argv: list[str], environment: dict[str, str], timeout: float):
        kwargs = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": environment,
            "start_new_session": os.name != "nt",
            "limit": MAX_RESPONSE_BYTES + 1,
        }
        factory = self._subprocess_factory or asyncio.create_subprocess_exec
        try:
            return await asyncio.wait_for(factory(*argv, **kwargs), timeout=timeout)
        except asyncio.TimeoutError:
            raise
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError) as exc:
            raise WeightServiceError("worker_missing") from exc

    async def _run_worker(
        self,
        request: dict[str, Any],
        timeout: float,
        *,
        allow_qr: bool,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Spawn, communicate, validate, and always reap one worker process."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        process = None
        stderr_task = None
        real_subprocess = self._subprocess_factory is None

        def remaining() -> float:
            seconds = deadline - loop.time()
            if seconds <= 0:
                raise asyncio.TimeoutError
            return seconds

        try:
            worker_python = self._worker_python()
            worker_script = Path(__file__).with_name("weijianwei_worker.py")
            # Keep this argv fixed: configuration crosses only through env/stdin.
            argv = [str(worker_python), str(worker_script)]
            environment = os.environ.copy()
            environment["WEIJIANWEI_RUNTIME_DIR"] = str(self.runtime_dir)
            process = await self._spawn(argv, environment, remaining())
            if process.stdin is None or process.stdout is None:
                raise WeightServiceError("protocol_error")
            if process.stderr is not None:
                stderr_task = asyncio.create_task(self._drain_stderr(process.stderr))

            payload = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
            if len(payload) > MAX_REQUEST_BYTES:
                raise WeightServiceError("invalid_request")
            try:
                process.stdin.write(payload)
                await asyncio.wait_for(process.stdin.drain(), timeout=remaining())
                process.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                # The terminal protocol error or exit status below is authoritative.
                pass

            terminal = None
            total_stdout = 0
            qr_seen = False
            while True:
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining())
                except (ValueError, asyncio.LimitOverrunError) as exc:
                    raise WeightServiceError("protocol_error") from exc
                if not line:
                    break
                total_stdout += len(line)
                if len(line) > MAX_RESPONSE_BYTES or total_stdout > MAX_STDOUT_BYTES:
                    raise WeightServiceError("protocol_error")
                event = self._decode_event(line)
                if event["type"] == "qr":
                    if not allow_qr or terminal is not None or qr_seen:
                        raise WeightServiceError("protocol_error")
                    qr_seen = True
                    yield self._public_qr(event)
                    continue
                if terminal is not None:
                    raise WeightServiceError("protocol_error")
                terminal = event
                break

            if terminal is not None:
                try:
                    extra = await asyncio.wait_for(
                        process.stdout.read(MAX_RESPONSE_BYTES + 1), timeout=remaining()
                    )
                except (ValueError, asyncio.LimitOverrunError) as exc:
                    raise WeightServiceError("protocol_error") from exc
                if extra.strip() or len(extra) > MAX_RESPONSE_BYTES:
                    raise WeightServiceError("protocol_error")
            return_code = await asyncio.wait_for(process.wait(), timeout=remaining())
            if return_code != 0:
                raise WeightServiceError("worker_failed")
            if terminal is None:
                raise WeightServiceError("protocol_error")
            yield self._public_terminal(terminal, request["operation"])
        except asyncio.TimeoutError as exc:
            code = "login_timeout" if request["operation"] == "login" else "refresh_timeout"
            raise WeightServiceError(code) from exc
        finally:
            if process is not None:
                await self._reap(process, real_subprocess)
            if stderr_task is not None:
                stderr_task.cancel()
                try:
                    await stderr_task
                except (asyncio.CancelledError, Exception):
                    pass

    @staticmethod
    async def _drain_stderr(stream: Any) -> None:
        """Continuously drain stderr while retaining only a bounded throwaway tail."""
        retained = bytearray()
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                return
            if len(retained) < MAX_STDERR_BYTES:
                retained.extend(chunk[: MAX_STDERR_BYTES - len(retained)])
        # Deliberately no logging: SDK stderr may contain URLs or account data.

    @staticmethod
    def _decode_event(line: bytes) -> dict[str, Any]:
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WeightServiceError("protocol_error") from exc
        if (
            not isinstance(event, dict)
            or event.get("version") != 1
            or event.get("type") not in {"qr", "result"}
        ):
            raise WeightServiceError("protocol_error")
        return event

    @staticmethod
    def _public_qr(event: dict[str, Any]) -> dict[str, Any]:
        if (
            event.get("mime_type") != "image/png"
            or not isinstance(event.get("image_base64"), str)
            or isinstance(event.get("expires_in_seconds"), bool)
            or not isinstance(event.get("expires_in_seconds"), int)
            or not 1 <= event["expires_in_seconds"] <= 300
        ):
            raise WeightServiceError("protocol_error")
        try:
            image = base64.b64decode(event["image_base64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WeightServiceError("protocol_error") from exc
        if not image or len(image) > MAX_QR_BYTES:
            raise WeightServiceError("protocol_error")
        # Whitelist fields so even a compromised worker cannot forward URLs.
        return {
            "version": 1,
            "type": "qr",
            "mime_type": "image/png",
            "image_base64": event["image_base64"],
            "image_bytes": image,
            "expires_in_seconds": event["expires_in_seconds"],
        }

    @staticmethod
    def _public_terminal(event: dict[str, Any], operation: str) -> dict[str, Any]:
        if not isinstance(event.get("ok"), bool):
            raise WeightServiceError("protocol_error")
        if event["ok"] is False:
            error = event.get("error")
            if not isinstance(error, dict) or error.get("code") not in ERROR_MESSAGES:
                raise WeightServiceError("protocol_error")
            code = error["code"]
            return WeightServiceError(code).as_event()
        result = event.get("result")
        if not isinstance(result, dict):
            raise WeightServiceError("protocol_error")
        if operation == "login":
            return {"version": 1, "type": "result", "ok": True, "result": {}}
        if (
            not isinstance(result.get("end_date"), str)
            or isinstance(result.get("measured_days"), bool)
            or not isinstance(result.get("measured_days"), int)
            or not 0 <= result["measured_days"] <= 28
            or not (result.get("latest_date") is None or isinstance(result.get("latest_date"), str))
        ):
            raise WeightServiceError("protocol_error")
        weight = result.get("latest_weight")
        if weight is not None and (
            isinstance(weight, bool)
            or not isinstance(weight, (int, float))
            or not math.isfinite(weight)
            or weight <= 0
        ):
            raise WeightServiceError("protocol_error")
        return {
            "version": 1,
            "type": "result",
            "ok": True,
            "result": {
                "end_date": result["end_date"],
                "measured_days": result["measured_days"],
                "latest_date": result["latest_date"],
                "latest_weight": weight,
            },
        }

    async def _reap(self, process: Any, real_subprocess: bool) -> None:
        """Terminate the process group on abandonment, then kill and reap if needed."""
        if process.returncode is not None:
            await process.wait()
            return
        try:
            if real_subprocess and os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            else:
                process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=self._terminate_grace_seconds)
            return
        except asyncio.TimeoutError:
            pass
        try:
            if real_subprocess and os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
