from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # hide_input_in_errors keeps secrets out of the logs when a setting is wrong
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str
    redis_url: str
    jwt_secret: str = Field(min_length=32)
    token_ttl_seconds: int = 24 * 60 * 60
    eval_enabled: bool = False

    # Without a secret, the payment webhook refuses everything
    payment_webhook_secret: str | None = None

    # Without a key, support answers come from a fixed template built from the same facts
    anthropic_api_key: str | None = None

    # "production" or "preview" on Vercel. It starts every Redis key, because they share one Redis
    environment: str = Field("local", validation_alias="VERCEL_ENV")

    offer_seconds: int = 30
    dispatch_retry_seconds: int = 20
    search_radius_km: float = 10


settings = Settings()
