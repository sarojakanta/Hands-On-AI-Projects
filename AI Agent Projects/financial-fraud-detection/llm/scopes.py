"""Configuration scopes: ``default`` plus one per agent (each can use its own provider/model)."""

AGENT_SCOPES: tuple[str, ...] = (
    "supervisor",
    "transaction_analysis",
    "customer_behaviour",
    "fraud_risk",
    "investigation",
    "compliance",
    "reporting",
    "knowledge_graph",
)
ALL_SCOPES: tuple[str, ...] = ("default", *AGENT_SCOPES)
