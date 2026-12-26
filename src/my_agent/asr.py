"""Server-side speech recognition for SimpleAgent (SiliconFlow SenseVoiceSmall).

Why not browser Web Speech API? Chrome's built-in ``SpeechRecognition`` connects to
Google servers, which is unreachable in many networks.  SimpleAgent therefore
captures microphone audio locally via Web Audio (16 kHz mono PCM16) and posts it
to ``/api/voice/transcribe``, which forwards a WAV container to the configured
OpenAI-compatible ASR endpoint.  Same provider family and credentials as the
customer-service project's working voice pipeline.
"""
from __future__ import annotations

import io
import os
import time
import wave
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

import httpx

TARGET_SAMPLE_RATE = 16000
MIN_AUDIO_SECONDS = 0.2
MAX_AUDIO_SECONDS = 60.0
MAX_PCM_BYTES = int(TARGET_SAMPLE_RATE * 2 * MAX_AUDIO_SECONDS)  # 1.92 MB @16k
DEFAULT_MODEL = "FunAudioLLM/SenseVoiceSmall"
DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class VoiceASRError(RuntimeError):
    """Raised for user-visible ASR failures, with an HTTP status hint."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def _load_dotenv_fallback(root: Path = _PROJECT_ROOT) -> Dict[str, str]:
    env_path = root / ".env"
    values: Dict[str, str] = {}
    if not env_path.is_file():
        return values
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                values[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        return {}
    return values


def resolve_asr_config(overrides: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Resolve ASR config from explicit overrides > os.environ > project .env."""
    overrides = dict(overrides or {})
    dotenv = _load_dotenv_fallback()

    def get(*names: str, default: str = "") -> str:
        for source in (overrides, os.environ, dotenv):
            for name in names:
                val = str(source.get(name, "") or "").strip()
                if val:
                    return val
        return default

    api_key = get("SILICONFLOW_API_KEY", "EMBEDDING_API_KEY")
    base_url = get("SILICONFLOW_BASE_URL")
    if not base_url:
        emb_base = get("EMBEDDING_BASE_URL")
        # Only reuse EMBEDDING_BASE_URL when it points at SiliconFlow; otherwise
        # keep the dedicated SiliconFlow endpoint rather than posting audio to
        # an arbitrary embedding gateway.
        if "siliconflow" in emb_base.lower():
            base_url = emb_base
        else:
            base_url = DEFAULT_BASE_URL
    model = get("SILICONFLOW_ASR_MODEL", default=DEFAULT_MODEL)
    try:
        timeout = float(get("SILICONFLOW_VOICE_TIMEOUT_SECONDS", default="60"))
    except ValueError:
        timeout = 60.0
    return {
        "api_key": api_key,
        "base_url": base_url.rstrip("/"),
        "model": model,
        "timeout": str(max(5.0, min(timeout, 120.0))),
    }


def resample_pcm16(audio_data: bytes, src_rate: int, dst_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    """Pure-Python linear resampling of mono signed 16-bit little-endian PCM."""
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("sample_rate must be positive")
    usable = len(audio_data) - (len(audio_data) % 2)
    audio_data = audio_data[:usable]
    if src_rate == dst_rate or not audio_data:
        return audio_data
    total_in = len(audio_data) // 2
    out_count = max(1, round(total_in * dst_rate / src_rate))
    out = bytearray(out_count * 2)
    ratio = src_rate / dst_rate
    for i in range(out_count):
        pos = i * ratio
        left = int(pos)
        right = min(left + 1, total_in - 1)
        frac = pos - left
        s_left = int.from_bytes(audio_data[left * 2:left * 2 + 2], "little", signed=True)
        s_right = int.from_bytes(audio_data[right * 2:right * 2 + 2], "little", signed=True)
        val = int(round(s_left * (1.0 - frac) + s_right * frac))
        val = max(-32768, min(32767, val))
        out[i * 2:i * 2 + 2] = val.to_bytes(2, "little", signed=True)
    return bytes(out)


def pcm16_to_wav(audio_data: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    usable = len(audio_data) - (len(audio_data) % 2)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(audio_data[:usable])
    return buf.getvalue()


def validate_pcm_input(audio_data: bytes, sample_rate: int) -> None:
    if sample_rate < 8000 or sample_rate > 96000:
        raise VoiceASRError(f"不支持的采样率：{sample_rate}", status_code=400)
    max_bytes = int(sample_rate * 2 * MAX_AUDIO_SECONDS)
    if len(audio_data) > max_bytes:
        raise VoiceASRError("录音过长，单次语音输入请控制在 60 秒以内", status_code=413)
    min_bytes = int(sample_rate * 2 * MIN_AUDIO_SECONDS)
    if len(audio_data) < min_bytes:
        raise VoiceASRError("录音时间太短，请按住说话后再松开（至少 0.2 秒）", status_code=400)


async def transcribe_pcm16(
    audio_data: bytes,
    sample_rate: int = TARGET_SAMPLE_RATE,
    *,
    overrides: Optional[Mapping[str, str]] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Dict[str, Any]:
    """Transcribe raw mono PCM16 bytes into text via the hosted ASR endpoint.

    Raises ``VoiceASRError`` on any configuration, network, or upstream failure;
    never fabricates transcript text.
    """
    validate_pcm_input(audio_data, sample_rate)
    cfg = resolve_asr_config(overrides)
    if not cfg["api_key"]:
        raise VoiceASRError(
            "语音识别未配置密钥：请设置 SILICONFLOW_API_KEY 或 EMBEDDING_API_KEY",
            status_code=503,
        )
    pcm16k = resample_pcm16(audio_data, sample_rate, TARGET_SAMPLE_RATE)
    wav_bytes = pcm16_to_wav(pcm16k, TARGET_SAMPLE_RATE)
    url = f"{cfg['base_url']}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {cfg['api_key']}"}
    files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
    data = {"model": cfg["model"]}

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=float(cfg["timeout"]), transport=transport
        ) as client:
            resp = await client.post(url, headers=headers, files=files, data=data)
    except httpx.HTTPError as exc:
        raise VoiceASRError(f"语音识别服务连接失败：{type(exc).__name__}") from exc

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if resp.status_code != 200:
        detail = (resp.text or "")[:200]
        raise VoiceASRError(f"语音识别接口返回 {resp.status_code}：{detail}", status_code=502)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise VoiceASRError("语音识别接口返回了无法解析的数据") from exc
    text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
    # SenseVoice sometimes embeds special tags like <|zh|><|HAPPY|><|Speech|>.
    text = _clean_sensevoice_text(text)
    return {
        "text": text,
        "duration_ms": elapsed_ms,
        "provider": "siliconflow",
        "model": cfg["model"],
    }


def _clean_sensevoice_text(text: str) -> str:
    import re
    cleaned = re.sub(r"<\|[^|>]+\|>", "", text or "")
    return cleaned.strip()
