# -*- coding: utf-8 -*-
"""SA-04: auth_required 旁路只在非生产环境生效的单元测试。

不启动服务、不联网，直接调用装饰器包装后的异步函数。
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 避免模块级缺配置报错；测试内用 monkeypatch 逐个覆盖
os.environ.setdefault("OPENAI_API_KEY", "test-key")
os.environ.setdefault("OPENAI_BASE_URL", "https://api.example.test")

from app_prod import auth_required  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def _run(wrapped, request=None, kwargs=None):
    import asyncio
    return asyncio.run(wrapped(**(kwargs or {}), request=request))


@pytest.fixture
def decorated():
    @auth_required
    async def handler(request=None):
        return "ok"
    return handler


def _req(headers=None):
    return SimpleNamespace(headers=headers or {})


def test_bypass_off_with_api_keys_rejects_missing_key(decorated, monkeypatch):
    """旁路关闭 + 配置 API_KEYS 时，无 X-API-Key 必须 401。"""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "0")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("API_KEYS", "secret-key")
    with pytest.raises(HTTPException) as exc:
        _run(decorated, request=_req({}))
    assert exc.value.status_code == 401


def test_bypass_off_with_api_keys_accepts_valid_key(decorated, monkeypatch):
    """旁路关闭 + 正确 X-API-Key 放行。"""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "0")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("API_KEYS", "secret-key")
    result = _run(decorated, request=_req({"X-API-Key": "secret-key"}))
    assert result == "ok"


def test_bypass_on_non_production_passes_without_key(decorated, monkeypatch):
    """旁路开启 + 非生产环境，无 key 放行（dev 兼容行为保留）。"""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "1")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("API_KEYS", "secret-key")
    result = _run(decorated, request=_req({}))
    assert result == "ok"


def test_bypass_on_production_still_rejects_without_key(decorated, monkeypatch):
    """生产环境即使 DEV_AUTH_BYPASS=1 也不放行，无 key 必须 401。"""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "1")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("API_KEYS", "secret-key")
    with pytest.raises(HTTPException) as exc:
        _run(decorated, request=_req({}))
    assert exc.value.status_code == 401


def test_bypass_on_production_accepts_valid_key(decorated, monkeypatch):
    """生产环境旁路失效，但正确 key 仍放行。"""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "1")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("API_KEYS", "secret-key")
    result = _run(decorated, request=_req({"X-API-Key": "secret-key"}))
    assert result == "ok"


def test_bypass_off_with_api_keys_accepts_valid_jwt(decorated, monkeypatch):
    """网页登录拿到的 Bearer JWT 应与 X-API-Key 等价放行。"""
    from my_agent import auth as auth_mod

    monkeypatch.setenv("DEV_AUTH_BYPASS", "0")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("API_KEYS", "secret-key")
    token = auth_mod.issue_token("u-web", username="zwy")
    result = _run(decorated, request=_req({"Authorization": f"Bearer {token}"}))
    assert result == "ok"


def test_bypass_off_with_api_keys_rejects_invalid_jwt(decorated, monkeypatch):
    """伪造/损坏的 Bearer JWT 仍然 401。"""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "0")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("API_KEYS", "secret-key")
    with pytest.raises(HTTPException) as exc:
        _run(decorated, request=_req({"Authorization": "Bearer not-a-valid-token"}))
    assert exc.value.status_code == 401
