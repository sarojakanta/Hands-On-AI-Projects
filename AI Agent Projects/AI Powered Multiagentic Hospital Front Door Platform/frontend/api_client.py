"""Thin HTTP client used by the Streamlit apps. Contains no business logic."""
import os
from typing import Any

import httpx

API_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000/api/v1")


class ApiError(Exception):
    """API returned an error envelope."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details or {}


class ApiClient:
    def __init__(self, base_url: str = API_BASE_URL, token: str | None = None, timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, timeout: float | None = None, **kwargs: Any) -> Any:
        headers = kwargs.pop("headers", {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            resp = httpx.request(method, self.base_url + path, headers=headers, timeout=timeout or self.timeout, **kwargs)
        except httpx.TimeoutException as exc:
            raise ApiError(0, "TIMEOUT", "The hospital service took too long to answer. Please try again.") from exc
        except httpx.HTTPError as exc:
            raise ApiError(0, "UNREACHABLE", "Cannot reach the hospital service. Is the API running?") from exc
        if resp.status_code >= 400:
            try:
                err = resp.json().get("error", {})
            except ValueError:
                err = {}
            raise ApiError(resp.status_code, err.get("code", "ERROR"),
                           err.get("message", f"Request failed ({resp.status_code})"), err.get("details"))
        return resp.json() if resp.content else None

    def get(self, path: str, **params: Any) -> Any:
        return self._request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path: str, json: dict | None = None, timeout: float | None = None) -> Any:
        return self._request("POST", path, json=json, timeout=timeout)

    def post_files(self, path: str, files: list[tuple[str, bytes, str]], data: dict, timeout: float = 600.0) -> Any:
        """Multipart upload: ``files`` is a list of (filename, content, content_type)."""
        parts = [("files", (name, content, ctype or "application/octet-stream")) for name, content, ctype in files]
        return self._request("POST", path, files=parts, data=data, timeout=timeout)

    def patch(self, path: str, json: dict | None = None) -> Any:
        return self._request("PATCH", path, json=json)

    def delete(self, path: str) -> Any:
        return self._request("DELETE", path, timeout=300.0)
