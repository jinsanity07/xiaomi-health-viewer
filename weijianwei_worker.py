"""Isolated Python 3.12 Xiaomi worker speaking bounded JSON Lines on stdio."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import shutil
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from weight_snapshot import SNAPSHOT_DAYS, build_snapshot, write_snapshot_atomic
from xiaomi_health import fitness_records, weight_daily

MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_QR_BYTES = 1024 * 1024
QR_DOWNLOAD_TIMEOUT_SECONDS = 10.0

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
}

Emit = Callable[[dict[str, Any]], None]
QrDownloader = Callable[[str], Awaitable[bytes]]


class WorkerError(Exception):
    """An error whose public code and message are fixed and sanitized."""

    def __init__(self, code: str):
        self.code = code
        self.message = ERROR_MESSAGES[code]
        super().__init__(self.message)


def error_event(code: str) -> dict[str, Any]:
    safe_code = code if code in ERROR_MESSAGES else "internal_error"
    return {
        "version": 1,
        "type": "result",
        "ok": False,
        "error": {"code": safe_code, "message": ERROR_MESSAGES[safe_code]},
    }


def success_event(result: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "type": "result", "ok": True, "result": result}


def _parse_end_date(value: Any) -> date:
    if not isinstance(value, str):
        raise WorkerError("invalid_request")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise WorkerError("invalid_request") from exc
    if parsed.isoformat() != value:
        raise WorkerError("invalid_request")
    return parsed


def _validate_request(request: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(request, dict) or request.get("version") != 1:
        raise WorkerError("invalid_request")
    operation = request.get("operation")
    if operation == "refresh":
        if set(request) != {"version", "operation", "end_date"}:
            raise WorkerError("invalid_request")
        end_date = _parse_end_date(request.get("end_date"))
        return operation, {"end_date": end_date}
    if operation == "login":
        if set(request) != {"version", "operation", "max_wait_seconds"}:
            raise WorkerError("invalid_request")
        max_wait = request.get("max_wait_seconds")
        if isinstance(max_wait, bool) or not isinstance(max_wait, int) or not 1 <= max_wait <= 300:
            raise WorkerError("invalid_request")
        return operation, {"max_wait_seconds": max_wait}
    raise WorkerError("invalid_request")


@contextlib.contextmanager
def _exclusive_lock(path: Path):
    """Hold a nonblocking cross-process lock for the complete operation."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            lock_stream = os.fdopen(descriptor, "r+b", closefd=False)
            lock_stream.write(b"\0")
            lock_stream.flush()
            lock_stream.seek(0)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                lock_stream.close()
                raise WorkerError("operation_in_progress") from exc
        else:
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise WorkerError("operation_in_progress") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _staging_path(runtime_dir: Path, name: str) -> Path:
    """Pre-create a private staging file so SDK writes retain mode 0600."""
    path = runtime_dir / f".{name}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)
    return path


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _promote(staging: Path, destination: Path) -> None:
    os.chmod(staging, 0o600)
    _fsync_file(staging)
    os.replace(staging, destination)


async def _download_qr_image(url: str) -> bytes:
    """Download only the SDK-provided HTTPS PNG, without following redirects."""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise WorkerError("qr_invalid_response")
        # Accessing port validates it; fragments and userinfo are never sent.
        parsed.port
    except (ValueError, UnicodeError) as exc:
        raise WorkerError("qr_invalid_response") from exc

    try:
        import httpx

        timeout = httpx.Timeout(QR_DOWNLOAD_TIMEOUT_SECONDS)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise WorkerError("qr_download_failed")
                content_type = response.headers.get("content-type", "").split(";", 1)[0]
                if content_type.strip().lower() != "image/png":
                    raise WorkerError("qr_invalid_response")
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                    except ValueError as exc:
                        raise WorkerError("qr_invalid_response") from exc
                    if declared_size < 0:
                        raise WorkerError("qr_invalid_response")
                    if declared_size > MAX_QR_BYTES:
                        raise WorkerError("qr_too_large")
                image = bytearray()
                async for chunk in response.aiter_bytes():
                    image.extend(chunk)
                    if len(image) > MAX_QR_BYTES:
                        raise WorkerError("qr_too_large")
                if not image:
                    raise WorkerError("qr_invalid_response")
                return bytes(image)
    except WorkerError:
        raise
    except Exception as exc:
        raise WorkerError("qr_download_failed") from exc


async def _login(
    runtime_dir: Path,
    max_wait_seconds: int,
    emit: Emit,
    auth_factory: Callable[[], Any] | None,
    qr_downloader: QrDownloader | None,
) -> dict[str, Any]:
    if auth_factory is None:
        from mi_fitness import XiaomiAuth

        auth_factory = XiaomiAuth
    if qr_downloader is None:
        qr_downloader = _download_qr_image

    staging = _staging_path(runtime_dir, "token.json")
    try:
        async def on_qr(qr_image_url: str, login_url: str) -> None:
            try:
                if not isinstance(qr_image_url, str):
                    raise WorkerError("qr_invalid_response")
                image = await qr_downloader(qr_image_url)
                if not image:
                    raise WorkerError("qr_invalid_response")
                if len(image) > MAX_QR_BYTES:
                    raise WorkerError("qr_too_large")
                emit({
                    "version": 1,
                    "type": "qr",
                    "mime_type": "image/png",
                    "image_base64": base64.b64encode(image).decode("ascii"),
                    "expires_in_seconds": max_wait_seconds,
                })
            finally:
                # Neither SDK URL is logged, returned, nor retained by this worker.
                del qr_image_url, login_url

        try:
            async with auth_factory() as auth:
                await auth.login_qr(qr_callback=on_qr, max_wait=max_wait_seconds)
                auth.save_token(staging)
                os.chmod(staging, 0o600)
                _fsync_file(staging)
        except WorkerError:
            raise
        except Exception as exc:
            raise WorkerError("login_failed") from exc
        _promote(staging, runtime_dir / "token.json")
        return {}
    finally:
        staging.unlink(missing_ok=True)


