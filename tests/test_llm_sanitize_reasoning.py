# -*- coding: utf-8 -*-
"""SA 第3步: _merge_reasoning 清理 message/delta 上的 reasoning 与 reasoning_content。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _sut():
    from my_agent.llm import _merge_reasoning
    return _merge_reasoning


def test_message_reasoning_content_dropped():
    merge = _sut()
    data = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "最终回答",
                "reasoning_content": "让我先思考...",
            }
        }]
    }
    out = merge(data)
    msg = out["choices"][0]["message"]
    assert "reasoning_content" not in msg
    assert msg["content"] == "最终回答"
    assert msg["role"] == "assistant"


def test_message_reasoning_dropped_sensenova_field():
    """商汤网关把思维链放在 message.reasoning。"""
    merge = _sut()
    data = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "最终回答",
                "reasoning": "内部思维链不应持久化",
            }
        }]
    }
    out = merge(data)
    msg = out["choices"][0]["message"]
    assert "reasoning" not in msg
    assert "reasoning_content" not in msg
    assert msg["content"] == "最终回答"


def test_message_both_reasoning_fields_dropped():
    merge = _sut()
    data = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "最终回答",
                "reasoning_content": "A",
                "reasoning": "B",
                "tool_calls": [{"id": "c1", "type": "function",
                                "function": {"name": "calculator", "arguments": "{}"}}],
            }
        }]
    }
    out = merge(data)
    msg = out["choices"][0]["message"]
    assert "reasoning" not in msg
    assert "reasoning_content" not in msg
    # 正常字段（含 tool_calls）不受影响
    assert msg["content"] == "最终回答"
    assert msg["tool_calls"][0]["function"]["name"] == "calculator"


def test_delta_reasoning_fields_dropped():
    merge = _sut()
    data = {
        "choices": [{
            "delta": {
                "role": "assistant",
                "content": "片段",
                "reasoning": "思维片段",
                "reasoning_content": "另一种思维字段",
            }
        }]
    }
    out = merge(data)
    delta = out["choices"][0]["delta"]
    assert "reasoning" not in delta
    assert "reasoning_content" not in delta
    assert delta["content"] == "片段"


def test_payload_without_reasoning_untouched():
    merge = _sut()
    data = {
        "choices": [{
            "message": {"role": "assistant", "content": "纯回答"},
            "delta": {"content": "纯片段"},
        }]
    }
    out = merge(data)
    assert out["choices"][0]["message"]["content"] == "纯回答"
    assert out["choices"][0]["delta"]["content"] == "纯片段"
