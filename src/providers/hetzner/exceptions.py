class HetznerProviderError(RuntimeError):
    """Base error for the Hetzner provider."""


class HetznerNotFoundError(HetznerProviderError):
    """The Hetzner API has no such resource."""


class HetznerTransportError(HetznerProviderError):
    """Talking to the Hetzner Cloud API failed for transport reasons."""
