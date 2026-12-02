"""PollingProcessSource tests (fake snapshots, no OS calls)."""

from __future__ import annotations

import asyncio

import pytest

from labsentinel_agent.enforce.detector import PollingProcessSource
from labsentinel_agent.enforce.identity import ProcessInfo
from labsentinel_agent.enforce.ports import ProcessStartCallback


def _p(pid: int, name: str = "x.exe") -> ProcessInfo:
    return ProcessInfo(pid=pid, name=name)


@pytest.mark.asyncio
async def test_reports_only_new_processes() -> None:
    snapshots = [
        [_p(1), _p(2)],  # initial (primed, not reported)
        [_p(1), _p(2), _p(3)],  # 3 is new -> reported
        [_p(1), _p(3), _p(4)],  # 4 is new -> reported (2 gone, not reported)
    ]
    calls = iter(snapshots)
    started: list[int] = []

    def snapshot() -> list[ProcessInfo]:
        try:
            return next(calls)
        except StopIteration:
            return snapshots[-1]

    async def no_sleep(_: float) -> None:
        return None

    src = PollingProcessSource(snapshot, interval_s=0, sleep=no_sleep)

    async def on_start(p: ProcessInfo) -> None:
        started.append(p.pid)
        if len(started) >= 2:
            src.stop()

    await asyncio.wait_for(src.watch_new_processes(on_start), timeout=2)
    assert started == [3, 4]


@pytest.mark.asyncio
async def test_snapshot_exception_does_not_crash_loop() -> None:
    state = {"n": 0}
    started: list[int] = []

    def snapshot() -> list[ProcessInfo]:
        state["n"] += 1
        if state["n"] == 2:
            raise OSError("boom")
        if state["n"] == 3:
            return [_p(99)]
        return []

    async def no_sleep(_: float) -> None:
        return None

    src = PollingProcessSource(snapshot, interval_s=0, sleep=no_sleep)

    async def on_start(p: ProcessInfo) -> None:
        started.append(p.pid)
        src.stop()

    await asyncio.wait_for(src.watch_new_processes(on_start), timeout=2)
    assert started == [99]  # survived the exception tick


@pytest.mark.asyncio
async def test_on_start_exception_isolated() -> None:
    started: list[int] = []
    snaps = iter([[], [_p(5)], [_p(5), _p(6)]])

    def snapshot() -> list[ProcessInfo]:
        try:
            return next(snaps)
        except StopIteration:
            return [_p(5), _p(6)]

    async def no_sleep(_: float) -> None:
        return None

    src = PollingProcessSource(snapshot, interval_s=0, sleep=no_sleep)

    async def on_start(p: ProcessInfo) -> None:
        started.append(p.pid)
        if p.pid == 5:
            raise RuntimeError("handler blew up")
        if p.pid == 6:
            src.stop()

    await asyncio.wait_for(src.watch_new_processes(on_start), timeout=2)
    assert started == [5, 6]  # handler error on 5 didn't stop detection of 6


@pytest.mark.asyncio
async def test_reports_again_when_a_window_appears_late() -> None:
    """A launcher seen before its window exists must be checked once it shows."""

    def w(pid: int, visible: bool) -> ProcessInfo:
        return ProcessInfo(pid=pid, name="steam.exe", has_visible_window=visible)

    snapshots = [
        [w(1, True)],  # primed
        [w(1, True), w(7, False)],  # steam starts, no window yet -> reported (new)
        [w(1, True), w(7, False)],  # still loading -> nothing
        [w(1, True), w(7, True)],  # window appears -> reported again
        [w(1, True), w(7, True)],  # unchanged -> nothing
    ]
    calls = iter(snapshots)
    reported: list[tuple[int, bool]] = []
    polls = {"n": 0}

    def snapshot() -> list[ProcessInfo]:
        try:
            return next(calls)
        except StopIteration:
            return snapshots[-1]

    async def no_sleep(_: float) -> None:
        polls["n"] += 1
        if polls["n"] > len(snapshots) + 1:
            src.stop()

    src = PollingProcessSource(snapshot, interval_s=0, sleep=no_sleep)

    async def on_start(p: ProcessInfo) -> None:
        reported.append((p.pid, p.has_visible_window))

    await asyncio.wait_for(src.watch_new_processes(on_start), timeout=2)
    assert reported == [(7, False), (7, True)]


