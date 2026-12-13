from providers.exceptions import ProviderError, ProviderNotFoundError, ProviderTransportError


class HetznerProviderError(ProviderError): ...


class HetznerNotFoundError(ProviderNotFoundError, HetznerProviderError): ...


class HetznerTransportError(ProviderTransportError, HetznerProviderError): ...
