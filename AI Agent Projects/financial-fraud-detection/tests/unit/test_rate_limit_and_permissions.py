from __future__ import annotations

import pytest

from models.enums import RoleName
from security.audit import sanitize_details
from security.permissions import PERMISSIONS, ROLE_PERMISSIONS, P
from security.rate_limit import SlidingWindowRateLimiter


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_rate_limiter_blocks_after_limit_and_reports_retry_after() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(3, 60, clock=clock)
    assert all(limiter.hit("ip").allowed for _ in range(3))
    blocked = limiter.hit("ip")
    assert not blocked.allowed and 1 <= blocked.retry_after_seconds <= 61


def test_rate_limiter_window_slides() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(2, 60, clock=clock)
    limiter.hit("ip")
    clock.now += 30
    limiter.hit("ip")
    assert not limiter.hit("ip").allowed
    clock.now += 31  # first hit is now outside the window
    assert limiter.hit("ip").allowed


def test_rate_limiter_keys_are_independent_and_resettable() -> None:
    limiter = SlidingWindowRateLimiter(1, 60, clock=FakeClock())
    assert limiter.hit("a").allowed and limiter.hit("b").allowed
    assert not limiter.hit("a").allowed
    limiter.reset("a")
    assert limiter.hit("a").allowed


def test_rate_limiter_memory_is_bounded() -> None:
    limiter = SlidingWindowRateLimiter(1, 60, max_keys=10, clock=FakeClock())
    for i in range(50):
        limiter.hit(f"k{i}")
    assert len(limiter._hits) <= 10


def test_rate_limiter_rejects_invalid_limit() -> None:
    with pytest.raises(ValueError):
        SlidingWindowRateLimiter(0)


# --------------------------------------------------------------- RBAC catalogue
def test_every_role_permission_exists_in_catalogue() -> None:
    for perms in ROLE_PERMISSIONS.values():
        assert perms <= set(PERMISSIONS)


def test_every_role_is_mapped() -> None:
    assert set(ROLE_PERMISSIONS) == set(RoleName)


def test_admin_has_everything() -> None:
    assert ROLE_PERMISSIONS[RoleName.ADMIN] == frozenset(PERMISSIONS)


def test_read_only_cannot_modify_or_execute() -> None:
    perms = ROLE_PERMISSIONS[RoleName.READ_ONLY]
    assert not any(p.split(":")[1] in {"manage", "decide", "run", "generate", "note", "recommend", "configure"}
                   for p in perms)


def test_investigator_sees_assigned_cases_only() -> None:
    perms = ROLE_PERMISSIONS[RoleName.INVESTIGATOR]
    assert P.INVESTIGATIONS_READ_ASSIGNED in perms
    assert P.INVESTIGATIONS_READ not in perms and P.TRANSACTIONS_READ not in perms


def test_only_admin_manages_users_rules_llm_and_knowledge() -> None:
    for role, perms in ROLE_PERMISSIONS.items():
        admin_only = {P.USERS_MANAGE, P.RULES_MANAGE, P.LLM_CONFIGURE, P.KNOWLEDGE_MANAGE}
        assert (admin_only <= perms) == (role == RoleName.ADMIN)


def test_audit_details_are_sanitized() -> None:
    clean = sanitize_details(
        {"password": "hunter2", "nested": {"refresh_token": "abc"}, "note": "key sk-abcdefghijklmnop",
         "count": 3, "items": ["Bearer eyJhbGciOi.x.y"]}
    )
    assert clean["password"] == "***REDACTED***"
    assert clean["nested"]["refresh_token"] == "***REDACTED***"
    assert "sk-abcdefghijklmnop" not in clean["note"]
    assert clean["count"] == 3
    assert "eyJhbGciOi" not in clean["items"][0]
