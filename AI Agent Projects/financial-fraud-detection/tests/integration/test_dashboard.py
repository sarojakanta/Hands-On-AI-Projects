from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import httpx
import pytest

from app.config import PROJECT_ROOT
from dashboards.api_client import ApiClient, ApiError, AuthSession, SessionExpired, UserApi

pytestmark = pytest.mark.integration


def user_api(handler) -> UserApi:  # type: ignore[no-untyped-def]
    client = ApiClient("http://api.test", transport=httpx.MockTransport(handler))
    return UserApi(client, AuthSession("access-1", "refresh-1", "alice", ["FRAUD_ANALYST"], {"transactions:read"}))


def test_client_maps_http_errors() -> None:
    api = user_api(lambda request: httpx.Response(404, json={"detail": "Customer not found"}))
    with pytest.raises(ApiError) as err:
        api.customer("CUST-1")
    assert err.value.status_code == 404 and "Customer not found" in str(err.value)


def test_client_handles_unreachable_api() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ApiError, match="Cannot reach API"):
        ApiClient("http://api.test", transport=httpx.MockTransport(boom)).health()


def test_client_drops_empty_filters_and_sends_bearer() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"items": [], "total": 0, "limit": 10, "offset": 0})

    user_api(handler).transactions(search="", status=None, limit=10)
    assert seen == {"params": {"limit": "10"}, "auth": "Bearer access-1"}


def test_client_refreshes_once_on_401_and_retries() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.url.path} {request.headers.get('authorization')}")
        if request.url.path == "/api/v1/auth/refresh":
            return httpx.Response(200, json={"access_token": "access-2", "refresh_token": "refresh-2",
                                             "token_type": "bearer", "expires_in": 900})
        if request.headers.get("authorization") == "Bearer access-1":
            return httpx.Response(401, json={"detail": "Invalid or expired token"})
        return httpx.Response(200, json={"transactions": 1})

    api = user_api(handler)
    assert api.dataset_summary() == {"transactions": 1}
    assert api.auth.access_token == "access-2" and api.auth.refresh_token == "refresh-2"
    assert calls == ["/api/v1/data/summary Bearer access-1", "/api/v1/auth/refresh None",
                     "/api/v1/data/summary Bearer access-2"]


def test_client_raises_session_expired_when_refresh_fails() -> None:
    api = user_api(lambda request: httpx.Response(401, json={"detail": "nope"}))
    with pytest.raises(SessionExpired):
        api.dataset_summary()


def test_shared_client_holds_no_credentials() -> None:
    """ApiClient is cached across browser sessions, so it must not store tokens."""
    client = ApiClient("http://api.test")
    assert not any("token" in name.lower() or "auth" in name.lower() for name in vars(client))
    assert "authorization" not in {k.lower() for k in client._client.headers}


def test_login_maps_failures_to_friendly_messages() -> None:
    for status, fragment in ((401, "Incorrect username"), (429, "Too many")):
        client = ApiClient("http://api.test", transport=httpx.MockTransport(
            lambda request, s=status: httpx.Response(s, json={"detail": "x"})))
        with pytest.raises(ApiError, match=fragment):
            client.login("alice", "pw")


_ENTRYPOINT_CHECK = """
import sys
from streamlit.testing.v1 import AppTest
at = AppTest.from_file(sys.argv[1], default_timeout=60).run()
assert not at.exception, [e.message for e in at.exception]
assert any("unavailable" in w.value for w in at.warning), "expected API-unavailable warning"
print("OK")
"""


def test_streamlit_entrypoint_runs_in_fresh_interpreter() -> None:
    """Fresh process, like `streamlit run`, so cached imports cannot hide sys.path problems."""
    env = {**os.environ, "API_BASE_URL": "http://127.0.0.1:9"}  # nothing listens on the discard port
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-c", _ENTRYPOINT_CHECK, str(PROJECT_ROOT / "dashboards" / "streamlit_app.py")],
        cwd=tempfile.gettempdir(),  # not the project root, so nothing is importable by accident
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "OK" in result.stdout


