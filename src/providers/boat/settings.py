from pydantic import Field
from pydantic_settings import SettingsConfigDict

from core.settings import ProviderSettings


class BoatSettings(ProviderSettings):
    model_config = SettingsConfigDict(env_prefix="BOAT_")

    api_token: str
    api_url: str = "https://boat.dev/api/v1"
    default_image: str = "default"
    instance_type: str = "default"
    api_timeout: float = Field(default=30, gt=0)
    provision_timeout: float = Field(default=300, gt=0)
    bootstrap_ssh_timeout_seconds: float = Field(default=120, gt=0)
    tailnet: bool = False
