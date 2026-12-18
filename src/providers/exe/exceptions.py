from providers import exceptions as provider_exceptions


class ExeAPIError(provider_exceptions.ProviderError):
    pass


class ExeAuthError(provider_exceptions.ProviderAuthError, ExeAPIError):
    pass


class ExeResponseError(provider_exceptions.ProviderTransportError, ExeAPIError):
    pass


class ExeUnavailableError(provider_exceptions.ProviderUnavailableError, ExeResponseError):
    pass


class ExeCommandError(provider_exceptions.ProviderCommandError, ExeAPIError):
    pass


class ExeVMNotFoundError(provider_exceptions.ProviderNotFoundError, ExeAPIError):
    pass


class ExeIntegrationNotFoundError(provider_exceptions.ProviderNotFoundError, ExeAPIError):
    pass


class ExeIntegrationAlreadyExistsError(ExeAPIError):
    pass