def _overview_with_stub() -> None:
    from dashboards.views import overview

    class Stub:
        def dataset_summary(self):  # type: ignore[no-untyped-def]
            return {"transactions": 1200, "customers": 10, "accounts": 12, "cards": 15, "merchants": 5,
                    "fraud_patterns": {"NONE": 1190, "MONEY_MULE": 10}}

        def transaction_stats(self):  # type: ignore[no-untyped-def]
            return {"daily": [{"day": "2026-11-01", "count": 600, "total_amount": 1.0},
                              {"day": "2026-11-02", "count": 600, "total_amount": 2.0}],
                    "by_type": [{"transaction_type": "TRANSFER", "count": 1200, "total_amount": 3.0}]}

        def risk_summary(self):  # type: ignore[no-untyped-def]
            return {"scored_transactions": 1200, "alerts_total": 7, "model_version": "m1", "config_version": 1,
                    "by_category": {"LOW": 1180, "MEDIUM": 10, "HIGH": 6, "CRITICAL": 4},
                    "alerts_by_status": {"OPEN": 5, "UNDER_INVESTIGATION": 1, "DISMISSED": 1, "CONFIRMED_FRAUD": 0}}

    overview.render(Stub())  # type: ignore[arg-type]


def _transactions_with_stub() -> None:
    from dashboards.views import transactions

    class Stub:
        def transactions(self, **filters):  # type: ignore[no-untyped-def]
            item = {"id": "TXN-1", "customer_id": "CUST-1", "account_id": "ACC-1", "amount": "12.50",
                    "transaction_type": "TRANSFER", "channel": "MOBILE", "beneficiary_id": "BEN-1",
                    "merchant_id": None, "city": "London", "country": "GB",
                    "occurred_at": "2026-11-01T10:00:00Z", "risk_score": None, "risk_category": None,
                    "status": "COMPLETED"}
            return {"items": [item], "total": 1, "limit": 100, "offset": 0}

    from dashboards.api_client import AuthSession

    stub = Stub()
    stub.auth = AuthSession("a", "r", "u", ["FRAUD_ANALYST"], {"transactions:read"})  # no alerts:read
    transactions.render(stub)  # type: ignore[arg-type]


def test_overview_view_renders_metrics_and_charts() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_overview_with_stub, default_timeout=30).run()
    assert not at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Transactions"] == "1,200"
    assert metrics["Suspicious (alerts)"] == "7" and metrics["Critical risk"] == "4" and metrics["Open alerts"] == "6"


def test_transactions_view_renders_table() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_transactions_with_stub, default_timeout=30).run()
    assert not at.exception
    assert list(at.dataframe[0].value["id"]) == ["TXN-1"]


# Runs the real entry point in a fresh interpreter with the HTTP layer stubbed, then signs in
# as each role and checks which pages navigation offers.
_LOGIN_FLOW = """
import sys
sys.path.insert(0, sys.argv[2])
import dashboards.api_client as api_client
from streamlit.testing.v1 import AppTest

ROLE_PERMS = {
    "ADMIN": {"dashboard:read", "transactions:read", "users:manage"},
    "READ_ONLY": {"dashboard:read", "reports:read"},
}
role = sys.argv[3]
api_client.ApiClient.health = lambda self: {"status": "ok", "database": "ok", "version": "test"}
api_client.ApiClient.login = lambda self, u, p: api_client.AuthSession("a", "r", u, [role], ROLE_PERMS[role])
api_client.ApiClient.request = lambda self, auth, method, path, **kw: (
    {"transactions": 0, "customers": 0, "accounts": 0, "cards": 0, "merchants": 0, "fraud_patterns": {}}
    if path.endswith("/summary") else {"daily": [], "by_type": []})

at = AppTest.from_file(sys.argv[1], default_timeout=60).run()
assert not at.exception, [e.message for e in at.exception]
titles = [t.value for t in at.title]
assert "Sign in" in titles and "Dashboard Overview" not in titles, titles
at.text_input[0].input("someone")
at.text_input[1].input("Some-Passw0rd!")
at.button[0].click()
at.run()
assert not at.exception, [e.message for e in at.exception]
assert "Dashboard Overview" in [t.value for t in at.title], [t.value for t in at.title]
assert any(b.label == "Sign out" for b in at.sidebar.button)
print("OK", role)
"""


