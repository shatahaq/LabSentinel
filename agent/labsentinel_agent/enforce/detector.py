"""Process-start detection, transport/OS-agnostic.

``PollingProcessSource`` detects new processes by diffing snapshots on an
interval. It is the dependable fallback and is fully unit-testable with a fake
snapshot function (no OS calls).

``HybridProcessSource`` combines an optional low-latency event source (such as
Windows WMI ``Win32_ProcessStartTrace`` in ``platform/win_detector.py``) with
``PollingProcessSource``. Both feed the same ``on_start`` callback:

* WMI reports newly spawned processes within ~100 ms.
* Polling catches processes whose GUI window appears seconds after launch (when
  the safety gate skipped the initial windowless WMI event) and automatically
  takes over seamlessly if WMI is unavailable or fails (e.g. non-admin run).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from labsentinel_agent.enforce.identity import ProcessInfo
from labsentinel_agent.enforce.ports import ProcessStartCallback

log = logging.getLogger("labsentinel.agent.detector")

Snapshot = Callable[[], list[ProcessInfo]]
Sleep = Callable[[float], Awaitable[None]]


class EventProcessSource(Protocol):
    """Optional low-latency event source (e.g. WmiProcessStartSource)."""

    def available(self) -> bool: ...

    def stop(self) -> None: ...

    def watch_new_processes(self, on_start: ProcessStartCallback) -> Awaitable[None]: ...


class PollingProcessSource:
    """Detects new PIDs by diffing periodic snapshots."""

    def __init__(
        self,
        snapshot: Snapshot,
        *,
        interval_s: float = 3.0,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._snapshot = snapshot
        self._interval = interval_s
        self._sleep = sleep
        self._stop = False

    @property
    def interval_s(self) -> float:
        return self._interval

    def list_processes(self) -> list[ProcessInfo]:
        return self._snapshot()

    def stop(self) -> None:
        self._stop = True

    async def watch_new_processes(self, on_start: ProcessStartCallback) -> None:
        """Report new processes, and processes whose window just appeared.

        The safety gate only acts on processes with a visible window, and many
        programs (launchers, games) show theirs seconds after they start. Such
        a process is seen first without a window and left alone; it is reported
        again the moment its window appears, so it is not missed for good.
        """
        # Prime with processes already running, so we only report *new* ones.
        primed = self._safe_snapshot()
        seen: set[int] = {p.pid for p in primed}
        windowed: set[int] = {p.pid for p in primed if p.has_visible_window}
        while not self._stop:
            await self._sleep(self._interval)
            if self._stop:
                break
            current = self._safe_snapshot()
            for proc in current:
                new = proc.pid not in seen
                window_appeared = proc.has_visible_window and proc.pid not in windowed
                if new or window_appeared:
                    await self._safe_notify(on_start, proc)
            seen = {p.pid for p in current}
            windowed = {p.pid for p in current if p.has_visible_window}

    def _safe_snapshot(self) -> list[ProcessInfo]:
        try:
            return self._snapshot()
        except Exception:
            log.warning("process snapshot failed", exc_info=True)
            return []

    @staticmethod
    async def _safe_notify(on_start: ProcessStartCallback, proc: ProcessInfo) -> None:
        try:
            await on_start(proc)
        except Exception:
            log.warning("on_start handler failed for pid=%d", proc.pid, exc_info=True)


class HybridProcessSource:
    """Runs an event-based detector alongside a polling detector with automatic fallback.

    Running both concurrently solves two real-world Windows problems:
    1. Low latency: WMI catches newly launched processes almost immediately.
    2. Completeness & resilience: polling catches late-appearing windows and
       keeps detection running transparently if WMI is denied or crashes.
    """

    def __init__(
        self,
        *,
        primary: EventProcessSource | None,
        fallback: PollingProcessSource,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._stop = False
        self._wmi_active = False

    @property
    def wmi_active(self) -> bool:
        """True while the primary event-based source (WMI) is actively running."""
        return self._wmi_active

    def list_processes(self) -> list[ProcessInfo]:
        return self._fallback.list_processes()

    def stop(self) -> None:
        self._stop = True
        self._wmi_active = False
        if self._primary is not None:
            self._primary.stop()
        self._fallback.stop()

    async def watch_new_processes(self, on_start: ProcessStartCallback) -> None:
        use_primary = self._primary is not None and self._primary.available()
        if not use_primary or self._primary is None:
            log.info(
                "process detector mode=polling-only (interval=%.2fs)",
                self._fallback.interval_s,
            )
            await self._fallback.watch_new_processes(on_start)
            return

        log.info(
            "process detector mode=hybrid (WMI + polling interval=%.2fs)",
            self._fallback.interval_s,
        )
        self._wmi_active = True
        primary = self._primary

        async def _run_primary() -> None:
            try:
                await primary.watch_new_processes(on_start)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "WMI event detection unavailable (%s); continuing with polling fallback "
                    "(interval=%.2fs)",
                    exc,
                    self._fallback.interval_s,
                )
            finally:
                self._wmi_active = False

        primary_task = asyncio.create_task(_run_primary(), name="detector-wmi")
        fallback_task = asyncio.create_task(
            self._fallback.watch_new_processes(on_start), name="detector-polling"
        )
        try:
            # Polling is the steady backbone; primary may exit early on non-admin
            # Access Denied without stopping detection.
            await fallback_task
        finally:
            self._wmi_active = False
            primary.stop()
            if not primary_task.done():
                primary_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await primary_task
