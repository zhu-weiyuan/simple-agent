# -*- coding: utf-8 -*-
"""网页登录链路端到端回归：/api/auth/login 拿 JWT，再只带 Bearer 调 /api/chat。"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 避免模块级缺配置报错；测试内用 monkeypatch 覆盖关键环境变量
os.environ.setdefault("OPENAI_API_KEY", "test-key")
os.environ.setdefault("OPENAI_BASE_URL", "https://api.example.test")

import app_prod  # noqa: E402
from my_agent.memory.sqlite_store import SqliteConversationStore  # noqa: E402
from my_agent.session_manager import SessionManager  # noqa: E402


def test_login_jwt_can_call_chat_without_api_key(monkeypatch, tmp_path):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "0")
    monkeypatch.setenv("API_KEYS", "web-secret")
    monkeypatch.setenv("JWT_SECRET", "x" * 32)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)

    class FakeUserStore:
        def login_or_register(self, username, password=None):
            return SimpleNamespace(
                user_id="u-web-e2e", username=username, has_password=True
            )

    class FakeAsyncLLM:
        async def aclose(self):
            return None

    async def fake_arun(message, **kwargs):
        return {
            "content": f"mock:{message}",
            "stop_reason": "stop",
            "usage": {"total_tokens": 1},
            "model": "test-model",
        }

    monkeypatch.setattr(app_prod, "user_store", FakeUserStore())
    monkeypatch.setattr(app_prod, "async_llm", FakeAsyncLLM())
    monkeypatch.setattr(
        app_prod,
        "user_memory",
        SimpleNamespace(build_background_block=lambda *_: ""),
    )
    monkeypatch.setattr(
        app_prod, "_schedule_memory_extraction", lambda *args, **kwargs: None
    )

    store = SqliteConversationStore(str(tmp_path / "e2e.db"))
    manager = SessionManager(
        system_prompt=app_prod.compose_system_prompt(app_prod.SYSTEM_PROMPT),
        store=store,
        max_sessions=20,
    )
    monkeypatch.setattr(app_prod, "session_manager", manager)

    with TestClient(app_prod.app) as client:
        monkeypatch.setattr(app_prod.engine, "arun_with_dsh", fake_arun)

        login = client.post(
            "/api/auth/login", json={"username": "zwy", "password": "test123"}
        )
        assert login.status_code == 200, login.text
        login_data = login.json()
        token = login_data["token"]
        assert token

        # 复现网页端行为：不发送 X-API-Key，只发送 Bearer JWT + X-User-Id
        chat = client.post(
            "/api/chat",
            json={"message": "hello"},
            headers={
                "Authorization": f"Bearer {token}",
                "X-User-Id": login_data["user_id"],
            },
        )
        assert chat.status_code == 200, chat.text
        body = chat.json()
        assert body["reply"] == "mock:hello"
        assert body["session_id"]

        # 无任何凭证仍然拒绝
        unauth = client.post("/api/chat", json={"message": "hello"})
        assert unauth.status_code == 401