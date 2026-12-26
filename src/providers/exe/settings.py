from pydantic import Field
from pydantic_settings import SettingsConfigDict

from core.settings import ProviderSettings


class ExeSettings(ProviderSettings):
    """exe.dev provider configuration."""

    model_config = SettingsConfigDict(env_prefix="EXE_")

    api_url: str = Field(
        default="https://exe.dev",
        description="Base URL for the exe.dev exec API.",
    )
    api_token: str = Field(
        description="Bearer token used to call the exe.dev exec API.",
    )
    default_image: str = Field(
        description="Default VM image passed to exe.dev when provisioning.",
    )
    api_timeout: float = Field(
        default=30.0,
        description="Timeout in seconds for exe.dev API calls.",
    )
    bootstrap_ssh_timeout_seconds: float = Field(
        default=30.0,
        description="ssh-keyscan retry budget for a freshly-joined sandbox on exe.dev.",
    )
    ssh_username: str = Field(
        default="exedev",
        description="In-VM user callers SSH as. Override if the image uses a non-default user.",
    )
    tailnet: bool = Field(
        default=False,
        description="Join each host to the tailnet. The host keeps its exe.dev SSH address.",
    )
