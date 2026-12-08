from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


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


@lru_cache
def get_settings() -> Settings:
    return Settings()