@pytest.mark.parametrize("role", ["ADMIN", "READ_ONLY"])
def test_login_flow_in_fresh_interpreter(role: str) -> None:
    env = {**os.environ, "API_BASE_URL": "http://127.0.0.1:9"}
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-c", _LOGIN_FLOW, str(PROJECT_ROOT / "dashboards" / "streamlit_app.py"),
         str(PROJECT_ROOT), role],
        cwd=tempfile.gettempdir(), env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert f"OK {role}" in result.stdout


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("ADMIN", ["overview", "transactions", "alerts", "investigations", "network", "approvals", "confirmations",
                   "knowledge", "risk_settings", "users", "llm", "audit", "account"]),
        ("FRAUD_ANALYST", ["overview", "transactions", "alerts", "investigations", "network", "approvals",
                           "confirmations", "knowledge", "account"]),
        ("INVESTIGATOR", ["overview", "investigations", "knowledge", "account"]),
        ("READ_ONLY", ["overview", "account"]),
    ],
)
def test_navigation_matches_role_permissions(role: str, expected: list[str]) -> None:
    from dashboards.navigation import visible_pages
    from models.enums import RoleName
    from security.permissions import ROLE_PERMISSIONS

    assert [p.key for p in visible_pages(set(ROLE_PERMISSIONS[RoleName(role)]))] == expected


def test_user_without_dashboard_permission_still_gets_a_page() -> None:
    from dashboards.navigation import visible_pages

    assert [p.key for p in visible_pages(set())] == ["account"]


def _investigations_with_stub() -> None:
    import streamlit as st

    from dashboards.api_client import AuthSession
    from dashboards.views import investigations

    inv_id = "11111111-1111-1111-1111-111111111111"
    ex = {"id": "e", "run": 1, "attempt": 1, "started_at": "2026-12-01T10:00:00", "finished_at": None,
          "llm_provider": None, "llm_model": None, "input_tokens": None, "output_tokens": None, "is_mock": False,
          "error": None, "findings": {}}

    class Stub:
        auth = AuthSession("a", "r", "u", ["FRAUD_ANALYST"], {"investigations:read", "investigations:run",
                                                              "investigations:note"})

        def investigations(self, **filters):  # type: ignore[no-untyped-def]
            return {"items": [{"id": inv_id, "case_number": "INV-1", "status": "IN_PROGRESS", "run_status": "RUNNING",
                               "run_count": 1, "risk_score": 91.0, "risk_category": "CRITICAL",
                               "transaction_id": "TXN-1", "customer_id": "CUST-1", "amount": 9000.0,
                               "updated_at": "2026-12-01T10:05:00"}], "total": 1}

        def investigation(self, _id):  # type: ignore[no-untyped-def]
            return {"id": inv_id, "case_number": "INV-1", "status": "IN_PROGRESS", "run_status": "RUNNING",
                    "run_count": 1, "run_error": None, "assigned_to_id": None,
                    "alert": {"risk_score": 91.0, "risk_category": "CRITICAL"},
                    "report": {"title": "Fraud investigation report: TXN-1", "executive_summary": "Draft summary",
                               "likely_scenario": "MONEY_MULE", "confidence": "medium", "key_findings": ["k1"],
                               "rule_based_scenario": "ACCOUNT_TAKEOVER",
                               "timeline": [{"at": "2026-12-01T09:00:00", "type": "login", "detail": "Login OK"}],
                               "warnings": ["investigation: something"]},
                    "executions": [ex | {"agent": "supervisor", "status": "SUCCEEDED", "duration_ms": 5},
                                   ex | {"agent": "transaction_analysis", "status": "SUCCEEDED", "duration_ms": 90000,
                                         "llm_provider": "ollama", "llm_model": "llama3.1:latest",
                                         "input_tokens": 1200, "output_tokens": 150},
                                   ex | {"agent": "customer_behaviour", "status": "RUNNING", "duration_ms": None}],
                    "evidence": [{"type": "TRANSACTION", "source": "transaction_analysis", "title": "Transaction TXN-1",
                                  "content": {"id": "TXN-1"}, "created_at": "2026-12-01T10:01:00"}],
                    "approval_requests": [{"action_type": "FREEZE_TRANSACTION", "target_type": "TRANSACTION",
                                           "target_id": "TXN-1", "status": "PENDING", "justification": "j",
                                           "requested_by": "agent:action_proposal",
                                           "created_at": "2026-12-01T10:06:00"}],
                    "notes": [{"author": "ana", "at": "2026-12-01T10:07:00", "text": "Called the customer"}]}

        def investigation_history(self, _id):  # type: ignore[no-untyped-def]
            return [{"at": "2026-12-01T10:00:00", "action": "INVESTIGATION_STARTED", "actor": "ana", "outcome": "SUCCESS",
                     "entity_type": "INVESTIGATION", "entity_id": inv_id}]

        def agent_executions(self, limit=100):  # type: ignore[no-untyped-def]
            return [ex | {"agent": "reporting", "status": "FAILED", "duration_ms": 10, "case_number": "INV-1",
                          "error": "boom"}]

    st.session_state[investigations.SELECTED_KEY] = inv_id
    investigations.render(Stub())  # type: ignore[arg-type]


