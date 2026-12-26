from providers.exceptions import ProviderTransportError


class ExoscaleProviderError(ProviderTransportError):
    """Base error for the Exoscale provider."""


# Not a ProviderNotFoundError: any path can answer 404, and a teardown that reads
# one as "the VM is gone" would drop the record of a VM that still runs.
class ExoscaleVMNotFoundError(ExoscaleProviderError):
    """The API answered 404."""


class ExoscaleTransportError(ExoscaleProviderError):
    """Talking to the Exoscale API failed for transport reasons."""
