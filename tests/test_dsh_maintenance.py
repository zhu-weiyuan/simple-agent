from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from my_agent.dsh_state_machine import (
    AbortController,
    AgentLoop,
    InboxPosition,
    Phase,
    PhaseKind,
)


def _response(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=[]))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def _make_loop(llm):
    return AgentLoop(
        llm_call_fn=llm,
        system_prompt="test system",
        max_tool_calls=5,
    )


def test_run_maintenance_waits_for_running_turn():
    async def scenario():
        started = threading.Event()
        release = threading.Event()

        def llm(messages, tools):
            started.set()
            release.wait(2)
            return _response("完成")

        agent = _make_loop(llm)
        agent.followup("先运行一个回合")
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "driver did not enter LLM call"
        assert agent.phase.kind == PhaseKind.RUNNING

        maintenance_entered = []

        async def job(signal):
            assert agent.phase.kind == PhaseKind.MAINTENANCE
            maintenance_entered.append(True)
            return "waited-done"

        try:
            maintenance_task = asyncio.create_task(agent.run_maintenance(job))
            await asyncio.sleep(0.05)
            assert agent.phase.kind == PhaseKind.RUNNING
            assert not maintenance_task.done(), "maintenance must wait, not preempt or raise"
            assert maintenance_entered == []
        finally:
            release.set()
        assert await asyncio.wait_for(maintenance_task, timeout=2) == "waited-done"
        assert maintenance_entered == [True]
        assert agent.phase.kind == PhaseKind.IDLE
        await agent.when_idle()

        async def job2(signal):
            assert agent.phase.kind == PhaseKind.MAINTENANCE
            return "done"

        assert await agent.run_maintenance(job2) == "done"
        assert agent.phase.kind == PhaseKind.IDLE

    asyncio.run(scenario())


def test_when_idle_waits_for_maintenance_and_latched_followup_resumes():
    async def scenario():
        calls = []

        def llm(messages, tools):
            calls.append(messages)
            return _response("维护后的回复")

        agent = _make_loop(llm)
        entered = asyncio.Event()
        release = asyncio.Event()
        phases = []

        async def job(signal):
            phases.append(agent.phase.kind)
            entered.set()
            await release.wait()
            phases.append(agent.phase.kind)
            return "compacted"

        maintenance_task = asyncio.create_task(agent.run_maintenance(job))
        await entered.wait()
        assert phases == [PhaseKind.MAINTENANCE]

        idle_task = asyncio.create_task(agent.when_idle())
        await asyncio.sleep(0)
        assert not idle_task.done(), "when_idle must wait for maintenance"

        agent.followup("维护期间到达的新一轮消息")
        assert agent.phase.kind == PhaseKind.MAINTENANCE
        assert agent.phase.wake_requested is True

        release.set()
        assert await maintenance_task == "compacted"
        await asyncio.wait_for(idle_task, timeout=2)

        assert phases == [PhaseKind.MAINTENANCE, PhaseKind.MAINTENANCE]
        assert agent.phase.kind == PhaseKind.IDLE
        assert len(calls) == 1
        assert any(
            any(
                m.get("role") == "user" and "维护期间到达的新一轮消息" in (m.get("content") or "")
                for m in messages
            )
            for messages in calls
        )
        assistant_events = [
            event for event in agent.session.events
            if event.type == "assistant/message"
        ]
        assert any(
            "维护后的回复" in ((event.data.get("message") or {}).get("content") or "")
            for event in assistant_events
        )

    asyncio.run(scenario())


def test_followup_while_aborting_is_rerouted_and_latched():
    agent = _make_loop(lambda messages, tools: _response("unused"))
    agent._phase = Phase(
        kind=PhaseKind.RUNNING,
        turn=1,
        step=1,
        wake_requested=False,
        abort=AbortController(),
    )
    agent.cancel()
    assert agent.phase.wake_requested is False

    agent.followup("取消后到达的消息")
    assert agent.phase.wake_requested is True
    assert [msg.content for msg in agent._inbox._next_turn] == ["取消后到达的消息"]
    assert not agent._inbox.next_step


def test_cancel_during_maintenance_clears_latched_wake():
    async def scenario():
        calls = []

        def llm(messages, tools):
            calls.append(messages)
            return _response("不应被调用")

        agent = _make_loop(llm)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def job(signal):
            entered.set()
            await release.wait()
            return "cancelled-maintenance"

        maintenance_task = asyncio.create_task(agent.run_maintenance(job))
        await entered.wait()
        idle_task = asyncio.create_task(agent.when_idle())

        agent.followup("会被 cancel 清掉的消息")
        assert agent.phase.wake_requested is True
        agent.cancel()

        assert agent.phase.wake_requested is False
        assert not agent._inbox.has_pending
        release.set()
        assert await maintenance_task == "cancelled-maintenance"
        await asyncio.wait_for(idle_task, timeout=2)

        assert agent.phase.kind == PhaseKind.IDLE
        assert calls == []

    asyncio.run(scenario())