"""Authenticated macAPP Gradio adapter for the isolated Xiaomi weight worker."""
from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import datetime
from html import escape
from io import BytesIO
from typing import Any, AsyncGenerator
from zoneinfo import ZoneInfo

import gradio as gr
from PIL import Image, UnidentifiedImageError

from timeith.path_config import static_public_url

if __package__:
    from .portal_status import joglog_is_running
    from .weight_service import WeightService, WeightServiceError
else:
    from portal_status import joglog_is_running
    from weight_service import WeightService, WeightServiceError


UTILITY_NAME = "Xiaomi Body Tracker"
REPORT_PATH = static_public_url("cloud", "joglog_report.html")
BODY_TRACKER_UI_JS = r"""
() => {
    const initializeBodyTracker = () => {
        const root = document.getElementById("body-tracker");
        const runtime = document.getElementById("bt-report-runtime");
        if (!root || !runtime || root.dataset.bodyTrackerInitialized === "true") {
            return;
        }
        const source = runtime.textContent || "";
        if (!source.trim()) return;
        try {
            // The report is trusted, server-generated code; Gradio inserts HTML
            // with innerHTML, so its embedded script needs explicit activation.
            new Function(source)();
        } catch (_error) {
            // Keep the server-rendered weight report usable if activation fails.
        }
    };
    initializeBodyTracker();
    new MutationObserver(initializeBodyTracker).observe(document.body, {
        childList: true,
        subtree: true,
    });
}
"""
MAX_QR_DIMENSION = 2048
_service = WeightService()
_operation_lock = asyncio.Lock()


def _today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


async def load_defaults(request: gr.Request) -> tuple[str, dict[str, Any]]:
    """Set the current date and default Garmin opt-in from JogLog's live status."""
    try:
        running = await asyncio.to_thread(joglog_is_running, request)
    except Exception:
        running = False
    return _today(), gr.update(value=running)


def _authenticated(request: gr.Request) -> bool:
    from portal.utils.gradio_auth import get_current_user_from_gradio

    return bool(request is not None and get_current_user_from_gradio(request))


def _status(message: str, *, tone: str = "info", link: bool = False) -> str:
    class_name = {"info": "info", "success": "success", "error": "error"}.get(
        tone, "info"
    )
    report_link = (
        f' <a href="{REPORT_PATH}">Open JogLog report</a>.' if link else ""
    )
    return (
        f'<div class="weijianwei-status weijianwei-{class_name}" role="status">'
        f"{escape(message)}{report_link}</div>"
    )


def _result_message(result: dict[str, Any]) -> str:
    latest = "no measured days"
    if result.get("latest_date") and result.get("latest_weight") is not None:
        latest = (
            f"latest {float(result['latest_weight']):.1f} kg "
            f"on {result['latest_date']}"
        )
    return (
        f"Xiaomi snapshot through {result['end_date']}: "
        f"{result['measured_days']} measured days; {latest}."
    )


def _cached_preview() -> str:
    from utilities.joglog.weight_report import render_cached_weight_report

    return render_cached_weight_report(_service.snapshot_path)


def _publish_report() -> str:
    from utilities.joglog.toolrun import regenerate_joglog_report_atomic

    return regenerate_joglog_report_atomic()


def _sync_garmin(snapshot_path: Any) -> tuple[str, bool]:
    """Run the shared JogLog Garmin service and return a redacted UI fragment."""
    try:
        from utilities.joglog.garmin_weight_sync import (
            GarminWeightSyncError,
            sync_weight_snapshot,
        )
    except Exception:
        return "Garmin sync failed: the Garmin sync service is unavailable.", False

    try:
        result = sync_weight_snapshot(snapshot_path)
    except GarminWeightSyncError as exc:
        return f"Garmin sync failed: {exc.message}", False
    except Exception:
        return "Garmin sync failed: the upload could not be completed.", False

    status = result.get("status")
    if status == "up_to_date":
        return "Garmin is already up to date.", True
    if status == "duplicate":
        return (
            f"Garmin already contained {result['duplicate_count']} pending "
            "measurement(s); the local sync state was updated.",
            True,
        )
    if status == "synced":
        message = f"Garmin received {result['new_count']} new measurement(s)"
        if result.get("latest_date"):
            message += f" through {result['latest_date']}"
        return message + ".", True
    return "Garmin sync failed: the service returned an unexpected result.", False


async def _acquire_operation() -> None:
    if _operation_lock.locked():
        raise WeightServiceError("operation_in_progress")
    await _operation_lock.acquire()


