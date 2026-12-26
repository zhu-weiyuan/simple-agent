import asyncio
import json
from types import SimpleNamespace

from my_agent.dsh_state_machine import AgentLoop, SessionEventType


def _response(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=[]))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def _append_tool_round(loop, index):
    call_id = f"call-{index}"
    loop._session.append(SessionEventType.USER_MESSAGE.value, {
        "message": {"role": "user", "content": f"第{index}轮用户目标 " + "任务内容" * 80}
    })
    loop._session.append(SessionEventType.ASSISTANT_MESSAGE.value, {
        "message": {
            "role": "assistant",
            "content": "继续读取",
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})},
            }],
        }
    })
    loop._session.append(SessionEventType.TOOL_RESULT.value, {
        "message": {
            "role": "tool",
            "tool_call_id": call_id,
            "content": "工具结果 " + "返回内容" * 80,
        }
    })


def test_defaults_are_262k_with_70_summary_and_90_trim():
    loop = AgentLoop()
    assert loop._context_window == 262144
    assert loop._auto_compact_ratio == 0.70
    assert loop._context_target_ratio == 0.90
    assert loop._provider_input_ratio == 0.90


def test_auto_compaction_summarizes_old_groups_above_70_percent():
    calls = []

    def llm(messages, tools, max_tokens=None):
        calls.append((messages, tools, max_tokens))
        return _response("旧对话摘要：用户要通读项目，已读取 a.py。")

    loop = AgentLoop(
        llm_call_fn=llm,
        system_prompt="system",
        context_window=1600,
        auto_compact_ratio=0.70,
        compaction_retain_ratio=0.16,
        reserved_output_tokens=128,
        context_safety_margin=64,
        context_target_ratio=0.90,
        provider_input_ratio=0.90,
    )
    for i in range(6):
        _append_tool_round(loop, i)

    before = loop._session.derive_messages()
    compacted = asyncio.run(loop._maybe_auto_compact("system", [], None))

    assert compacted is True
    assert len(calls) == 1
    assert calls[0][1] == []
    assert "旧对话摘要" in loop._session.summary
    assert loop._session.summary_cut_seq > 0
    after = loop._session.derive_messages()
    assert len(after) < len(before)
    assert "旧对话摘要" in loop._system_with_summary("system")


def test_auto_compaction_does_not_run_below_70_percent():
    calls = []

    def llm(messages, tools, max_tokens=None):
        calls.append(messages)
        return _response("不应调用")

    loop = AgentLoop(llm_call_fn=llm, system_prompt="system", context_window=262144)
    _append_tool_round(loop, 0)

    assert asyncio.run(loop._maybe_auto_compact("system", [], None)) is False
    assert calls == []
    assert loop._session.summary == ""