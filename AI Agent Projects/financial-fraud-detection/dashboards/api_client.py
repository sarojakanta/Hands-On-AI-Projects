"""HTTP client for the backend API.

``ApiClient`` is shared (cached) across all browser sessions, so it holds **no credentials**.
Tokens live in a per-session ``AuthSession`` kept in ``st.session_state`` (server-side memory;
never written to browser storage). ``UserApi`` binds the shared client to one session's tokens,
attaches the bearer token, and refreshes it once on a 401.

The UI is not a security boundary: the backend enforces every permission.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx


class ApiError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class SessionExpired(ApiError):
    """Tokens are no longer valid; the user must log in again."""


@dataclass
class AuthSession:
    access_token: str
    refresh_token: str
    username: str = ""
    roles: list[str] = field(default_factory=list)
    permissions: set[str] = field(default_factory=set)

    def can(self, permission: str) -> bool:
        return permission in self.permissions


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail", response.text)
    except ValueError:
        return response.text[:200]
    if isinstance(detail, list):
        return "; ".join(str(d.get("msg", d)) for d in detail if isinstance(d, dict)) or str(detail)
    return str(detail)


class ApiClient:
    def __init__(self, base_url: str, timeout: float = 10.0, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport)

    def _send(self, method: str, path: str, *, token: str | None = None, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if "params" in kwargs:
            kwargs["params"] = {k: v for k, v in kwargs["params"].items() if v not in (None, "")}
        try:
            return self._client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(f"Cannot reach API: {type(exc).__name__}") from exc

    @staticmethod
    def _parse(response: httpx.Response) -> Any:
        if response.status_code >= 400:
            raise ApiError(f"API error {response.status_code}: {_detail(response)}", response.status_code)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    # ---------------------------------------------------------- unauthenticated
    def health(self) -> dict[str, Any]:
        return self._parse(self._send("GET", "/health"))

    def login(self, username: str, password: str) -> AuthSession:
        response = self._send("POST", "/api/v1/auth/token", data={"username": username, "password": password})
        if response.status_code == 401:
            raise ApiError("Incorrect username or password, or account temporarily locked", 401)
        if response.status_code == 429:
            raise ApiError("Too many login attempts. Wait a minute and try again.", 429)
        tokens = self._parse(response)
        auth = AuthSession(tokens["access_token"], tokens["refresh_token"])
        me = self._parse(self._send("GET", "/api/v1/auth/me", token=auth.access_token))
        auth.username, auth.roles, auth.permissions = me["username"], me["roles"], set(me["permissions"])
        return auth

    def refresh(self, auth: AuthSession) -> None:
        response = self._send("POST", "/api/v1/auth/refresh", json={"refresh_token": auth.refresh_token})
        if response.status_code != 200:
            raise SessionExpired("Your session has expired. Please log in again.", 401)
        tokens = response.json()
        auth.access_token, auth.refresh_token = tokens["access_token"], tokens["refresh_token"]

    def request(self, auth: AuthSession, method: str, path: str, **kwargs: Any) -> Any:
        response = self._send(method, path, token=auth.access_token, **kwargs)
        if response.status_code == 401:
            self.refresh(auth)  # raises SessionExpired if refresh is not possible
            response = self._send(method, path, token=auth.access_token, **kwargs)
            if response.status_code == 401:
                raise SessionExpired("Your session has expired. Please log in again.", 401)
        return self._parse(response)

    def logout(self, auth: AuthSession) -> None:
        try:
            self._send("POST", "/api/v1/auth/logout", token=auth.access_token,
                       json={"refresh_token": auth.refresh_token})
        except ApiError:
            pass  # Server unreachable: tokens are discarded locally anyway and expire on their own.


class UserApi:
    """The API as seen by one logged-in user."""

    def __init__(self, client: ApiClient, auth: AuthSession) -> None:
        self.client = client
        self.auth = auth

    def _get(self, path: str, **params: Any) -> Any:
        return self.client.request(self.auth, "GET", path, params=params)

    def dataset_summary(self) -> dict[str, Any]:
        return self._get("/api/v1/data/summary")

    def transaction_stats(self) -> dict[str, Any]:
        return self._get("/api/v1/data/transaction-stats")

    def transactions(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/transactions", **filters)

    def customer(self, customer_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/customers/{customer_id}")

    def customer_accounts(self, customer_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/v1/customers/{customer_id}/accounts")

    # --------------------------------------------------------------- risk
    def risk_summary(self) -> dict[str, Any]:
        return self._get("/api/v1/data/risk-summary")

    def transaction_risk(self, transaction_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/transactions/{transaction_id}/risk")

    def customer_behaviour(self, customer_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/customers/{customer_id}/behaviour")

    def alerts(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/alerts", **filters)

    def alert(self, alert_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/alerts/{alert_id}")

    def update_alert(self, alert_id: str, status: str, comment: str) -> dict[str, Any]:
        return self.client.request(self.auth, "PATCH", f"/api/v1/alerts/{alert_id}",
                                   json={"status": status, "comment": comment})

    def models(self) -> list[dict[str, Any]]:
        return self._get("/api/v1/risk/models")

    def risk_config(self) -> dict[str, Any]:
        return self._get("/api/v1/risk/config")

    # ------------------------------------------------------------ approvals
    def approvals(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/approvals", **filters)

    def approval(self, approval_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/approvals/{approval_id}")

    def decide_approval(self, approval_id: str, decision: str, comment: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/approvals/{approval_id}/decision",
                                   json={"decision": decision, "comment": comment})

    # ------------------------------------------------- customer confirmations (simulation)
    def confirmations(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/confirmations", **filters)

    def resolve_hold(self, challenge_id: str, decision: str, comment: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/confirmations/{challenge_id}/resolve",
                                   json={"decision": decision, "comment": comment})

    def simulator_inbox(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/simulator/inbox", **filters)

    def simulator_answer(self, challenge_id: str, answer: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/simulator/confirmations/{challenge_id}/answer",
                                   json={"answer": answer})

    def execute_approval(self, approval_id: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/approvals/{approval_id}/execute")

    def propose_action(self, investigation_id: str, action_type: str, justification: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/investigations/{investigation_id}/actions",
                                   json={"action_type": action_type, "justification": justification})

    def request_close(self, investigation_id: str, outcome: str, comment: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/investigations/{investigation_id}/close-request",
                                   json={"outcome": outcome, "comment": comment})

    def investigation_history(self, investigation_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/v1/investigations/{investigation_id}/history")

    # ---------------------------------------------------------------- audit
    def audit_log(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/audit", **filters)

    def audit_actions(self) -> list[str]:
        return self._get("/api/v1/audit/actions")

    # -------------------------------------------------------- risk settings
    def risk_rules(self) -> list[dict[str, Any]]:
        return self._get("/api/v1/risk/rules")

    def risk_config_history(self) -> list[dict[str, Any]]:
        return self._get("/api/v1/risk/config/history")

    def update_risk_config(self, config: dict[str, Any], comment: str) -> dict[str, Any]:
        return self.client.request(self.auth, "PUT", "/api/v1/risk/config", json={"config": config, "comment": comment})

    def rescore(self) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", "/api/v1/risk/rescore", timeout=300)  # ~1 min on 25k rows

    # ------------------------------------------------------ knowledge graph
    def graph_stats(self) -> dict[str, Any]:
        return self._get("/api/v1/graph/stats")

    def graph_rings(self, min_score: int = 0) -> list[dict[str, Any]]:
        return self._get("/api/v1/graph/rings", min_score=min_score)

    def graph_ring(self, ring_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/graph/rings/{ring_id}")

    def graph_customer(self, customer_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/graph/customers/{customer_id}")

    def graph_transaction(self, transaction_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/graph/transactions/{transaction_id}")

    # ------------------------------------------------------- investigations
    def investigations(self, **filters: Any) -> dict[str, Any]:
        return self._get("/api/v1/investigations", **filters)

    def investigation(self, investigation_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/investigations/{investigation_id}")

    def start_investigation(self, alert_id: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", "/api/v1/investigations", json={"alert_id": alert_id})

    def rerun_investigation(self, investigation_id: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/investigations/{investigation_id}/rerun")

    def add_investigation_note(self, investigation_id: str, text: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/investigations/{investigation_id}/notes",
                                   json={"text": text})

    def assign_investigation(self, investigation_id: str, user_id: str | None) -> dict[str, Any]:
        return self.client.request(self.auth, "PUT", f"/api/v1/investigations/{investigation_id}/assignee",
                                   json={"user_id": user_id})

    def agent_executions(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._get("/api/v1/agents/executions", limit=limit)

    # ------------------------------------------------------------ account
    def change_password(self, current: str, new: str) -> None:
        self.client.request(self.auth, "POST", "/api/v1/auth/change-password",
                            json={"current_password": current, "new_password": new})

    # -------------------------------------------------------------- admin
    def users(self) -> dict[str, Any]:
        return self._get("/api/v1/users", limit=500)

    def roles(self) -> list[dict[str, Any]]:
        return self._get("/api/v1/roles")

    def create_user(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", "/api/v1/users", json=payload)

    def update_user(self, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.client.request(self.auth, "PATCH", f"/api/v1/users/{user_id}", json=payload)

    def reset_password(self, user_id: str, new_password: str) -> None:
        self.client.request(self.auth, "POST", f"/api/v1/users/{user_id}/reset-password",
                            json={"new_password": new_password})

    def unlock_user(self, user_id: str) -> dict[str, Any]:
        return self.client.request(self.auth, "POST", f"/api/v1/users/{user_id}/unlock")

    def revoke_sessions(self, user_id: str) -> None:
        self.client.request(self.auth, "POST", f"/api/v1/users/{user_id}/revoke-sessions")
