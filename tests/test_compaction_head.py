from __future__ import annotations

from types import SimpleNamespace

from my_agent.compaction import CompactionConfig, CompactionEngine
from my_agent.types.message import Message, Role
from my_agent.types.session import SessionState


class _FakeEngine:
    system_prompt_base = "SYS"
    context_window = 100000
    tool_registry = SimpleNamespace(all_schemas=lambda: [])

    def __init__(self) -> None:
        self.calls = []

    def _llm_call_fn(self, messages, tools):
        self.calls.append(messages)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="## Primary Request and Intent\n- 继续当前任务"
        ))])


def _append_turn(session: SessionState, user: str, assistant: str) -> None:
    session.append(Message.user(user))
    session.append(Message.assistant(assistant))


def test_compaction_preserves_complete_head_turn_for_prefix_cache():
    engine = _FakeEngine()
    compaction = CompactionEngine(
        engine,
        CompactionConfig(threshold_ratio=0.1, retain_ratio=0.1, head_turns=1),
    )
    session = SessionState.create("SYS")
    _append_turn(session, "最初目标：" + "保留这段", "确认目标")
    for index in range(6):
        _append_turn(
            session,
            f"后续问题 {index}: " + "内容" * 80,
            f"后续回答 {index}: " + "内容" * 80,
        )

    result = compaction.force_compact(session)

    assert result is not None
    messages = session.messages
    # system + head 原样保留，摘要紧跟 head 之后。
    assert messages[0].role == Role.SYSTEM
    assert messages[0].content == "SYS"
    assert messages[1].content.startswith("最初目标")
    assert messages[2].content == "确认目标"
    assert messages[3].role == Role.USER
    assert "<compacted-summary>" in messages[3].content
    assert len(messages) < 16
    # 摘要区域从 head 之后开始，不重复摘要 head。
    assert all(
        "最初目标" not in (message.get("content") or "")
        for message in engine.calls[0]
    )


def test_compaction_does_not_preserve_malformed_head_turn():
    engine = _FakeEngine()
    compaction = CompactionEngine(
        engine,
        CompactionConfig(threshold_ratio=0.1, retain_ratio=0.1, head_turns=1),
    )
    session = SessionState.create("SYS")
    session.append(Message.user("最早的不完整目标"))
    session.append(Message.tool_result("orphan-call", "孤立工具结果 " * 50))
    for index in range(5):
        _append_turn(
            session,
            f"后续问题 {index}: " + "内容" * 80,
            f"后续回答 {index}: " + "内容" * 80,
        )

    result = compaction.force_compact(session)

    assert result is not None
    messages = session.messages
    assert messages[0].content == "SYS"
    # 首轮不是完整 assistant 结束的轮次，不作为 head 保留。
    assert messages[1].role == Role.USER
    assert "<compacted-summary>" in messages[1].content