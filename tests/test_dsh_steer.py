"""Active-run message injection (NEXT_TURN / NEXT_STEP)."""
from types import SimpleNamespace

from my_agent.core.engine import QueryEngine
from my_agent.dsh_state_machine import PhaseKind
from my_agent.loop import SimpleAgentLoop


class _FakeDSHLoop:
    def __init__(self, kind):
        self.phase = SimpleNamespace(kind=kind)
        self.followups = []
        self.steers = []
        self.cancelled = 0

    def followup(self, message):
        self.followups.append(message)

    def enqueue_followup(self, message):
        self.followups.append(message)

    def steer(self, message):
        self.steers.append(message)

    def cancel(self):
        self.cancelled += 1


def test_enqueue_active_message_without_active_loop_returns_false():
    engine = QueryEngine.__new__(QueryEngine)
    engine._active_dsh_loops = {}
    assert engine.enqueue_active_message("sid", "hi", "next_turn") is False


def test_enqueue_active_message_routes_modes():
    engine = QueryEngine.__new__(QueryEngine)
    loop = _FakeDSHLoop(PhaseKind.RUNNING)
    engine._active_dsh_loops = {"sid": loop}

    assert engine.enqueue_active_message("sid", "later", "next_turn") is True
    assert engine.enqueue_active_message("sid", "now", "next_step") is True
    assert loop.followups == ["later"]
    assert loop.steers == ["now"]


def test_cancel_active_message_calls_loop_cancel():
    engine = QueryEngine.__new__(QueryEngine)
    loop = _FakeDSHLoop(PhaseKind.RUNNING)
    engine._active_dsh_loops = {"sid": loop}
    assert engine.cancel_active_message("sid") is True
    assert loop.cancelled == 1
    assert engine.cancel_active_message("missing") is False


def test_wrapper_steer_falls_back_to_followup_when_idle():
    wrapper = SimpleAgentLoop.__new__(SimpleAgentLoop)
    wrapper._session_state = []
    wrapper._dsh_loop = _FakeDSHLoop(PhaseKind.IDLE)

    wrapper.steer("queued")
    assert wrapper._dsh_loop.steers == []
    assert wrapper._dsh_loop.followups == ["queued"]
    assert len(wrapper._session_state) == 1