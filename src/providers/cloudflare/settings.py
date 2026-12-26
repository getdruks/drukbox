from pydantic import Field
from pydantic_settings import SettingsConfigDict

from core.settings import ProviderSettings


class CloudflareSettings(ProviderSettings):
    model_config = SettingsConfigDict(env_prefix="CLOUDFLARE_")

    worker_url: str
    worker_token: str
    default_image: str = "base"
    instance_type: str = "standard-1"
    api_timeout: float = Field(default=150, gt=0)
    bootstrap_ssh_timeout_seconds: float = Field(default=120, gt=0)