def test_investigations_view_shows_progress_report_and_approvals() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_investigations_with_stub, default_timeout=30).run()
    assert not at.exception, [e.message for e in at.exception]
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Likely scenario (AI)"] == "MONEY_MULE" and metrics["Runs"] == "1"
    assert metrics["Rule-based scenario"] == "ACCOUNT_TAKEOVER"
    assert any("differs from the rule-based" in w.value for w in at.warning)
    assert any("INV-1" in s.value for s in at.subheader)
    assert "Re-run agents" not in [b.label for b in at.button]  # no re-run while a run is in progress
    assert any("Draft summary" in m.value for m in at.markdown)
    frames = [d.value for d in at.dataframe]
    assert any("FREEZE_TRANSACTION" in list(f.get("action_type", [])) for f in frames)
    assert any("customer_behaviour" in list(f.get("agent", [])) for f in frames)


def test_run_progress_counts_finished_agents_of_the_current_run() -> None:
    from dashboards.views.investigations import run_progress

    rows = [{"run": 1, "agent": "supervisor", "status": "SUCCEEDED"},
            {"run": 2, "agent": "supervisor", "status": "SUCCEEDED"},
            {"run": 2, "agent": "transaction_analysis", "status": "FAILED"},
            {"run": 2, "agent": "transaction_analysis", "status": "SUCCEEDED"},
            {"run": 2, "agent": "customer_behaviour", "status": "RUNNING"}]
    assert run_progress(rows, 2) == (2, 9, ["customer_behaviour"])


def _network_with_stub() -> None:
    from dashboards.api_client import AuthSession
    from dashboards.views import network

    sub = {"nodes": [{"id": "CUSTOMER:M1", "type": "CUSTOMER", "label": "M1"},
                     {"id": "DEVICE:D", "type": "DEVICE", "label": "D"},
                     {"id": "PAYEE:EXT-C", "type": "PAYEE", "label": "EXT-C"}],
           "edges": [{"source": "CUSTOMER:M1", "target": "DEVICE:D", "kind": "USES_DEVICE", "count": 3}],
           "truncated": False}
    ring = {"ring_id": "RING-ABCDEF12", "score": 100, "size": 3, "rule": "shared device/IP", "members": ["M1", "M2", "M3"],
            "payers": ["V1", "V2"], "collectors": ["EXT-C"], "inflow_total": 10000.0, "pass_through_ratio": 0.9,
            "shared_devices": ["D"], "shared_ips": [], "reasons": ["3 customers share 1 device(s)"]}

    class Stub:
        auth = AuthSession("a", "r", "u", ["FRAUD_ANALYST"], {"transactions:read"})

        def graph_stats(self):  # type: ignore[no-untyped-def]
            return {"nodes": 1941, "edges": 2519, "rings": 1, "build_seconds": 0.85}

        def graph_rings(self, min_score=0):  # type: ignore[no-untyped-def]
            return [ring]

        def graph_ring(self, ring_id):  # type: ignore[no-untyped-def]
            return ring | {"subgraph": sub}

    network.render(Stub())  # type: ignore[arg-type]


