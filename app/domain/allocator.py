"""Allocation: decide WHICH node supplies each unit of each SKU.

Pure functions only (no database), so they are easy to unit test and to benchmark.
Step 3 ships the GREEDY baseline. Step 9 adds an exact search that minimises shipments;
this greedy stays as the baseline that the harness compares against.
"""
from dataclasses import dataclass
from math import asin, cos, radians, sin, sqrt


@dataclass(frozen=True)
class Candidate:
    sku_id: str
    node_id: str
    sellable: int        # available - safety_stock: what ONLINE orders may take from this node
    distance_km: float


@dataclass(frozen=True)
class PlanLine:
    sku_id: str
    node_id: str
    qty: int


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in km."""
    dlat, dlng = radians(lat2 - lat1), radians(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2
    return 2 * 6371.0088 * asin(sqrt(a))


def _by_sku(candidates):
    grouped: dict[str, list[Candidate]] = {}
    for c in candidates:
        grouped.setdefault(c.sku_id, []).append(c)
    return grouped


def plan_greedy(demand: dict[str, int], candidates: list[Candidate]) -> list[PlanLine] | None:
    """Naive baseline: for each SKU take stock from the NEAREST nodes first.
    It ignores how many shipments result, which is exactly why it can be wrong.
    Deterministic: ties broken by node_id. Returns None if stock is insufficient."""
    grouped = _by_sku(candidates)
    plan: list[PlanLine] = []
    for sku in sorted(demand):
        need = demand[sku]
        for c in sorted(grouped.get(sku, []), key=lambda c: (c.distance_km, c.node_id)):
            take = min(need, c.sellable)
            if take > 0:
                plan.append(PlanLine(sku, c.node_id, take))
                need -= take
            if need == 0:
                break
        if need > 0:
            return None
    return plan


def shortfall(demand: dict[str, int], candidates: list[Candidate]) -> list[str]:
    """SKUs whose total sellable stock (all nodes) is below the requested quantity."""
    totals: dict[str, int] = {}
    for c in candidates:
        totals[c.sku_id] = totals.get(c.sku_id, 0) + c.sellable
    return sorted(s for s, q in demand.items() if totals.get(s, 0) < q)
