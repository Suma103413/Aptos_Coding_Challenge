"""Pure unit tests of the greedy baseline (no DB). The 'splits shipments' test DOCUMENTS greedy's weakness;
Step 9's exact allocator must beat it."""
from app.domain.allocator import Candidate, plan_greedy, shortfall


def cands(*rows):
    return [Candidate(*r) for r in rows]


def test_greedy_is_wrong_on_fewest_shipments_example():
    # Order 1xA, 1xB, 1xC. W1(10km): A,B. S7(5km): C. W2(40km): A,B,C. Best = W2 alone (1 shipment).
    candidates = cands(
        ("A", "W1", 5, 10), ("B", "W1", 5, 10), ("C", "S7", 5, 5),
        ("A", "W2", 5, 40), ("B", "W2", 5, 40), ("C", "W2", 5, 40),
    )
    plan = plan_greedy({"A": 1, "B": 1, "C": 1}, candidates)
    assert {l.node_id for l in plan} == {"W1", "S7"}  # 2 shipments: the known greedy flaw


def test_safety_stock_means_zero_sellable_is_skipped():
    plan = plan_greedy({"A": 2}, cands(("A", "S7", 1, 5), ("A", "W2", 9, 40)))
    assert [(l.node_id, l.qty) for l in plan] == [("S7", 1), ("W2", 1)]  # S7 only has 1 sellable


def test_insufficient_stock_returns_none_and_names_the_sku():
    c = cands(("A", "W1", 1, 10))
    assert plan_greedy({"A": 2}, c) is None
    assert shortfall({"A": 2, "B": 1}, c) == ["A", "B"]


def test_deterministic_tie_break_by_node_id():
    c = cands(("A", "N2", 5, 10), ("A", "N1", 5, 10))
    assert [l.node_id for l in plan_greedy({"A": 1}, c)] == ["N1"]
