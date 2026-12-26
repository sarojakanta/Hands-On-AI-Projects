"""Knowledge graph on hand-made data: rings vs. look-alikes, time-ordered money paths, no label leakage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from knowledge_graph.analysis import detect_rings, money_paths, money_sources, neighbourhood, shared_links
from knowledge_graph.builder import (
    AccountRow,
    BeneficiaryRow,
    GraphData,
    LoginRow,
    TransactionRow,
    build_graph,
    node,
)
from knowledge_graph.loader import statements

T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
_n = iter(range(1, 10_000))


def txn(customer: str, account: str, at: datetime, amount: float = 100.0, beneficiary: str | None = None,
        device: str | None = None, ip: str | None = None, kind: str = "TRANSFER") -> TransactionRow:
    return TransactionRow(f"T{next(_n)}", customer, account, beneficiary, device, ip, at, amount, kind)


def base() -> GraphData:
    """Mule ring M1-M3 (shared device and IP, all forward to collector EXT-C), victims V1 and V2,
    a household H1/H2 sharing a laptop, and five customers B1-B5 paying the same biller EXT-B."""
    d = GraphData()
    people = ["M1", "M2", "M3", "V1", "V2", "H1", "H2", *[f"B{i}" for i in range(1, 6)]]
    d.accounts = [AccountRow(f"A-{p}", p) for p in people]
    for m in ("M1", "M2", "M3"):
        d.beneficiaries.append(BeneficiaryRow(f"BEN-{m}-C", m, "EXT-C", None, T0 - timedelta(days=3), "RU"))
        d.logins.append(LoginRow(m, "DEV-M", "IP-M", T0 - timedelta(days=1), "SUCCESS"))
    for v, m in (("V1", "M1"), ("V2", "M2")):
        d.beneficiaries.append(BeneficiaryRow(f"BEN-{v}", v, f"NUM-{m}", f"A-{m}", T0 - timedelta(hours=2), "GB"))
        d.transactions.append(txn(v, f"A-{v}", T0, 5000, f"BEN-{v}", device=f"DEV-{v}"))
        d.transactions.append(txn(m, f"A-{m}", T0 + timedelta(hours=2), 4500, f"BEN-{m}-C", "DEV-M", "IP-M"))
    d.transactions.append(txn("M3", "A-M3", T0 + timedelta(hours=1), 300, "BEN-M3-C", "DEV-M", "IP-M"))
    # Old, unrelated payment by M1 a month earlier: must not be chained after the victim's payment.
    d.beneficiaries.append(BeneficiaryRow("BEN-M1-OLD", "M1", "EXT-OLD", None, T0 - timedelta(days=40), "GB"))
    d.transactions.append(txn("M1", "A-M1", T0 - timedelta(days=30), 900, "BEN-M1-OLD"))
    for h in ("H1", "H2"):
        d.transactions.append(txn(h, f"A-{h}", T0, 20, device="DEV-HOME", ip="IP-HOME", kind="ONLINE_PURCHASE"))
    for i in range(1, 6):
        d.beneficiaries.append(BeneficiaryRow(f"BEN-B{i}", f"B{i}", "EXT-B", None, T0 - timedelta(days=60), "US"))
        d.transactions.append(txn(f"B{i}", f"A-B{i}", T0 - timedelta(days=i), 80, f"BEN-B{i}"))
    return d


def test_mule_ring_found_with_members_payers_and_collector() -> None:
    rings = detect_rings(build_graph(base()))
    assert len(rings) == 1
    r = rings[0]
    assert r["members"] == ["M1", "M2", "M3"] and r["payers"] == ["V1", "V2"]
    assert r["collectors"] == ["EXT-C"] and r["shared_devices"] == ["DEV-M"] and r["shared_ips"] == ["IP-M"]
    assert r["inflow_total"] == 10_000 and r["pass_through_ratio"] == round((4500 * 2 + 300) / 10_000, 2)
    assert r["score"] == 100 and r["ring_id"].startswith("RING-") and r["reasons"]


def test_household_biller_and_hub_are_not_rings() -> None:
    d = base()
    # 30 customers on one public Wi-Fi IP: a hub, it links nobody.
    for i in range(30):
        d.accounts.append(AccountRow(f"A-W{i}", f"W{i}"))
        d.transactions.append(txn(f"W{i}", f"A-W{i}", T0, 10, ip="IP-CAFE", kind="ONLINE_PURCHASE"))
    g = build_graph(d)
    members = {m for r in detect_rings(g) for m in r["members"]}
    assert members == {"M1", "M2", "M3"}  # not H1/H2 (household), B1-B5 (biller) or W* (hub)
    links = shared_links(g, "W0")
    assert links and links[0]["hub"] and links[0]["other_count"] == 29
    assert shared_links(g, "H1")[0]["others"] == ["H2"] and not shared_links(g, "H1")[0]["hub"]


def test_ring_found_by_collector_pass_through_without_shared_device() -> None:
    d = GraphData(accounts=[AccountRow(f"A-{p}", p) for p in ("M1", "M2", "V1", "V2")])
    for m, v in (("M1", "V1"), ("M2", "V2")):
        d.beneficiaries += [BeneficiaryRow(f"BEN-{m}", m, "EXT-C", None, T0 - timedelta(days=2), "RU"),
                            BeneficiaryRow(f"BEN-{v}", v, f"N-{m}", f"A-{m}", T0 - timedelta(days=1), "GB")]
        d.transactions += [txn(v, f"A-{v}", T0, 1000, f"BEN-{v}"),
                           txn(m, f"A-{m}", T0 + timedelta(hours=1), 900, f"BEN-{m}")]
    (ring,) = detect_rings(build_graph(d))
    assert ring["rule"] == "collector with pass-through" and ring["members"] == ["M1", "M2"]


def test_money_paths_follow_time_order_and_rank_by_amount() -> None:
    g = build_graph(base())
    (path,) = money_paths(g, node("ACCOUNT", "A-V1"))
    assert [h["to"] for h in path] == ["ACCOUNT:A-M1", "PAYEE:EXT-C"]  # not the month-old EXT-OLD payment
    assert path[0]["to_owner"] == "M1" and path[-1]["total_amount"] == 4500
    onward = money_paths(g, node("ACCOUNT", "A-M1"), since=T0)
    assert [p[-1]["to"] for p in onward] == ["PAYEE:EXT-C"]
    every = money_paths(g, node("ACCOUNT", "A-M1"))  # no time anchor: all destinations, biggest first
    assert [p[-1]["to"] for p in every] == ["PAYEE:EXT-C", "PAYEE:EXT-OLD"]
    sources = money_sources(g, node("ACCOUNT", "A-M1"), before=T0 + timedelta(hours=2))
    assert [(s["from_owner"], s["total_amount"]) for s in sources] == [("V1", 5000.0)]


def test_as_of_hides_later_links() -> None:
    g = build_graph(base())
    assert detect_rings(g, as_of=T0 - timedelta(days=5)) == []  # before the mules logged in on DEV-M
    assert detect_rings(g, as_of=T0 + timedelta(days=1))


def test_neighbourhood_is_capped_and_hubs_are_not_expanded() -> None:
    d = base()
    for i in range(30):
        d.accounts.append(AccountRow(f"A-W{i}", f"W{i}"))
        d.transactions.append(txn(f"W{i}", f"A-W{i}", T0, 10, ip="IP-CAFE"))
    g = build_graph(d)
    view = neighbourhood(g, [node("CUSTOMER", "W0")], hops=2, max_nodes=200)
    ids = {n["id"] for n in view["nodes"]}
    assert "IP:IP-CAFE" in ids and "CUSTOMER:W1" not in ids  # hub shown, not expanded
    small = neighbourhood(g, [node("CUSTOMER", "M1")], hops=3, max_nodes=5)
    assert len(small["nodes"]) == 5 and small["truncated"]


def test_loader_never_selects_fraud_labels_or_mule_flags() -> None:
    sql = " ".join(str(s.compile()) for s in statements().values()).lower()
    assert "is_fraud_label" not in sql and "fraud_pattern" not in sql and "is_synthetic_mule" not in sql
    assert "full_name" not in sql  # names are not needed and never enter the graph


def test_dot_output_escapes_labels() -> None:
    from dashboards.views.graph_widgets import to_dot

    dot = to_dot({"nodes": [{"id": 'CUSTOMER:a"b', "type": "CUSTOMER", "label": 'a"b'},
                            {"id": "PAYEE:X", "type": "PAYEE", "label": "X"}],
                  "edges": [{"source": 'CUSTOMER:a"b', "target": "PAYEE:X", "kind": "PAYS", "count": 2,
                             "total_amount": 10.0}]}, highlight={"PAYEE:X"})
    assert '"CUSTOMER:a\\"b"' in dot and "PAYS 2x 10" in dot and "penwidth=3" in dot
