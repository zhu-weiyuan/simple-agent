# -*- coding: utf-8 -*-
"""检查点恢复：Inbox、计数器、未完成工具调用与续跑。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from my_agent.dsh_state_machine import (
    AbortController,
    AgentLoop,
    InboxMessage,
    InboxPosition,
    Phase,
    PhaseKind,
    SessionEventType,
)


def _response(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=[]))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def _interrupted_checkpoint(tmp_path):
    agent = AgentLoop(
        llm_call_fn=lambda messages, tools: _response("unused"),
        system_prompt="sys",
        checkpoint_path=str(tmp_path),
    )
    agent.session.append(
        SessionEventType.USER_MESSAGE.value,
        {"message": {"role": "user", "content": "读取 a.txt 并总结"}, "turn": 1, "step": 1},
        surface_op="append",
    )
    agent.session.append(
        SessionEventType.ASSISTANT_MESSAGE.value,
        {
            "turn": 1,
            "step": 1,
            "message": {
                "role": "assistant",
                "content": "",
                "visibility": "internal",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{\"path\": \"a.txt\"}"},
                }],
            },
        },
        surface_op="append",
    )
    agent.session.append(
        SessionEventType.TOOL_CALL.value,
        {"turn": 1, "step": 1, "callId": "call_1", "name": "read_file", "arguments": "{}"},
    )
    agent._inbox.splice(
        InboxPosition.NEXT_TURN, 0, 0,
        [InboxMessage("排队的新问题", position=InboxPosition.NEXT_TURN)],
    )
    agent._inbox.splice(
        InboxPosition.NEXT_STEP, 0, 0,
        [InboxMessage("下一步纠偏", position=InboxPosition.NEXT_STEP, priority=2)],
    )
    agent._tool_call_count = 4
    agent._step_count = 2
    agent._phase = Phase(
        kind=PhaseKind.RUNNING, turn=1, step=1,
        abort=AbortController(),
    )
    checkpoint = agent.save_checkpoint()
    assert checkpoint is not None
    return checkpoint


def test_checkpoint_persists_inbox_pending_tools_and_counters(tmp_path):
    checkpoint = _interrupted_checkpoint(tmp_path)
    assert checkpoint["version"] == 2
    assert checkpoint["pending_tool_calls"][0]["call_id"] == "call_1"
    assert checkpoint["pending_tool_calls"][0]["name"] == "read_file"
    assert [m["content"] for m in checkpoint["inbox"]["next_turn"]] == ["排队的新问题"]
    assert checkpoint["inbox"]["next_step"][0] == {"content": "下一步纠偏", "priority": 2}
    assert checkpoint["runtime"]["tool_call_count"] == 4
    assert checkpoint["runtime"]["step_count"] == 2


def test_restore_closes_dangling_tool_call_and_resumes(tmp_path):
    checkpoint = _interrupted_checkpoint(tmp_path)
    calls = []

    def llm(messages, tools):
        calls.append(messages)
        return _response("恢复完成")

    restored = AgentLoop(llm_call_fn=llm, system_prompt="sys")
    assert restored.restore_checkpoint(checkpoint, auto_resume=False) is True
    assert restored.phase.kind == PhaseKind.IDLE
    assert restored.phase.turn == 1

    # 未完成的工具调用被补一条明确的“结果未知”tool 消息，而不是静默丢弃或盲目重放。
    tool_messages = [
        m for m in restored.session.derive_messages() if m.get("role") == "tool"
    ]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call_1"
    assert "interrupted before completion" in tool_messages[0]["content"]
    assert "do not assume it succeeded" in tool_messages[0]["content"]

    # Inbox 双队列和计数器都恢复了；恢复指令排在已有排队消息之前。
    assert restored._tool_call_count == 4
    assert restored._step_count == 2
    assert [m.content for m in restored._inbox._next_step] == ["下一步纠偏"]
    assert restored._inbox._next_step[0].priority == 2
    next_turn_contents = [m.content for m in restored._inbox._next_turn]
    assert len(next_turn_contents) == 2
    assert next_turn_contents[0].startswith("[系统指令] 会话已从检查点恢复")
    assert next_turn_contents[1] == "排队的新问题"

    asyncio.run(restored.resume_from_checkpoint())
    assert restored.phase.kind == PhaseKind.IDLE
    assert len(calls) >= 1
    payload_roles = [m.get("role") for m in calls[0]]
    assert "tool" in payload_roles
    assert any("排队的新问题" in (m.get("content") or "") for m in calls[0])
    # NEXT_STEP 队列也恢复了：第一轮结束后会再被认领一次。
    assert any(
        any("下一步纠偏" in (m.get("content") or "") for m in payload)
        for payload in calls
    )
    assistant_events = [
        e for e in restored.session.events
        if e.type == SessionEventType.ASSISTANT_MESSAGE.value
    ]
    assert any(
        "恢复完成" in ((e.data.get("message") or {}).get("content") or "")
        for e in assistant_events
    )


def test_restore_auto_resumes_inside_running_loop(tmp_path):
    checkpoint = _interrupted_checkpoint(tmp_path)
    calls = []

    def llm(messages, tools):
        calls.append(messages)
        return _response("自动续跑完成")

    async def scenario():
        restored = AgentLoop(llm_call_fn=llm, system_prompt="sys")
        assert restored.restore_checkpoint(checkpoint) is True
        await asyncio.wait_for(restored.when_idle(), timeout=2)
        assert restored.phase.kind == PhaseKind.IDLE
        assert len(calls) >= 1
        return restored

    restored = asyncio.run(scenario())
    assert restored.phase.kind == PhaseKind.IDLE
    assert len(calls) >= 1
    assert any(
        "自动续跑完成" in ((e.data.get("message") or {}).get("content") or "")
        for e in restored.session.events
        if e.type == SessionEventType.ASSISTANT_MESSAGE.value
    )


def test_restore_idle_checkpoint_does_not_enqueue_recovery():
    agent = AgentLoop(
        llm_call_fn=lambda messages, tools: _response("unused"),
        system_prompt="sys",
    )
    agent.session.append(
        SessionEventType.USER_MESSAGE.value,
        {"message": {"role": "user", "content": "你好"}},
        surface_op="append",
    )
    agent.session.append(
        SessionEventType.ASSISTANT_MESSAGE.value,
        {"message": {"role": "assistant", "content": "你好", "visibility": "final"}},
        surface_op="append",
    )
    cp = {
        "version": 2,
        "session": agent.session.snapshot(),
        "phase": {"kind": "idle", "turn": 1, "step": 0},
        "inbox": {"next_step": [], "next_turn": []},
        "runtime": {"tool_call_count": 0, "step_count": 0},
        "pending_tool_calls": [],
    }
    restored = AgentLoop(
        llm_call_fn=lambda messages, tools: _response("unused"),
        system_prompt="sys",
    )
    assert restored.restore_checkpoint(cp) is True
    assert restored.phase.kind == PhaseKind.IDLE
    assert not restored._inbox.has_pending
    assert not [m for m in restored.session.derive_messages() if m.get("role") == "tool"]