"""Tests for SimpleAgent server-side ASR (SiliconFlow) and /api/voice/transcribe."""
import asyncio
import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from my_agent import asr  # noqa: E402
import app_prod  # noqa: E402
from my_agent import auth as auth_mod  # noqa: E402


def _pcm(duration_seconds=0.5, rate=16000, value=1200):
    import struct
    n = int(duration_seconds * rate)
    return struct.pack("<" + "h" * n, *([value] * n))


def test_resample_pcm16_changes_rate_and_preserves_dc_level():
    src = _pcm(0.2, rate=48000, value=1000)
    out = asr.resample_pcm16(src, 48000, 16000)
    assert len(out) == pytest.approx(int(0.2 * 16000) * 2, abs=4)
    # Constant input stays constant under linear resampling
    first = int.from_bytes(out[:2], "little", signed=True)
    assert abs(first - 1000) <= 2


def test_transcribe_pcm16_sends_wav_and_cleans_tags():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.content
        return httpx.Response(200, json={"text": "<|zh|><|Speech|>红米Note 18电池多大"})

    transport = httpx.MockTransport(handler)
    result = asyncio.run(asr.transcribe_pcm16(
        _pcm(0.5, 48000), 48000,
        overrides={"SILICONFLOW_API_KEY": "sk-test", "SILICONFLOW_BASE_URL": "https://api.siliconflow.cn/v1"},
        transport=transport,
    ))
    assert result["text"] == "红米Note 18电池多大"
    assert result["provider"] == "siliconflow"
    assert captured["url"] == "https://api.siliconflow.cn/v1/audio/transcriptions"
    assert captured["auth"] == "Bearer sk-test"
    assert b"audio.wav" in captured["body"] and b"SenseVoiceSmall" in captured["body"]
    assert b"RIFF" in captured["body"]  # WAV header wrapped from PCM16


def test_transcribe_pcm16_raises_on_upstream_401_without_fake_text():
    transport = httpx.MockTransport(lambda req: httpx.Response(401, json={"message": "bad key"}))
    with pytest.raises(asr.VoiceASRError) as exc:
        asyncio.run(asr.transcribe_pcm16(
            _pcm(0.5), 16000,
            overrides={"SILICONFLOW_API_KEY": "sk-wrong"},
            transport=transport,
        ))
    assert "401" in str(exc.value)


def test_transcribe_pcm16_rejects_too_short_audio():
    with pytest.raises(asr.VoiceASRError) as exc:
        asyncio.run(asr.transcribe_pcm16(b"\x00\x00" * 200, 16000))
    assert exc.value.status_code == 400


def test_transcribe_pcm16_missing_key_fails_closed(monkeypatch):
    monkeypatch.setattr(asr, "_load_dotenv_fallback", lambda root=None: {})
    for name in ("SILICONFLOW_API_KEY", "EMBEDDING_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(asr.VoiceASRError) as exc:
        asyncio.run(asr.transcribe_pcm16(_pcm(0.5), 16000, overrides={}))
    assert exc.value.status_code == 503


def test_voice_route_auth_and_contract(monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "0")
    monkeypatch.setenv("API_KEYS", "test-api-key")
    token = auth_mod.issue_token("voice-tester", username="voice-tester")

    calls = {}

    async def fake_transcribe(body, sample_rate=16000):
        calls["len"] = len(body)
        calls["rate"] = sample_rate
        return {"text": "红米手机保修多久", "duration_ms": 120, "provider": "siliconflow"}

    monkeypatch.setattr(asr, "transcribe_pcm16", fake_transcribe)
    with TestClient(app_prod.app) as client:
        unauth = client.post(
            "/api/voice/transcribe",
            content=_pcm(0.5),
            headers={"Content-Type": "application/octet-stream"},
        )
        assert unauth.status_code == 401

        ok = client.post(
            "/api/voice/transcribe?sample_rate=16000",
            content=_pcm(0.5),
            headers={
                "Content-Type": "application/octet-stream",
                "Authorization": f"Bearer {token}",
            },
        )
        assert ok.status_code == 200, ok.text
        data = ok.json()
        assert data["ok"] is True and data["text"] == "红米手机保修多久"
        assert data["provider"] == "siliconflow"
        assert calls["rate"] == 16000 and calls["len"] > 0
