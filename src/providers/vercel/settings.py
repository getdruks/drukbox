from pydantic import Field
from pydantic_settings import SettingsConfigDict

from core.settings import ProviderSettings


class VercelSettings(ProviderSettings):
    model_config = SettingsConfigDict(env_prefix="VERCEL_")

    token: str
    team_id: str
    project_id: str
    default_image: str
    vcpus: int = 2
    max_lifetime_seconds: int = Field(default=2700, gt=0)
    api_timeout: float = Field(default=150, gt=0)
    bootstrap_ssh_timeout_seconds: float = Field(default=120, gt=0)
