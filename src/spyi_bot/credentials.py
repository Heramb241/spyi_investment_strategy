"""Secrets from .env / environment. Values are SecretStr so they never appear in repr, logs or errors.

Real environment variables override .env. The .env file is operator-only and gitignored.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

DEFAULT_ENV_PATH = Path(".env")

T212_BASE_URLS = {
    "live": "https://live.trading212.com/api/v0",
    "demo": "https://demo.trading212.com/api/v0",
}

_KEYS = ("T212_API_KEY", "T212_API_SECRET", "T212_ENV", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
         "TELEGRAM_ALLOWED_USER_ID")


class CredentialsError(Exception):
    """Required secrets missing or malformed. Message never contains secret values."""


class Credentials(BaseModel):
    model_config = ConfigDict(frozen=True)

    t212_api_key: SecretStr
    t212_api_secret: SecretStr
    t212_env: Literal["live", "demo"]
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: Annotated[str, Field(pattern=r"^-?\d+$")] | None = None
    telegram_allowed_user_id: Annotated[str, Field(pattern=r"^\d+$")] | None = None   # defaults to chat id

    @property
    def t212_base_url(self) -> str:
        return T212_BASE_URLS[self.t212_env]

    @property
    def telegram_configured(self) -> bool:
        return self.telegram_bot_token is not None and bool(self.telegram_chat_id)


def load_credentials(env_path: Path = DEFAULT_ENV_PATH) -> Credentials:
    file_values = dotenv_values(env_path) if env_path.exists() else {}
    merged: dict[str, str] = {}
    for key in _KEYS:
        value = os.environ.get(key) or file_values.get(key) or ""
        value = value.strip()
        if value:
            merged[key.lower()] = value

    missing = [k for k in ("T212_API_KEY", "T212_API_SECRET") if k.lower() not in merged]
    if missing:
        where = str(env_path) if env_path.exists() else f"{env_path} (file not found)"
        raise CredentialsError(f"missing {', '.join(missing)} in environment or {where}")
    merged.setdefault("t212_env", "live")

    try:
        return Credentials.model_validate(merged)
    except ValidationError as e:
        # Report only field names and error types, never input values.
        fields = ", ".join(".".join(str(p) for p in err["loc"]) for err in e.errors())
        raise CredentialsError(f"invalid credential settings: {fields}") from None
