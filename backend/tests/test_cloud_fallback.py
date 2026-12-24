import json
import pytest
import httpx
from unittest.mock import AsyncMock
from app.core.config import Settings
from app.core.ai_service.factory import build_provider
from app.core.ai_service.providers.cloud_fallback_provider import CloudFallbackProvider
from app.core.ai_service.providers.primary_local_backup_provider import PrimaryLocalBackupProvider
from app.core.ai_service.service import AIService
from app.core.ai_service.schemas import TailoringResult


def test_cloud_fallback_requires_api_key():
    settings = Settings(CLOUD_FALLBACK_API_KEY="")
    with pytest.raises(RuntimeError, match="CLOUD_FALLBACK_API_KEY is not set"):
        CloudFallbackProvider(settings)


@pytest.mark.asyncio
async def test_gemini_fallback_call_structure(monkeypatch):
    captured_request = {}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured_request["url"] = url
            captured_request["json"] = json
            captured_request["headers"] = headers

            class MockResponse:
                status_code = 200

                def json(self):
                    return {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"text": '{"response": "Gemini response text"}'}
                                    ]
                                }
                            }
                        ]
                    }

            return MockResponse()

    monkeypatch.setattr("app.core.ai_service.providers.cloud_fallback_provider.httpx.AsyncClient", MockAsyncClient)

    settings = Settings(
        AI_PROVIDER="cloud_fallback",
        CLOUD_FALLBACK_PROVIDER="gemini",
        CLOUD_FALLBACK_API_KEY="test_gemini_key",
        CLOUD_FALLBACK_MODEL="gemini-2.0-flash",
    )
    provider = CloudFallbackProvider(settings)
    result = await provider.complete("System prompt", "User prompt", json_mode=True)

    assert "test_gemini_key" not in captured_request["url"]
    assert captured_request["headers"]["x-goog-api-key"] == "test_gemini_key"
    assert captured_request["json"]["generationConfig"]["response_mime_type"] == "application/json"
    assert "Gemini response text" in result


@pytest.mark.asyncio
async def test_gemini_primary_falls_back_to_phi4_mini():
    settings = Settings(
        AI_PROVIDER="cloud_fallback",
        CLOUD_FALLBACK_PROVIDER="gemini",
        CLOUD_FALLBACK_API_KEY="test_gemini_key",
        CLOUD_PRIMARY_BACKUP_PROVIDER="ollama",
        OLLAMA_MODEL="phi4-mini:latest",
    )
    primary = AsyncMock()
    primary.complete = AsyncMock(side_effect=RuntimeError("Gemini unavailable"))
    provider = PrimaryLocalBackupProvider(settings, primary)
    provider._backup.complete = AsyncMock(return_value="Offline Phi answer")

    result = await provider.complete("system", "question")

    assert result == "Offline Phi answer"
    assert provider.used_backup is True
    provider._backup.complete.assert_awaited_once()
    assert provider._backup.complete.await_args.kwargs["model_override"] == "phi4-mini:latest"


