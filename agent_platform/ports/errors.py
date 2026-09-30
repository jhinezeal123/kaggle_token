"""Shared contract errors; adapters must not import application implementations."""


class ApplicationError(RuntimeError):
    pass


class NotFoundError(ApplicationError):
    pass


class ConflictError(ApplicationError):
    pass


class ProviderNotFoundError(ApplicationError):
    pass


class PermissionDeniedError(ApplicationError):
    pass
