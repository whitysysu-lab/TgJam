from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    BOT_TOKEN: str = ""
    DATABASE_URL: str = ""
    WEBAPP_URL: str = ""
    WEBHOOK_SECRET: str = "dev-webhook-secret"
    ALLOW_DEV_AUTH: bool = False
    ROOM_IDLE_TTL_SECONDS: int = 7200

    @property
    def normalized_webapp_url(self) -> str:
        return self.WEBAPP_URL.rstrip("/")


settings = Settings()
