"""An unanswered approval stops blocking the CLI, and a late Allow resumes the thread."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_code_core.approvals import ALLOW, DENY
from claude_code_core.frontend import ChoicePrompt
from claude_code_core.memory_surface import MemorySurface
from claude_code_core.parser import parse_line
from claude_code_core.runner import ClaudeRunner
from claude_discord import deferred_approvals
from claude_discord.cogs.event_processor import EventProcessor
from claude_discord.cogs.run_config import RunConfig


def _can_use_tool(request_id: str, command: str = "ssh prod-kls php", desc: str = "q") -> dict:
    return {
        "type": "control_request",
        "request_id": request_id,
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "Bash",
            "input": {"command": command, "description": desc},
        },
    }


class SlowSurface(MemorySurface):
    """A card nobody answers until the test says so."""

    def __init__(self) -> None:
        super().__init__()
        self.answer: asyncio.Future[tuple[str, ...] | None] = (
            asyncio.get_event_loop().create_future()
        )
        self.asked = 0

    async def prompt_choice(self, prompt: ChoicePrompt) -> tuple[str, ...] | None:
        self.prompts.append(prompt)
        self.asked += 1
        return await self.answer


def _runner() -> tuple[ClaudeRunner, MagicMock]:
    runner = ClaudeRunner()
    process = MagicMock()
    process.stdin.write = MagicMock()
    process.stdin.drain = AsyncMock()
    runner._process = process
    return runner, process


def _written(process: MagicMock) -> list[dict]:
    return [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]


async def _feed(processor: EventProcessor, line: dict) -> None:
    event = parse_line(json.dumps(line))
    assert event is not None
    processor._config.runner._pending_permissions[  # type: ignore[attr-defined]
        event.permission_request.request_id
    ] = event.permission_request.tool_input
    await processor.process(event)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    deferred_approvals._reset_for_tests()
    monkeypatch.setenv("CCDB_PERMISSION_TIMEOUT_SECONDS", "86400")
    yield
    deferred_approvals._reset_for_tests()


class TestDeferSetting:
    @pytest.mark.parametrize(("raw", "expected"), [("", 0), ("600", 600), ("x", 0), ("-1", 0)])
    def test_parse(self, monkeypatch, raw, expected) -> None:
        monkeypatch.setenv("CCDB_PERMISSION_DEFER_SECONDS", raw)
        assert deferred_approvals.defer_seconds() == expected


class TestGrant:
    def test_grant_is_single_use_and_ignores_description(self) -> None:
        deferred_approvals.grant_once(1, "Bash", {"command": "ls", "description": "a"})
        assert not deferred_approvals.consume_grant(2, "Bash", {"command": "ls"})
        assert not deferred_approvals.consume_grant(1, "Bash", {"command": "ls -l"})
        assert deferred_approvals.consume_grant(1, "Bash", {"command": "ls", "description": "b"})
        assert not deferred_approvals.consume_grant(1, "Bash", {"command": "ls"})

    def test_grant_expires(self, monkeypatch) -> None:
        monkeypatch.setattr(deferred_approvals, "GRANT_TTL_SECONDS", -1.0)
        deferred_approvals.grant_once(1, "Bash", {"command": "ls"})
        assert not deferred_approvals.consume_grant(1, "Bash", {"command": "ls"})


class TestDeferral:
    @pytest.mark.asyncio
    async def test_answer_inside_window_is_unchanged(self, monkeypatch) -> None:
        monkeypatch.setenv("CCDB_PERMISSION_DEFER_SECONDS", "5")
        surface = SlowSurface()
        runner, process = _runner()
        processor = EventProcessor(RunConfig(surface=surface, runner=runner, prompt="p"))
        await _feed(processor, _can_use_tool("r1"))
        await asyncio.sleep(0)
        surface.answer.set_result((ALLOW,))
        await processor.wait_for_prompts()
        assert [w["response"]["response"]["behavior"] for w in _written(process)] == ["allow"]

    @pytest.mark.asyncio
    async def test_unanswered_is_put_on_hold_then_late_allow_resumes(self, monkeypatch) -> None:
        monkeypatch.setenv("CCDB_PERMISSION_DEFER_SECONDS", "0.05")
        resumed: list[tuple[int, str]] = []

        async def handler(thread_id: int, text: str) -> None:
            resumed.append((thread_id, text))

        deferred_approvals.set_resume_handler(handler)
        surface = SlowSurface()
        runner, process = _runner()
        processor = EventProcessor(RunConfig(surface=surface, runner=runner, prompt="p"))
        await _feed(processor, _can_use_tool("r1"))
        await asyncio.sleep(0.2)

        # The CLI got a hold, exactly once, and the card is still open.
        written = _written(process)
        assert len(written) == 1
        decision = written[0]["response"]["response"]
        assert decision["behavior"] == "deny"
        assert decision["message"] == deferred_approvals.DEFERRED_MESSAGE
        assert not surface.answer.done()
        assert any("保留" in n.body for n in surface.notices)

        surface.answer.set_result((ALLOW,))
        await processor.wait_for_prompts()
        assert len(_written(process)) == 1  # no second answer for the stale request
        assert resumed and resumed[0][0] == surface.thread_key
        assert "ssh prod-kls php" in resumed[0][1]

        # The rerun (new run, same thread) passes without a new card.
        surface2 = SlowSurface()
        surface2._thread_key = surface.thread_key
        runner2, process2 = _runner()
        processor2 = EventProcessor(RunConfig(surface=surface2, runner=runner2, prompt="p"))
        await _feed(processor2, _can_use_tool("r2", desc="reworded"))
        assert surface2.asked == 0
        assert _written(process2)[0]["response"]["response"]["behavior"] == "allow"

        # ...and only once.
        await _feed(processor2, _can_use_tool("r3"))
        await asyncio.sleep(0.05)
        assert surface2.asked == 1
        await processor2.cancel_prompts()

    @pytest.mark.asyncio
    async def test_late_deny_does_not_resume(self, monkeypatch) -> None:
        monkeypatch.setenv("CCDB_PERMISSION_DEFER_SECONDS", "0.05")
        handler = AsyncMock()
        deferred_approvals.set_resume_handler(handler)
        surface = SlowSurface()
        runner, process = _runner()
        processor = EventProcessor(RunConfig(surface=surface, runner=runner, prompt="p"))
        await _feed(processor, _can_use_tool("r1"))
        await asyncio.sleep(0.2)
        surface.answer.set_result((DENY,))
        await processor.wait_for_prompts()
        handler.assert_not_awaited()
        assert not deferred_approvals.consume_grant(
            surface.thread_key, "Bash", {"command": "ssh prod-kls php"}
        )

    @pytest.mark.asyncio
    async def test_disabled_by_default_keeps_blocking(self, monkeypatch) -> None:
        monkeypatch.delenv("CCDB_PERMISSION_DEFER_SECONDS", raising=False)
        surface = SlowSurface()
        runner, process = _runner()
        processor = EventProcessor(RunConfig(surface=surface, runner=runner, prompt="p"))
        await _feed(processor, _can_use_tool("r1"))
        await asyncio.sleep(0.1)
        assert _written(process) == []
        surface.answer.set_result((ALLOW,))
        await processor.wait_for_prompts()
        assert _written(process)[0]["response"]["response"]["behavior"] == "allow"
