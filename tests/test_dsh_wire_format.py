from __future__ import annotations

import json

from my_agent.dsh_state_machine import Session, SessionEventType


def test_sanitize_openai_message_stringifies_tool_call_arguments():
    msg = {
        "role": "assistant",
        "content": "\n\n",
        "visibility": "internal",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "calculator", "arguments": {"expression": "1+1"}},
            }
        ],
    }
    out = Session._sanitize_openai_message(msg)
    assert "visibility" not in out
    assert set(out) == {"role", "content", "tool_calls"}
    raw = out["tool_calls"][0]["function"]["arguments"]
    assert isinstance(raw, str)
    assert json.loads(raw) == {"expression": "1+1"}


def test_sanitize_openai_message_keeps_standard_fields():
    tool_msg = {"role": "tool", "tool_call_id": "c1", "content": "42", "is_error": True}
    out = Session._sanitize_openai_message(tool_msg)
    assert out == {"role": "tool", "content": "42", "tool_call_id": "c1"}

    user_msg = {"role": "user", "content": "hi", "metadata": {"x": 1}}
    out2 = Session._sanitize_openai_message(user_msg)
    assert out2 == {"role": "user", "content": "hi"}


def test_sanitize_openai_message_serializes_non_string_content():
    out = Session._sanitize_openai_message({"role": "tool", "tool_call_id": "c1", "content": {"a": 1}})
    assert isinstance(out["content"], str)
    assert json.loads(out["content"]) == {"a": 1}


def test_dsh_loop_uses_session_system_prompt_with_user_background():
    from my_agent.core.engine import QueryEngine
    from my_agent.types.session import SessionState

    engine = QueryEngine("BASE")
    session = SessionState.create("BASE")
    session.update_system("BASE\n\n[用户背景 / USER BACKGROUND]\n- 我叫林小满")
    loop = engine._ensure_simple_agent_loop(session)
    assert "我叫林小满" in loop._dsh_loop._system_prompt_base

    # 没有任何会话 system 内容时回退到引擎基础提示词
    empty = SessionState(messages=[])
    loop2 = engine._ensure_simple_agent_loop(empty)
    assert loop2._dsh_loop._system_prompt_base == "BASE"


def test_derive_messages_projects_internal_events_to_wire_format():
    sess = Session("s1")
    sess.append(SessionEventType.USER_MESSAGE.value,
                 {"message": {"role": "user", "content": "算一下"}})
    sess.append(SessionEventType.ASSISTANT_MESSAGE.value, {
        "message": {
            "role": "assistant",
            "content": "",
            "visibility": "internal",
            "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "calculator", "arguments": {"expression": "1+1"}}}
            ],
        }
    })
    sess.append(SessionEventType.TOOL_RESULT.value, {
        "message": {"role": "tool", "tool_call_id": "c1", "content": "2"}
    })

    msgs = sess.derive_messages()
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assistant = msgs[1]
    assert "visibility" not in assistant
    args = assistant["tool_calls"][0]["function"]["arguments"]
    assert isinstance(args, str) and json.loads(args) == {"expression": "1+1"}
    assert msgs[2]["tool_call_id"] == "c1"