def test_network_view_lists_rings_and_draws_the_selected_one() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_network_with_stub, default_timeout=30).run()
    assert not at.exception, [e.message for e in at.exception]
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Suspected rings"] == "1" and metrics["Nodes"] == "1,941"
    assert list(at.dataframe[0].value["ring"]) == ["RING-ABCDEF12"]
    at.selectbox[0].select("RING-ABCDEF12").run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("3 customers share 1 device" in m.value for m in at.markdown)


def _approvals_with_stub() -> None:
    from dashboards.api_client import AuthSession
    from dashboards.views import approvals

    item = {"id": "a1", "investigation_id": "i1", "action_type": "FREEZE_TRANSACTION", "target_type": "TRANSACTION",
            "target_id": "TXN-1", "status": "PENDING", "justification": "Critical risk", "requested_by":
            "agent:action_proposal", "created_at": "2026-12-01T10:00:00", "decided_at": None, "execution_error": None}

    class Stub:
        auth = AuthSession("a", "r", "u", ["FRAUD_ANALYST"], {"approvals:read", "approvals:decide"})

        def approvals(self, **filters):  # type: ignore[no-untyped-def]
            return {"items": [item], "total": 1}

        def approval(self, _id):  # type: ignore[no-untyped-def]
            return item | {"investigation": {"case_number": "INV-1", "risk_score": 95.0, "risk_category": "CRITICAL",
                                             "likely_scenario": "ACCOUNT_TAKEOVER", "summary": "s"},
                           "target_state": {"status": "COMPLETED"}, "requested_by_username": "ana",
                           "can_decide": False, "cannot_decide_reason": "Four-eyes rule: you requested this action"}

    approvals.render(Stub())  # type: ignore[arg-type]


def test_approval_queue_shows_four_eyes_reason_instead_of_buttons() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_approvals_with_stub, default_timeout=30).run()
    assert not at.exception, [e.message for e in at.exception]
    assert list(at.dataframe[0].value["action"]) == ["Freeze transaction"]
    at.selectbox[1].select("a1").run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("Four-eyes" in w.value for w in at.warning)
    assert not any("Approve" in b.label for b in at.button)


def _confirmations_with_stub() -> None:
    from dashboards.api_client import AuthSession
    from dashboards.views import confirmations

    _HOLD = {"id": "c1", "transaction_id": "TXN-1", "customer_id": "CUST-1", "customer_name": "A", "alert_id": "al1",
             "alert_status": "OPEN", "channel": "IN_APP", "message": "Was this you? A card purchase of 950.00 USD",
             "status": "PENDING", "expires_at": "2026-12-01T10:15:00", "answered_at": None, "resolved_by_id": None,
             "resolved_at": None, "resolution_comment": None, "result": {}, "created_at": "2026-12-01T10:00:00",
             "transaction_status": "HELD", "amount": 950.0, "currency": "USD", "transaction_type": "CARD_PURCHASE",
             "risk_score": 91.0, "risk_category": "CRITICAL", "can_answer": True, "can_resolve": True,
             "simulated": True}

    class Stub:
        auth = AuthSession("a", "r", "u", ["ADMIN"], {"alerts:read", "alerts:triage", "transactions:ingest"})

        def confirmations(self, **filters):  # type: ignore[no-untyped-def]
            return {"items": [_HOLD], "total": 1, "counts": {"PENDING": 1}}

        def simulator_inbox(self, **filters):  # type: ignore[no-untyped-def]
            return {"items": [_HOLD], "total": 1}

    confirmations.render(Stub())  # type: ignore[arg-type]


def test_confirmations_view_shows_held_payments_and_simulator_inbox() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_confirmations_with_stub, default_timeout=30).run()
    assert not at.exception, [e.message for e in at.exception]
    assert [t.label for t in at.tabs] == ["Held payments", "Customer inbox (simulator)"]
    assert list(at.dataframe[0].value["transaction_status"]) == ["HELD"]
    assert {m.label: m.value for m in at.metric}["Waiting for customer"] == "1"
    labels = [b.label for b in at.button]
    assert "Yes, it was me" in labels and "No, it wasn't me" in labels
    at.selectbox[1].select("c1").run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("Was this you?" in i.value for i in at.info)
    assert "Release payment" in [b.label for b in at.button]


