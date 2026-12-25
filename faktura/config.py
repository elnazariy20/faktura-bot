"""Настройки из окружения и файла .env."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MAX_FILE_BYTES = 20 * 1024 * 1024  # предел скачивания у Telegram Bot API
MAX_PDF_PAGES = 10
SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FB_", env_file=".env", extra="ignore", populate_by_name=True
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

    @property
    def demo(self) -> bool:
        """Без ключа API бот работает только на образцах."""
        keys = (self.gemini_api_key, self.groq_api_key, self.zai_api_key, self.anthropic_api_key)
        return not any(key.get_secret_value() for key in keys)
