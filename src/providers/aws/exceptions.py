from providers.exceptions import ProviderError, ProviderNotFoundError, ProviderTransportError


class AwsProviderError(ProviderError):
    """Base error for the AWS provider."""


class AwsVMNotFoundError(ProviderNotFoundError, AwsProviderError):
    """EC2 has no instance with this id."""


class AwsTransportError(ProviderTransportError, AwsProviderError):
    """Talking to EC2 / SSM failed for transport reasons."""