def _release_operation() -> None:
    if _operation_lock.locked():
        _operation_lock.release()


async def refresh_weight(
    end_date: str,
    regenerate: bool,
    garmin_sync: bool,
    request: gr.Request,
) -> tuple[str, str]:
    """Refresh Xiaomi, optionally sync new measurements, and publish JogLog."""
    if not _authenticated(request):
        return _status("Portal login is required.", tone="error"), ""
    acquired = False
    try:
        await _acquire_operation()
        acquired = True
        result = await _service.refresh(end_date)
        preview = _cached_preview()
        message = _result_message(result)
        garmin_ok = True
        if garmin_sync:
            garmin_message, garmin_ok = await asyncio.to_thread(
                _sync_garmin, _service.snapshot_path
            )
        else:
            garmin_message = "Garmin sync was skipped."
        message = f"{message} {garmin_message}"
        if regenerate:
            try:
                report_url = await asyncio.to_thread(_publish_report)
            except Exception:
                return (
                    _status(
                        message
                        + " The snapshot was saved, but JogLog publication failed; "
                        "the previous report was preserved. Use cache-only retry.",
                        tone="error",
                    ),
                    preview,
                )
            if report_url != REPORT_PATH:
                return (
                    _status(
                        message + " JogLog returned an unexpected report URL.",
                        tone="error",
                    ),
                    preview,
                )
            return (
                _status(
                    message + " JogLog was refreshed.",
                    tone="success" if garmin_ok else "error",
                    link=True,
                ),
                preview,
            )
        return _status(message, tone="success" if garmin_ok else "error"), preview
    except WeightServiceError as exc:
        return _status(exc.message, tone="error"), ""
    except ValueError:
        return (
            _status(
                "The saved weight snapshot is invalid; refresh from Xiaomi and try again.",
                tone="error",
            ),
            "",
        )
    except Exception:
        return _status("The weight operation could not be completed.", tone="error"), ""
    finally:
        if acquired:
            _release_operation()


async def retry_report(request: gr.Request) -> tuple[str, str]:
    """Publish an existing valid snapshot without contacting Xiaomi."""
    if not _authenticated(request):
        return _status("Portal login is required.", tone="error"), ""
    acquired = False
    try:
        await _acquire_operation()
        acquired = True
        from utilities.joglog.weight_report import (
            load_weight_snapshot,
            render_weight_report,
        )

        snapshot = load_weight_snapshot(_service.snapshot_path)
        if snapshot is None:
            return (
                _status("No weight snapshot is available; refresh from Xiaomi first."),
                render_weight_report(None),
            )
        preview = render_weight_report(snapshot)
        report_url = await asyncio.to_thread(_publish_report)
        if report_url != REPORT_PATH:
            return _status("JogLog returned an unexpected report URL.", tone="error"), preview
        return _status("JogLog was refreshed from cache.", tone="success", link=True), preview
    except WeightServiceError as exc:
        return _status(exc.message, tone="error"), ""
    except ValueError:
        return (
            _status(
                "The saved weight snapshot is invalid; refresh from Xiaomi and try again.",
                tone="error",
            ),
            "",
        )
    except Exception:
        return (
            _status(
                "JogLog publication failed; the previous report and snapshot were preserved.",
                tone="error",
            ),
            "",
        )
    finally:
        if acquired:
            _release_operation()


def _qr_image(event: dict[str, Any]) -> Image.Image:
    if event.get("mime_type") != "image/png":
        raise WeightServiceError("protocol_error")
    encoded = event.get("image_base64")
    if not isinstance(encoded, str):
        raise WeightServiceError("protocol_error")
    try:
        raw = base64.b64decode(encoded, validate=True)
        image = Image.open(BytesIO(raw), formats=["PNG"])
        image.load()
    except (binascii.Error, ValueError, OSError, UnidentifiedImageError) as exc:
        raise WeightServiceError("protocol_error") from exc
    if image.format != "PNG" or not (1 <= image.width <= MAX_QR_DIMENSION) or not (
        1 <= image.height <= MAX_QR_DIMENSION
    ):
        raise WeightServiceError("protocol_error")
    return image


