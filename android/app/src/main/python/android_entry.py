"""Embedded Python entrypoint invoked by Android ServerService via Chaquopy."""

from __future__ import annotations

import asyncio
import os
import threading
import traceback
from pathlib import Path
from typing import Any

_lock = threading.Lock()
_thread: threading.Thread | None = None
_loop: asyncio.AbstractEventLoop | None = None
_stop_event: asyncio.Event | None = None
_last_error: str | None = None


def start(
    data_dir: str,
    output_dir: str,
    port: int = 8765,
    on_file_saved: Any = None,
) -> bool:
    """Start the local Aftertone-DL aiohttp server on a background daemon thread."""
    global _thread, _loop, _stop_event, _last_error
    with _lock:
        if _thread is not None and _thread.is_alive():
            return True
        _last_error = None
        os.environ["AFTERTONE_ANDROID"] = "1"
        os.environ["AFTERTONE_DATA_DIR"] = data_dir
        os.environ["AFTERTONE_OUTPUT_DIR"] = output_dir

        def _notify(path: str) -> None:
            if on_file_saved is not None:
                try:
                    on_file_saved.onFileSaved(str(path))
                except Exception:
                    pass

        def _worker() -> None:
            global _loop, _stop_event, _last_error
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_ev = asyncio.Event()
            _loop = loop
            _stop_event = stop_ev
            try:
                import app  # noqa: PLC0415

                loop.run_until_complete(
                    app.run_embedded_server(
                        port=port,
                        data_dir=Path(data_dir),
                        on_file_saved=_notify,
                        stop_event=stop_ev,
                    )
                )
            except Exception:
                _last_error = traceback.format_exc()
            finally:
                loop.close()

        _thread = threading.Thread(target=_worker, name="aftertone-server", daemon=True)
        _thread.start()
        return True


def last_error() -> str:
    return _last_error or ""


def stop() -> None:
    global _thread, _loop, _stop_event
    with _lock:
        if _loop is not None and _stop_event is not None:
            try:
                _loop.call_soon_threadsafe(_stop_event.set)
            except RuntimeError:
                pass
        _thread = None