@pytest.mark.asyncio
async def test_openai_compatible_fallback_call_structure(monkeypatch):
    captured_request = {}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured_request["url"] = url
            captured_request["json"] = json
            captured_request["headers"] = headers

            class MockResponse:
                status_code = 200

                def json(self):
                    return {
                        "choices": [
                            {
                                "message": {
                                    "content": '{"response": "Groq response text"}'
                                }
                            }
                        ]
                    }

            return MockResponse()

    monkeypatch.setattr("app.core.ai_service.providers.cloud_fallback_provider.httpx.AsyncClient", MockAsyncClient)

    settings = Settings(
        AI_PROVIDER="cloud_fallback",
        CLOUD_FALLBACK_PROVIDER="groq",
        CLOUD_FALLBACK_API_KEY="test_groq_key",
        CLOUD_FALLBACK_MODEL="llama-3.3-70b-versatile",
    )
    provider = CloudFallbackProvider(settings)
    result = await provider.complete("System prompt", "User prompt", json_mode=True)

    assert captured_request["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert captured_request["headers"]["Authorization"] == "Bearer test_groq_key"
    assert captured_request["json"]["response_format"] == {"type": "json_object"}
    assert "Groq response text" in result


@pytest.mark.asyncio
async def test_ai_service_integration_with_cloud_fallback(monkeypatch):
    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            class MockResponse:
                status_code = 200

                def json(self):
                    return {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": (
                                                '{"changes": [{'
                                                '"change_id": "chg_1", '
                                                '"original": "Worked on backend.", '
                                                '"proposed": "Architected FastAPI backend services.", '
                                                '"reason": "Aligns with FastAPI requirement in JD.", '
                                                '"source_evidence": "Master resume mentions FastAPI projects.", '
                                                '"confidence": 0.95, '
                                                '"status": "PENDING"'
                                                '}]}'
                                            )
                                        }
                                    ]
                                }
                            }
                        ]
                    }

            return MockResponse()

    monkeypatch.setattr("app.core.ai_service.providers.cloud_fallback_provider.httpx.AsyncClient", MockAsyncClient)

    settings = Settings(
        AI_PROVIDER="cloud_fallback",
        CLOUD_FALLBACK_PROVIDER="gemini",
        CLOUD_FALLBACK_API_KEY="test_key",
    )
    ai_service = AIService(settings)

    from app.core.ai_service.schemas import StructuredTailoringResult

    tailoring_res = await ai_service.generate_resume_rewrite(
        master_resume_json='{"skills": ["Python", "FastAPI"]}',
        jd_text="Looking for FastAPI developer.",
        user_id="test_user"
    )

    assert isinstance(tailoring_res, StructuredTailoringResult)
    assert len(tailoring_res.changes) == 1
    assert tailoring_res.changes[0].proposed == "Architected FastAPI backend services."


@pytest.mark.asyncio
async def test_ai_service_reports_deterministic_fallback_when_model_fails():
    class UnavailableProvider:
        async def complete(self, *args, **kwargs):
            raise RuntimeError("simulated model outage")

    ai_service = AIService(Settings(AI_PROVIDER="mock", AI_MAX_RETRIES=0))
    ai_service._provider = UnavailableProvider()

    result = await ai_service.generate_resume_rewrite(
        master_resume_json=json.dumps({
            "summary": "Student software engineer with Python project experience.",
            "skills": ["Python"],
            "experience_bullets": [],
            "project_bullets": [],
        }),
        jd_text="Entry-level Python engineer",
    )

    assert result.generation_mode == "FALLBACK"
    assert "AI model was unavailable" in result.generation_notice


@pytest.mark.asyncio
async def test_lmstudio_provider_initialization_and_call(monkeypatch):
    from app.core.ai_service.providers.lmstudio_provider import LMStudioProvider

    settings = Settings(
        AI_PROVIDER="lmstudio",
        LMSTUDIO_BASE_URL="http://localhost:1234/v1",
        LMSTUDIO_MODEL="custom-local-model",
    )
    provider = build_provider(settings)
    assert isinstance(provider, LMStudioProvider)
    assert provider._base_url == "http://localhost:1234/v1"
    assert provider._model == "custom-local-model"

    captured = {}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            captured["url"] = url
            captured["json"] = json

            class MockResponse:
                status_code = 200

                def raise_for_status(self):
                    pass

                def json(self):
                    return {
                        "choices": [
                            {"message": {"content": "LM Studio generated text"}}
                        ]
                    }

            return MockResponse()

    monkeypatch.setattr("app.core.ai_service.providers.lmstudio_provider.httpx.AsyncClient", MockAsyncClient)
    res = await provider.complete("System prompt", "User prompt")
    assert res == "LM Studio generated text"
    assert captured["url"] == "http://localhost:1234/v1/chat/completions"
    assert captured["json"]["model"] == "custom-local-model"
