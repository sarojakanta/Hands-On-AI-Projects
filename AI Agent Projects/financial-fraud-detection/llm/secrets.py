"""Resolve provider API keys by environment-variable name.

The database stores only the variable *name* (e.g. ``ANTHROPIC_API_KEY``). Values come from
the process environment or the project ``.env`` file and are never returned, logged or stored.

Names are restricted to ``*_API_KEY`` / ``*_API_TOKEN`` so a misconfigured (or malicious)
provider entry cannot point at other secrets such as ``JWT_SECRET_KEY`` and send them to an
arbitrary base URL.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path

from dotenv import dotenv_values
from pydantic import SecretStr

ENV_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,59}_API_(KEY|TOKEN)$")


class SecretNameError(ValueError):
    pass


def validate_env_name(name: str) -> str:
    if not ENV_NAME_PATTERN.fullmatch(name):
        raise SecretNameError("api_key_env must be an UPPER_CASE environment variable name ending in _API_KEY or "
                              "_API_TOKEN")
    return name


class SecretResolver:
    def __init__(self, env_file: Path | None = None,
                 environ: Mapping[str, str] | Callable[[], Mapping[str, str]] = os.environ) -> None:
        self.env_file = env_file
        self._environ = environ

    def _env(self) -> Mapping[str, str]:
        return self._environ() if callable(self._environ) else self._environ

    def get(self, name: str | None) -> SecretStr | None:
        """Read on every call, so a key added to the environment or .env works without a restart."""
        if not name:
            return None
        validate_env_name(name)
        value = self._env().get(name)
        if not value and self.env_file is not None and self.env_file.is_file():
            value = dotenv_values(self.env_file).get(name)
        return SecretStr(value) if value else None

    def status(self, name: str | None) -> str:
        if not name:
            return "not_required"
        try:
            return "configured" if self.get(name) else "missing"
        except SecretNameError:
            return "invalid_name"