async def login_xiaomi(request: gr.Request) -> AsyncGenerator[Any, None]:
    """Stream one scanable QR and a terminal status without exposing URLs."""
    if not _authenticated(request):
        yield None, _status("Portal login is required.", tone="error"), gr.update()
        return
    acquired = False
    events = None
    terminal_seen = False
    try:
        await _acquire_operation()
        acquired = True
        yield (
            None,
            _status("Starting secure Xiaomi QR login…"),
            gr.update(interactive=False),
        )
        events = _service.login(max_wait_seconds=300)
        async for event in events:
            if event.get("type") == "qr":
                image = _qr_image(event)
                yield (
                    image,
                    _status("Scan the QR image and confirm in Xiaomi within five minutes."),
                    gr.update(interactive=False),
                )
                continue
            terminal_seen = True
            if event.get("ok"):
                yield (
                    None,
                    _status(
                        "Xiaomi login succeeded. Open Weight & Report to synchronize.",
                        tone="success",
                    ),
                    gr.update(interactive=True),
                )
            else:
                error = event.get("error") or {}
                code = error.get("code")
                message = (
                    WeightServiceError(code).message
                    if isinstance(code, str)
                    else WeightServiceError("protocol_error").message
                )
                yield None, _status(message, tone="error"), gr.update(interactive=True)
            return
        if not terminal_seen:
            raise WeightServiceError("protocol_error")
    except WeightServiceError as exc:
        yield None, _status(exc.message, tone="error"), gr.update(interactive=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        yield (
            None,
            _status("Xiaomi QR login could not be completed.", tone="error"),
            gr.update(interactive=True),
        )
    finally:
        if events is not None:
            await events.aclose()
        if acquired:
            _release_operation()


def cancel_login(request: gr.Request) -> tuple[Any, str, Any]:
    if not _authenticated(request):
        return None, _status("Portal login is required.", tone="error"), gr.update()
    return None, _status("Xiaomi QR login was cancelled."), gr.update(interactive=True)


def create_app() -> gr.Blocks:
    """Create the two-tab utility without network or subprocess side effects."""
    with gr.Blocks(title=UTILITY_NAME, js=BODY_TRACKER_UI_JS) as demo:
        gr.Markdown("# Xiaomi Body Tracker")
        gr.Markdown(
            "Synchronize Xiaomi cloud measurements and publish the offline JogLog "
            "body tracker. [Portal home](/)."
        )
        with gr.Tab("Weight & Report"):
            end_date = gr.Textbox(
                value=_today(),
                label="Inclusive end date (Asia/Shanghai)",
                placeholder="YYYY-MM-DD",
                max_lines=1,
            )
            regenerate = gr.Checkbox(
                value=True,
                label="Regenerate JogLog after a successful Xiaomi refresh",
            )
            garmin_sync = gr.Checkbox(
                value=True,
                label="Sync new measurements to Garmin after Xiaomi refresh",
            )
            gr.Markdown(
                "Garmin sync starts checked when JogLog is running. Uncheck it to "
                "skip the upload; if JogLog is stopped, you can still check it to "
                "use the shared Garmin credentials."
            )
            with gr.Row():
                refresh_button = gr.Button("Refresh Xiaomi weight", variant="primary")
                retry_button = gr.Button("Retry JogLog from cache")
            refresh_status = gr.HTML()
            preview = gr.HTML(
                value="<p>Refresh Xiaomi weight or retry JogLog from the cached snapshot.</p>"
            )
            refresh_button.click(
                fn=refresh_weight,
                inputs=[end_date, regenerate, garmin_sync],
                outputs=[refresh_status, preview],
                show_api=False,
            )
            retry_button.click(
                fn=retry_report,
                inputs=None,
                outputs=[refresh_status, preview],
                show_api=False,
            )

        with gr.Tab("Xiaomi QR Login"):
            gr.Markdown(
                "Start login, scan the image, and confirm in the official Xiaomi flow. "
                "No password or verification code is entered into this utility."
            )
            with gr.Row():
                start_button = gr.Button("Start QR login", variant="primary")
                cancel_button = gr.Button("Cancel login")
            qr_image = gr.Image(
                label="Xiaomi login QR",
                type="pil",
                interactive=False,
                show_download_button=False,
                show_share_button=False,
                show_fullscreen_button=False,
            )
            login_status = gr.HTML()
            login_event = start_button.click(
                fn=login_xiaomi,
                inputs=None,
                outputs=[qr_image, login_status, start_button],
                show_api=False,
            )
            cancel_button.click(
                fn=cancel_login,
                inputs=None,
                outputs=[qr_image, login_status, start_button],
                cancels=[login_event],
                show_api=False,
            )
        demo.load(
            fn=load_defaults,
            inputs=[],
            outputs=[end_date, garmin_sync],
            queue=False,
            show_api=False,
        )
    demo.queue()
    return demo


if __name__ == "__main__":
    create_app().launch()
