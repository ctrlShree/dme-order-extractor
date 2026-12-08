from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_JWT_SECRET = "change-me-to-a-long-random-string"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Required: the app refuses to start without it rather than using a weak default.
    jwt_secret: str
    jwt_expire_minutes: int = 60

    database_url: str = "sqlite:///./dme_orders.db"

    # Optional at boot; uploads return 503 if missing.
    gemini_api_key: str = ""
    gemini_model: str = ""

    max_upload_mb: int = 20

    @field_validator("jwt_secret")
    @classmethod
    def jwt_secret_is_strong(cls, v: str) -> str:
        if v == PLACEHOLDER_JWT_SECRET:
            raise ValueError("JWT_SECRET is still the .env.example placeholder; set a random value")
        if len(v) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
