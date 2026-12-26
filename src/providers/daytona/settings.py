from pydantic import Field
from pydantic_settings import SettingsConfigDict

from core.settings import ProviderSettings


class DaytonaSettings(ProviderSettings):
    model_config = SettingsConfigDict(env_prefix="DAYTONA_")

    api_key: str
    default_image: str
    target: str
    api_timeout: float = Field(default=150, gt=0)
    lifecycle_timeout_seconds: float = Field(default=180, gt=0)
    bootstrap_ssh_timeout_seconds: float = Field(default=120, gt=0)
