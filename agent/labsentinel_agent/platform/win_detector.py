"""Windows WMI event-based process-start detection (low latency).

Subscribes to ``Win32_ProcessStartTrace`` and emits a ProcessInfo for each new
process. WMI's watcher is blocking, so it runs in a worker thread and hands
events back to the asyncio loop. If WMI is unavailable (no admin / disabled),
the watcher exits cleanly with a ``RuntimeError`` so ``HybridProcessSource``
continues seamlessly with ``PollingProcessSource``.

Requires administrative privileges for the trace subscription; verified on the
manual checklist.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import threading

from labsentinel_agent.enforce.identity import ProcessInfo
from labsentinel_agent.enforce.ports import ProcessStartCallback
from labsentinel_agent.platform.win_process import process_info_for

log = logging.getLogger("labsentinel.agent.wmi")

_IS_WINDOWS = sys.platform == "win32"


class WmiProcessStartSource:
    """Low-latency process-start events via WMI, bridged to asyncio."""

    def __init__(self, *, poll_ms: int = 100) -> None:
        self._poll_ms = poll_ms
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def stop(self) -> None:
        self._stop.set()

    def available(self) -> bool:
        if not _IS_WINDOWS:
            return False
        try:
            import pythoncom  # noqa: F401
            import wmi  # noqa: F401

            return True
        except ImportError:
            return False

    async def watch_new_processes(self, on_start: ProcessStartCallback) -> None:
        if not self.available():
            raise RuntimeError("WMI not available; use PollingProcessSource")

        self._stop.clear()
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[int | None] = asyncio.Queue()
        worker_error: list[Exception] = []

        def _worker() -> None:
            import pythoncom
            import wmi

            pythoncom.CoInitialize()
            try:
                conn = wmi.WMI()
                watcher = conn.Win32_ProcessStartTrace.watch_for()
                log.info("WMI Win32_ProcessStartTrace active (poll_ms=%d)", self._poll_ms)
                while not self._stop.is_set():
                    try:
                        event = watcher(timeout_ms=self._poll_ms)
                    except wmi.x_wmi_timed_out:
                        continue
                    except Exception as exc:
                        worker_error.append(exc)
                        log.warning("WMI watcher error: %s", exc)
                        break
                    try:
                        pid = int(event.ProcessID)
                    except (AttributeError, ValueError):
                        continue
                    loop.call_soon_threadsafe(queue.put_nowait, pid)
            except Exception as exc:
                worker_error.append(exc)
                log.warning("WMI subscription failed (likely needs Administrator): %s", exc)
            finally:
                pythoncom.CoUninitialize()
                # Wake up the asyncio consumer immediately when the worker exits.
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, None)


        self._thread = threading.Thread(target=_worker, name="wmi-procwatch", daemon=True)
        self._thread.start()

        try:
            while not self._stop.is_set():
                try:
                    pid = await asyncio.wait_for(queue.get(), timeout=0.5)
                except TimeoutError:
                    continue
                if pid is None:
                    break
                info: ProcessInfo | None = await loop.run_in_executor(None, process_info_for, pid)
                if info is not None:
                    try:
                        await on_start(info)
                    except Exception:
                        log.warning(
                            "WMI on_start handler failed for pid=%d", info.pid, exc_info=True
                        )
            if worker_error and not self._stop.is_set():
                raise RuntimeError(f"WMI watcher failed: {worker_error[0]}") from worker_error[0]
        finally:
            self._stop.set()
