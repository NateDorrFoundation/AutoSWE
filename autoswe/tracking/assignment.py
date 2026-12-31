"""Backwards-compatible re-export shim for ``autoswe.providers.github.assignment``."""
from autoswe.providers.github.assignment import (  # noqa: F401
    _auto_assign_issue,
    _get_authenticated_user,
)