# ------------------------------------------------------ HybridProcessSource
class _FakePrimarySource:
    def __init__(
        self,
        *,
        is_available: bool = True,
        events: list[ProcessInfo] | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self._available = is_available
        self._events = list(events or [])
        self._fail_with = fail_with
        self.stopped = False
        self.started = False

    def available(self) -> bool:
        return self._available

    def stop(self) -> None:
        self.stopped = True

    async def watch_new_processes(self, on_start: ProcessStartCallback) -> None:
        self.started = True
        if self._fail_with is not None:
            raise self._fail_with
        for proc in self._events:
            if self.stopped:
                break
            await on_start(proc)
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_hybrid_delivers_events_from_primary_and_fallback() -> None:
    from labsentinel_agent.enforce.detector import HybridProcessSource

    snaps = iter([[_p(1)], [_p(1), _p(20)]])
    seen: list[int] = []

    def snapshot() -> list[ProcessInfo]:
        try:
            return next(snaps)
        except StopIteration:
            return [_p(1), _p(20)]

    async def tiny_sleep(_: float) -> None:
        await asyncio.sleep(0)

    primary = _FakePrimarySource(events=[_p(10)])
    fallback = PollingProcessSource(snapshot, interval_s=0, sleep=tiny_sleep)
    hybrid = HybridProcessSource(primary=primary, fallback=fallback)

    async def on_start(p: ProcessInfo) -> None:
        seen.append(p.pid)
        if 10 in seen and 20 in seen:
            hybrid.stop()

    await asyncio.wait_for(hybrid.watch_new_processes(on_start), timeout=2)
    assert set(seen) >= {10, 20}
    assert primary.started
    assert primary.stopped


@pytest.mark.asyncio
async def test_hybrid_falls_back_cleanly_when_primary_fails() -> None:
    from labsentinel_agent.enforce.detector import HybridProcessSource

    snaps = iter([[], [_p(42)]])
    seen: list[int] = []

    def snapshot() -> list[ProcessInfo]:
        try:
            return next(snaps)
        except StopIteration:
            return [_p(42)]

    async def tiny_sleep(_: float) -> None:
        await asyncio.sleep(0)

    primary = _FakePrimarySource(fail_with=RuntimeError("WMI access denied"))
    fallback = PollingProcessSource(snapshot, interval_s=0, sleep=tiny_sleep)
    hybrid = HybridProcessSource(primary=primary, fallback=fallback)

    async def on_start(p: ProcessInfo) -> None:
        seen.append(p.pid)
        hybrid.stop()

    await asyncio.wait_for(hybrid.watch_new_processes(on_start), timeout=2)
    assert seen == [42]
    assert not hybrid.wmi_active


@pytest.mark.asyncio
async def test_hybrid_uses_polling_only_when_primary_unavailable() -> None:
    from labsentinel_agent.enforce.detector import HybridProcessSource

    snaps = iter([[], [_p(77)]])
    seen: list[int] = []

    def snapshot() -> list[ProcessInfo]:
        try:
            return next(snaps)
        except StopIteration:
            return [_p(77)]

    async def tiny_sleep(_: float) -> None:
        await asyncio.sleep(0)

    primary = _FakePrimarySource(is_available=False, events=[_p(99)])
    fallback = PollingProcessSource(snapshot, interval_s=0, sleep=tiny_sleep)
    hybrid = HybridProcessSource(primary=primary, fallback=fallback)

    async def on_start(p: ProcessInfo) -> None:
        seen.append(p.pid)
        hybrid.stop()

    await asyncio.wait_for(hybrid.watch_new_processes(on_start), timeout=2)
    assert seen == [77]
    assert not primary.started
    assert not hybrid.wmi_active
