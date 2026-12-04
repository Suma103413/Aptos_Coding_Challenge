"""The generator must be deterministic (reproducible failures) and match the assignment's scale."""
from harness.generate_data import generate, make_carts


def test_same_seed_same_scenario_and_carts():
    a, b = generate(7), generate(7)
    assert a.nodes == b.nodes and a.stock == b.stock
    assert make_carts(a, 50, seed=3) == make_carts(b, 50, seed=3)
    assert generate(8).stock != a.stock


def test_scale_matches_the_assignment():
    sc = generate(42)
    assert sum(1 for n in sc.nodes if n[1] == "warehouse") == 5
    assert sum(1 for n in sc.nodes if n[1] == "store") == 200
    assert len(sc.skus()) == 50
    assert 1000 <= sc.total_units() <= 1500  # "about 1,200 units"
    keys = [(s[0], s[1]) for s in sc.stock]
    assert len(keys) == len(set(keys))


def test_carts_only_reference_known_skus_with_positive_qty():
    sc = generate(42)
    known = set(sc.skus())
    for cart in make_carts(sc, 200, seed=1):
        assert cart["lines"] and all(l["sku_id"] in known and l["qty"] > 0 for l in cart["lines"])
