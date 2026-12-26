"""Which pages a user sees. Usability only: the backend enforces every permission."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PageSpec:
    key: str
    title: str
    icon: str
    permission: str | None  # None: every signed-in user
    also: tuple[str, ...] = ()  # any of these permissions also shows the page
    section: str = "Monitoring"  # sidebar group

    def visible_to(self, permissions: set[str]) -> bool:
        return self.permission is None or bool({self.permission, *self.also} & permissions)


MONITORING, CASES, ADMIN, ACCOUNT = "Monitoring", "Case management", "Administration", "Account"

PAGES: tuple[PageSpec, ...] = (
    PageSpec("overview", "Overview", ":material/dashboard:", "dashboard:read", section=MONITORING),
    PageSpec("transactions", "Transaction Monitoring", ":material/receipt_long:", "transactions:read",
             section=MONITORING),
    PageSpec("alerts", "Fraud Alerts", ":material/notification_important:", "alerts:read", section=MONITORING),
    PageSpec("investigations", "Investigations", ":material/policy:", "investigations:read",
             ("investigations:read_assigned",), section=CASES),
    PageSpec("network", "Network Analysis", ":material/hub:", "transactions:read", section=MONITORING),
    PageSpec("approvals", "Approval Queue", ":material/fact_check:", "approvals:read", section=CASES),
    PageSpec("confirmations", "Customer Confirmations (Simulation)", ":material/phonelink_lock:", "alerts:read",
             section=CASES),
    PageSpec("knowledge", "Knowledge Base", ":material/menu_book:", "knowledge:read", section=CASES),
    PageSpec("risk_settings", "Risk Settings", ":material/tune:", "rules:manage", section=ADMIN),
    PageSpec("users", "Users & Roles", ":material/group:", "users:manage", section=ADMIN),
    PageSpec("llm", "LLM Settings", ":material/smart_toy:", "llm:configure", section=ADMIN),
    PageSpec("audit", "Audit Log", ":material/history:", "audit:read", section=ADMIN),
    PageSpec("account", "My Account", ":material/account_circle:", None, section=ACCOUNT),
)
SECTION_ORDER = (MONITORING, CASES, ADMIN, ACCOUNT)


def visible_pages(permissions: set[str]) -> list[PageSpec]:
    return [p for p in PAGES if p.visible_to(permissions)]


def grouped(specs: list[PageSpec]) -> dict[str, list[PageSpec]]:
    """Visible pages by sidebar section, in SECTION_ORDER (empty sections omitted)."""
    return {s: [p for p in specs if p.section == s] for s in SECTION_ORDER if any(p.section == s for p in specs)}
