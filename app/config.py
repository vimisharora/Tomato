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


settings = Settings()