def _audit_with_stub() -> None:
    from dashboards.api_client import AuthSession
    from dashboards.views import audit_log

    class Stub:
        auth = AuthSession("a", "r", "u", ["ADMIN"], {"audit:read"})

        def audit_actions(self):  # type: ignore[no-untyped-def]
            return ["APPROVAL_DECIDED", "LOGIN_SUCCESS"]

        def audit_log(self, **filters):  # type: ignore[no-untyped-def]
            return {"items": [{"id": "x", "at": "2026-12-01T10:00:00", "action": "APPROVAL_DECIDED", "outcome": "SUCCESS",
                               "actor_type": "USER", "actor_id": "u1", "entity_type": "APPROVAL", "entity_id": "a1",
                               "ip_address": None, "details": {"decision": "APPROVED"}}], "total": 1}

    audit_log.render(Stub())  # type: ignore[arg-type]


def test_audit_log_view_renders_events() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_audit_with_stub, default_timeout=30).run()
    assert not at.exception, [e.message for e in at.exception]
    assert list(at.dataframe[0].value["action"]) == ["APPROVAL_DECIDED"]
    assert "decision=APPROVED" in at.dataframe[0].value["details"][0]


def test_risk_settings_payload_keeps_only_real_overrides() -> None:
    import pandas as pd

    from dashboards.views.risk_settings import build_config

    rules = pd.DataFrame([{"code": "R01_LARGE_VS_HISTORY", "enabled": True, "points": 25, "default_points": 25},
                          {"code": "R10_UNUSUAL_HOUR", "enabled": False, "points": 10, "default_points": 10},
                          {"code": "R03_VELOCITY", "enabled": True, "points": 30, "default_points": 25},
                          {"code": "R02_VERY_LARGE_AMOUNT", "enabled": True, "points": 15, "default_points": 15}])
    current = {"rules": {"R02_VERY_LARGE_AMOUNT": {"enabled": True, "points": 15, "params": {"min_amount": 5000}}}}
    cfg = build_config(current, {"medium": 30, "high": 60, "critical": 80}, 50,
                       {"rules": 0.45, "ml": 0.45, "anomaly": 0.1}, True, rules)
    assert set(cfg["rules"]) == {"R10_UNUSUAL_HOUR", "R03_VELOCITY", "R02_VERY_LARGE_AMOUNT"}
    assert cfg["rules"]["R02_VERY_LARGE_AMOUNT"]["params"] == {"min_amount": 5000}  # existing params kept
    from ml.config import RiskConfig

    RiskConfig.model_validate(cfg)  # what the API will accept


def _risk_settings_with_stub() -> None:
    from dashboards.api_client import AuthSession
    from dashboards.views import risk_settings

    class Stub:
        auth = AuthSession("a", "r", "u", ["ADMIN"], {"rules:manage"})

        def risk_config(self):  # type: ignore[no-untyped-def]
            return {"version": 3, "comment": "tuned", "config": {
                "thresholds": {"medium": 30, "high": 60, "critical": 80}, "alert_threshold": 50,
                "weights": {"rules": 0.45, "ml": 0.45, "anomaly": 0.1}, "rules_floor": True, "rules": {}}}

        def risk_rules(self):  # type: ignore[no-untyped-def]
            return [{"code": "R01_LARGE_VS_HISTORY", "label": "Unusually large amount", "enabled": True, "points": 25,
                     "default_points": 25}]

        def risk_config_history(self):  # type: ignore[no-untyped-def]
            return []

    risk_settings.render(Stub())  # type: ignore[arg-type]


def test_risk_settings_view_renders_the_active_version() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_risk_settings_with_stub, default_timeout=30).run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("Active version 3" in c.value for c in at.caption)
    assert not any("Re-score" in b.label for b in at.button)  # needs ml:manage
