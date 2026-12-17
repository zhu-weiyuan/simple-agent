from __future__ import annotations

from types import SimpleNamespace

from my_agent.compaction import CompactionEngine


def test_extract_content_handles_object_dict_and_none():
    obj = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="hello"))])
    assert CompactionEngine._extract_content(obj) == "hello"
    assert CompactionEngine._extract_content({"choices": [{"message": {"content": "hi"}}]}) == "hi"
    assert CompactionEngine._extract_content(None) == ""


def test_summarize_with_llm_returns_model_summary():
    calls = []

    class FakeEngine:
        system_prompt_base = "SYS"

        @staticmethod
        def _llm_call_fn(messages, tools):
            calls.append(messages)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="## Primary Request and Intent\n- keep me"))])

    ce = CompactionEngine(FakeEngine())
    out = ce._summarize_with_llm("SYS", [], [{"role": "user", "content": "hi"}])
    assert out.startswith("## Primary Request and Intent")
    assert calls and calls[0][-1]["role"] == "user"


def test_summarize_with_llm_falls_back_when_llm_empty_or_fails():
    class EmptyEngine:
        system_prompt_base = "SYS"

        @staticmethod
        def _llm_call_fn(messages, tools):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))])

    ce = CompactionEngine(EmptyEngine())
    out = ce._summarize_with_llm("SYS", [], [{"role": "user", "content": "请记住暗号是蓝色的鲸鱼"}])
    assert "蓝色的鲸鱼" in out  # 回退到确定性摘要，保留关键片段

    class BrokenEngine:
        system_prompt_base = "SYS"

        @staticmethod
        def _llm_call_fn(messages, tools):
            raise RuntimeError("boom")

    ce2 = CompactionEngine(BrokenEngine())
    out2 = ce2._summarize_with_llm("SYS", [], [{"role": "user", "content": "请记住暗号是红色的狐狸"}])
    assert "红色的狐狸" in out2