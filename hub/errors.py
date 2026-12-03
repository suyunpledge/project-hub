"""Errors reported by Project Hub to its user-facing adapters."""


class HubError(Exception):
    """User-facing error (bad input, git refusal, ...)."""

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.details = details
