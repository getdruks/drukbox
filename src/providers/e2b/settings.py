from pydantic import Field
from pydantic_settings import SettingsConfigDict

from core.settings import ProviderSettings


class E2BSettings(ProviderSettings):
    model_config = SettingsConfigDict(env_prefix="E2B_")

    api_key: str
    default_image: str
    max_lifetime_seconds: int = Field(default=3600, gt=0)
    api_timeout: float = Field(default=150, gt=0)
    bootstrap_ssh_timeout_seconds: float = Field(default=120, gt=0)
