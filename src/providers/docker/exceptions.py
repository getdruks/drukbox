from providers.exceptions import ProviderError, ProviderNotFoundError, ProviderTransportError


class DockerProviderError(ProviderError):
    """Base error for the Docker provider."""


class DockerVMNotFoundError(ProviderNotFoundError, DockerProviderError):
    """No container matched the lookup."""


class DockerImageNotFoundError(ProviderNotFoundError, DockerProviderError):
    """No image matched the lookup."""


class DockerTransportError(ProviderTransportError, DockerProviderError):
    """A Docker Engine call failed."""
