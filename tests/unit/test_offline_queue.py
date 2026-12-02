"""Offline violation queue tests for AgentCore."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from labsentinel_agent.core import AgentCore, RuntimeState, _Detector
from labsentinel_agent.enforce.engine import EnforcementEngine, ViolationRecord
from labsentinel_agent.enforce.matcher import WhitelistMatcher
from labsentinel_agent.enforce.safety import SafetyPolicy
from labsentinel_agent.rule_cache import RuleCache
from labsentinel_shared.enums import ViolationKind
from labsentinel_shared.rules import RuleSet


class _FakeClient:
    def __init__(self, *, online: bool = False) -> None:
        self.agent_id = "pc-01"
        self.online = online
        self.sent: list[Any] = []

    async def send_event(self, payload: Any) -> bool:
        if not self.online:
            return False
        self.sent.append(payload)
        return True


def _make_core(tmp_path: Path, *, max_offline_queue: int = 50) -> tuple[AgentCore, _FakeClient]:
    runtime = RuntimeState()
    cache = RuleCache(tmp_path / "ruleset.json")
    engine = EnforcementEngine(
        safety=SafetyPolicy(),
        matcher=WhitelistMatcher(),
        controller=None,  # type: ignore[arg-type]
        warner=None,  # type: ignore[arg-type]
        capturer=None,
        emit=lambda _: None,  # type: ignore[arg-type,return-value]
        state_provider=lambda: runtime.state,
        ruleset_provider=runtime.effective_ruleset,
    )

    async def _noop_watch(_: Any) -> None:
        return None

    core = AgentCore(
        runtime=runtime,
        cache=cache,
        engine=engine,
        detector=_Detector(
            watch_new_processes=_noop_watch,
            list_processes=list,
            stop=lambda: None,
        ),
        lock_fn=lambda: True,
        notify_fn=lambda _t, _m: None,
        max_offline_queue=max_offline_queue,
    )
    client = _FakeClient(online=False)
    core.attach_client(client)  # type: ignore[arg-type]
    return core, client


def _rec(subject: str, pid: int = 100) -> ViolationRecord:
    return ViolationRecord(
        kind=ViolationKind.APP_BLOCKED,
        subject=subject,
        detail=f"'{subject}' not in whitelist",
        pid=pid,
        dry_run=True,
        acted=False,
        occurred_at=1700000000.0,
    )


@pytest.mark.asyncio
async def test_offline_violations_queued_and_flushed_fifo(tmp_path: Path) -> None:
    core, client = _make_core(tmp_path)

    assert not await core.emit_violation(_rec("game1.exe", 1))
    assert not await core.emit_violation(_rec("game2.exe", 2))
    assert core.pending_offline_violations == 2
    assert client.sent == []

    # Reconnect and flush -> FIFO order preserved.
    client.online = True
    flushed = await core.flush_offline_violations()
    assert flushed == 2
    assert core.pending_offline_violations == 0
    assert [p.subject for p in client.sent] == ["game1.exe", "game2.exe"]


@pytest.mark.asyncio
async def test_offline_queue_respects_max_capacity(tmp_path: Path) -> None:
    core, client = _make_core(tmp_path, max_offline_queue=2)

    await core.emit_violation(_rec("old.exe", 1))
    await core.emit_violation(_rec("mid.exe", 2))
    await core.emit_violation(_rec("new.exe", 3))
    assert core.pending_offline_violations == 2

    client.online = True
    await core.flush_offline_violations()
    assert [p.subject for p in client.sent] == ["mid.exe", "new.exe"]


@pytest.mark.asyncio
async def test_on_ruleset_flushes_pending_offline_violations(tmp_path: Path) -> None:
    core, client = _make_core(tmp_path)
    await core.emit_violation(_rec("steam.exe", 9))
    assert core.pending_offline_violations == 1

    client.online = True
    await core.on_ruleset(RuleSet(revision=1))
    assert core.pending_offline_violations == 0
    assert [p.subject for p in client.sent] == ["steam.exe"]
