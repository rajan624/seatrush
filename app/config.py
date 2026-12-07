from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./seatrush.db"
    redis_url: str = ""            # empty => in-process broadcast (single server only)
    hold_seconds: int = 300        # how long a selected seat is reserved for you
    max_seats_per_booking: int = 6
    demo_unsafe: bool = True       # enables /book_naive for the race-condition demo
    sweep_every_seconds: float = 5

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.6-flash"
    llm_timeout_seconds: float = 15


@lru_cache
def get_settings() -> Settings:
    return Settings()
