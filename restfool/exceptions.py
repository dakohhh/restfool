"""Shared exception types"""


class RestfoolException(Exception):
    """Base exception class for all Restfool exceptions."""


class RestfoolSchemaException(RestfoolException):
    """Raised when a Restfool field/schema definition is invalid."""


class RestfoolCompatibilityException(RestfoolException):
    """Raised when restfool.yaml has a backward/forward-incompatible change
    versus the most recently tracked snapshot."""
