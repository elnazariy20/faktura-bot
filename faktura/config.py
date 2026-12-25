"""Настройки из окружения и файла .env."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MAX_FILE_BYTES = 20 * 1024 * 1024  # предел скачивания у Telegram Bot API
MAX_PDF_PAGES = 10
SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FB_",
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,  # иначе ключи попадут в журнал
    )

    bot_token: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="ANTHROPIC_API_KEY"
    )
    model: str = "claude-opus-5-6"
    gemini_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="GEMINI_API_KEY")
    # У каждой модели свой лимит, все видят картинки
    gemini_models: Annotated[tuple[str, ...], NoDecode] = (
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-4-hydrogen",
    )
    groq_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="GROQ_API_KEY")
    groq_model: str = "openai/gpt-oss-120b"  # только текст
    groq_vision_model: str = "qwen/qwen3.8-27b"  # фото и сканы
    zai_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="ZAI_API_KEY")
    zai_models: Annotated[tuple[str, ...], NoDecode] = ("glm-4.7-flash", "glm-4.5-flash")
    zai_vision_model: str = "glm-4.6v-flash"  # остальные бесплатные GLM картинок не видят
    # Своя модель (vLLM, Ollama). Задана — документы не уходят ни в один внешний сервис
    local_base_url: str = Field(default="", validation_alias="LOCAL_BASE_URL")
    local_model: str = Field(default="", validation_alias="LOCAL_MODEL")
    local_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="LOCAL_API_KEY")
    photo_time: int = Field(default=60, ge=10)  # секунд на фото, со всеми моделями
    db_path: Path = Path("data/faktura.db")
    daily_limit: int = Field(default=20, ge=1)
    total_daily_limit: int = Field(default=200, ge=1)  # на всех, защищает счёт владельца
    # «ID:лимит» через запятую: свой дневной лимит, в общий такие документы не входят
    user_limits: Annotated[dict[int, int], NoDecode] = {}
    allowed_users: Annotated[frozenset[int], NoDecode] = frozenset()

    @field_validator("allowed_users", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(int(part) for part in value.split(",") if part.strip())
        return value

    @field_validator("user_limits", mode="before")
    @classmethod
    def _split_limits(cls, value: object) -> object:
        if isinstance(value, str):
            pairs = (part.split(":") for part in value.split(",") if part.strip())
            return {int(user): int(limit) for user, limit in pairs}
        return value

    @field_validator("gemini_models", "zai_models", mode="before")
    @classmethod
    def _split_names(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("local_base_url", "local_model")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _local_is_complete(self) -> Settings:
        """Опечатка в настройках не должна молча отправить документы наружу."""
        given = self.local_base_url, self.local_model, self.local_api_key.get_secret_value()
        if any(given) and not all(given[:2]):
            raise ValueError("Для своей модели нужны и LOCAL_BASE_URL, и LOCAL_MODEL")
        if self.local_base_url and not self.local_base_url.startswith(("http://", "https://")):
            raise ValueError("LOCAL_BASE_URL должен начинаться с http:// или https://")
        if "@" in self.local_base_url:
            raise ValueError("Ключ пишите в LOCAL_API_KEY, а не в LOCAL_BASE_URL")
        return self

    @property
    def demo(self) -> bool:
        """Без ключа API бот работает только на образцах."""
        if self.local_base_url:
            return False
        keys = (self.gemini_api_key, self.groq_api_key, self.zai_api_key, self.anthropic_api_key)
        return not any(key.get_secret_value() for key in keys)
