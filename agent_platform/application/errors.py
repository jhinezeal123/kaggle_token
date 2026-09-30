class ApplicationError(RuntimeError):
    pass


class NotFoundError(ApplicationError):
    pass


class ConflictError(ApplicationError):
    pass


class ProviderNotFoundError(ApplicationError):
    pass
