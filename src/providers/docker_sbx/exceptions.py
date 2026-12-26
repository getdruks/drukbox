from providers.exceptions import ProviderError, ProviderNotFoundError, ProviderTransportError


class DockerSbxProviderError(ProviderError):
    """Base error for the Docker Sandboxes provider."""


class DockerSbxNotFoundError(ProviderNotFoundError, DockerSbxProviderError):
    """The sandbox or the template was not found."""


class DockerSbxTransportError(ProviderTransportError, DockerSbxProviderError):
    """The sbx command failed because of a transport problem."""
