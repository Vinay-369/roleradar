import httpx

from app.core.ai_service.providers.base import AIProvider
from app.core.ai_service.providers.ollama_provider import OllamaProvider
from app.core.config import Settings


class PrimaryLocalBackupProvider:
    """Use a cloud primary and fall back to a local Ollama model."""

    def __init__(self, settings: Settings, primary: AIProvider):
        self._settings = settings
        self._primary = primary
        self._backup = OllamaProvider(settings)
        self._model = getattr(primary, "_model", settings.CLOUD_FALLBACK_MODEL)
        self._used_backup = False

    @property
    def used_backup(self) -> bool:
        return self._used_backup

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool = False,
        model_override: str | None = None,
    ) -> str:
        self._used_backup = False
        try:
            return await self._primary.complete(
                system_prompt,
                user_prompt,
                json_mode=json_mode,
                model_override=model_override,
            )
        except (httpx.HTTPError, RuntimeError, ValueError):
            self._used_backup = True
            local_model = self._settings.OLLAMA_CHAT_MODEL or self._settings.OLLAMA_MODEL
            return await self._backup.complete(
                system_prompt,
                user_prompt,
                json_mode=json_mode,
                model_override=local_model,
            )
