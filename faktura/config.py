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
    groq_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="GROQ_API_KEY")
    groq_model: str = "openai/gpt-oss-120b"  # только текст
    groq_vision_model: str = "qwen/qwen3.8-27b"  # фото и сканы
    db_path: Path = Path("data/faktura.db")
    daily_limit: int = Field(default=20, ge=1)
    total_daily_limit: int = Field(default=200, ge=1)  # на всех, защищает счёт владельца
    allowed_users: Annotated[frozenset[int], NoDecode] = frozenset()

    @field_validator("allowed_users", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(int(part) for part in value.split(",") if part.strip())
        return value

    @property
    def demo(self) -> bool:
        """Без ключа API бот работает только на образцах."""
        keys = (self.groq_api_key, self.anthropic_api_key)
        return not any(key.get_secret_value() for key in keys)