async def _refresh(
    runtime_dir: Path,
    end_date: date,
    client_factory: Callable[[Path], Any] | None,
) -> dict[str, Any]:
    token = runtime_dir / "token.json"
    if not token.is_file():
        raise WorkerError("not_authenticated")
    if client_factory is None:
        from mi_fitness import MiHealthClient

        client_factory = MiHealthClient.from_token

    staging_token = _staging_path(runtime_dir, "token.json")
    staging_snapshot = _staging_path(runtime_dir, "weight_snapshot.json")
    try:
        try:
            with token.open("rb") as source, staging_token.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=64 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
            os.chmod(staging_token, 0o600)
        except OSError as exc:
            raise WorkerError("not_authenticated") from exc

        try:
            async with client_factory(staging_token) as client:
                rows = await asyncio.wait_for(
                    fitness_records(client, "weight", end_date, SNAPSHOT_DAYS),
                    timeout=45,
                )
            ordered = sorted(rows, key=lambda row: int(row["time"]))
            daily_rows = weight_daily(ordered)
            snapshot = build_snapshot(daily_rows, end_date)
            write_snapshot_atomic(snapshot, staging_snapshot)
        except WorkerError:
            raise
        except asyncio.TimeoutError as exc:
            raise WorkerError("refresh_timeout") from exc
        except Exception as exc:
            if type(exc).__name__ in {"AuthError", "TokenExpiredError"}:
                raise WorkerError("not_authenticated") from exc
            raise WorkerError("refresh_failed") from exc

        # Both files remain staged until fetch, normalization, and writing succeed.
        _promote(staging_token, token)
        try:
            _promote(staging_snapshot, runtime_dir / "weight_snapshot.json")
        except OSError as exc:
            raise WorkerError("snapshot_write_failed") from exc

        daily = snapshot["daily"]
        latest = daily[-1] if daily else None
        return {
            "end_date": end_date.isoformat(),
            "measured_days": len(daily),
            "latest_date": latest["date"] if latest else None,
            "latest_weight": latest["weight"] if latest else None,
        }
    finally:
        staging_token.unlink(missing_ok=True)
        staging_snapshot.unlink(missing_ok=True)


async def handle_request(
    request: Any,
    runtime_dir: Path,
    emit: Emit,
    *,
    client_factory: Callable[[Path], Any] | None = None,
    auth_factory: Callable[[], Any] | None = None,
    qr_downloader: QrDownloader | None = None,
) -> dict[str, Any]:
    """Execute one request and return its terminal event; QR events use emit."""
    try:
        operation, arguments = _validate_request(request)
        runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(runtime_dir, 0o700)
        with _exclusive_lock(runtime_dir / "token.lock"):
            if operation == "refresh":
                result = await _refresh(runtime_dir, arguments["end_date"], client_factory)
            else:
                result = await _login(
                    runtime_dir,
                    arguments["max_wait_seconds"],
                    emit,
                    auth_factory,
                    qr_downloader,
                )
        return success_event(result)
    except WorkerError as exc:
        return error_event(exc.code)
    except Exception:
        return error_event("internal_error")


def _read_request() -> dict[str, Any]:
    stream = sys.stdin.buffer
    line = stream.readline(MAX_REQUEST_BYTES + 1)
    if not line or len(line) > MAX_REQUEST_BYTES:
        raise WorkerError("invalid_request")
    # The protocol is exactly one JSON object line followed by EOF.
    if stream.read(MAX_REQUEST_BYTES + 1):
        raise WorkerError("invalid_request")
    try:
        request = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerError("invalid_request") from exc
    if not isinstance(request, dict):
        raise WorkerError("invalid_request")
    return request


def _emit(event: dict[str, Any], stream: Any = None) -> None:
    output = stream if stream is not None else sys.stdout
    payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    encoded = (payload + "\n").encode("utf-8")
    if len(encoded) > MAX_RESPONSE_BYTES:
        raise WorkerError("internal_error")
    output.buffer.write(encoded)
    output.flush()


def main() -> int:
    os.umask(0o077)
    protocol_stdout = sys.stdout
    try:
        request = _read_request()
        runtime_value = os.environ.get("WEIJIANWEI_RUNTIME_DIR", "").strip()
        if not runtime_value:
            raise WorkerError("runtime_dir_unavailable")
        runtime_dir = Path(runtime_value)
    except WorkerError as exc:
        _emit(error_event(exc.code), protocol_stdout)
        return 0

    try:
        # Loguru and incidental SDK prints must never share protocol stdout.
        from loguru import logger

        logger.remove()
        with open(os.devnull, "w", encoding="utf-8") as null_output:
            with contextlib.redirect_stdout(null_output):
                event = asyncio.run(handle_request(request, runtime_dir, lambda item: _emit(item, protocol_stdout)))
        _emit(event, protocol_stdout)
        return 0
    except WorkerError as exc:
        _emit(error_event(exc.code), protocol_stdout)
        return 0
    except Exception:
        _emit(error_event("internal_error"), protocol_stdout)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
