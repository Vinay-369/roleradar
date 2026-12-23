import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from app.core.ai_service.service import AIService, GeminiBackupReply, ProviderNotice
from app.core.config import Settings
from app.modules.chatbot.context import CopilotContext


def settings(**overrides):
    values = dict(
        AI_PROVIDER="ollama", OLLAMA_CHAT_MODEL="local-only",
        CLOUD_FALLBACK_PROVIDER="gemini", CLOUD_FALLBACK_MODEL="gemini-test",
        CLOUD_FALLBACK_API_KEY="synthetic-test-key", COPILOT_GEMINI_FALLBACK_SECONDS=0.05,
        COPILOT_REQUEST_TIMEOUT_SECONDS=10, COPILOT_MODEL=None,
    )
    return Settings(_env_file=None, **{**values, **overrides})


@pytest.fixture
def gemini(monkeypatch):
    response = httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"thought": True, "text": "internal"}, {"text": "Answer"}, {"text": " here"},
    ]}}]})
    post = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return post


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["slow", "offline", "empty"])
async def test_local_failure_uses_gemini_once(mode, gemini):
    service = AIService(settings())
    cancelled = asyncio.Event()

    async def local(**kwargs):
        assert kwargs["model_override"] == "local-only"
        if mode == "offline":
            raise httpx.ConnectError("unavailable")
        if mode == "empty":
            return " "
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.set()

    service._provider.complete = local
    result = await service.chat(CopilotContext(user_id="test"), "My skills?")
    assert isinstance(result, GeminiBackupReply)
    assert result.startswith("Answer here") and "Gemini backup" in result
    assert cancelled.is_set() == (mode == "slow")
    gemini.assert_awaited_once()
    assert "gemini-test:generateContent" in gemini.await_args.args[0]
    assert service._provider.complete is local


@pytest.mark.asyncio
async def test_backup_flag_is_scoped_to_one_turn_and_persisted(gemini):
    from bson import ObjectId
    from mongomock_motor import AsyncMongoMockClient
    from app.modules.chatbot.routes import get_legacy_history, send_message
    from app.modules.chatbot.schemas import ChatRequest

    db = AsyncMongoMockClient()["copilot_backup"]
    user = {"_id": ObjectId()}
    service = AIService(settings())
    service._provider.complete = AsyncMock(side_effect=[httpx.ConnectError("offline"), "Local answer"])
    first = await send_message(ChatRequest(message="What should I study?"), user, service, db)
    second = await send_message(
        ChatRequest(message="What next?", conversation_id=first.conversation_id), user, service, db
    )
    assert first.is_fallback and not second.is_fallback
    history = await get_legacy_history(user, db)
    assert [m.is_fallback for m in history.messages if m.role == "assistant"] == [True, False]
    gemini.assert_awaited_once()


@pytest.mark.asyncio
async def test_fast_local_and_disabled_backup_do_not_contact_cloud(gemini):
    service = AIService(settings())
    service._provider.complete = AsyncMock(return_value="Local answer")
    assert await service.chat(CopilotContext(user_id="test"), "Hi") == "Local answer"
    service = AIService(settings(COPILOT_GEMINI_FALLBACK_SECONDS=None))
    service._provider.complete = AsyncMock(side_effect=httpx.ConnectError("offline"))
    assert isinstance(await service.chat(CopilotContext(user_id="test"), "Hi"), ProviderNotice)
    gemini.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_gemini_ignores_local_model_and_never_retries_itself(gemini):
    service = AIService(settings(AI_PROVIDER="cloud_fallback"))
    gemini.return_value = httpx.Response(429, text="private upstream details")
    result = await service.chat(CopilotContext(user_id="test"), "Hi")
    gemini.assert_awaited_once()
    assert "gemini-test:generateContent" in gemini.await_args.args[0]
    assert "quota" in result and "private" not in result and "Ollama" not in result


@pytest.mark.parametrize("override", [
    {"CLOUD_FALLBACK_API_KEY": ""}, {"CLOUD_FALLBACK_PROVIDER": "openai"},
    {"COPILOT_GEMINI_FALLBACK_SECONDS": 10},
])
def test_invalid_local_backup_configuration(override):
    with pytest.raises(ValidationError):
        settings(**override)
