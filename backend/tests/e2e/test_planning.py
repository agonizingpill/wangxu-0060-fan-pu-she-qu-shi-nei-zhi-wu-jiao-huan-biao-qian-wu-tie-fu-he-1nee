"""Pure partition-planning tests: no database required."""
import pytest

from core.errors import DomainError
from domain import reallocations as r


def _card(origin, count):
    return r.StubCount(origin=origin, expected_pots=count)


def _plant(pot, form="fern"):
    return {"pot": pot, "form": form}


def _evidence(pot, probs):
    return {"alert": f"{pot}-ALERT", "assessment": 1, "probabilities": probs}


def _request(a="CARD-A", b="CARD-B", ca=1, cb=1):
    return [_card(a, ca), _card(b, cb)]


def test_unique_winner_when_one_partition_qualifies():
    cards = _request(ca=1, cb=1)
    plants = [_plant("P1"), _plant("P2")]
    evidence = {
        "P1": _evidence("P1", {"fern": 0.9, "succulent": 0.05, "trailing": 0.05}),
        "P2": _evidence("P2", {"fern": 0.2, "succulent": 0.75, "trailing": 0.05}),
    }
    forms = {"CARD-A": "fern", "CARD-B": "succulent"}
    winner, held = r._plan(cards, plants, evidence, forms)
    assert held is None
    assert winner["status"] == "ready"
    assert winner["assignments"]["CARD-A"] == ["P1"]
    assert winner["assignments"]["CARD-B"] == ["P2"]
    assert winner["eligible_count"] == 1
    assert winner["tied"] is False


def test_held_when_no_partition_clears_floor():
    cards = _request(ca=1, cb=1)
    plants = [_plant("P1"), _plant("P2")]
    evidence = {
        "P1": _evidence("P1", {"fern": 0.4, "succulent": 0.5, "trailing": 0.1}),
        "P2": _evidence("P2", {"fern": 0.45, "succulent": 0.45, "trailing": 0.1}),
    }
    forms = {"CARD-A": "fern", "CARD-B": "succulent"}
    winner, held = r._plan(cards, plants, evidence, forms)
    assert winner is None
    assert held["status"] == "held"
    assert held["eligible_count"] == 0
    assert held["tied"] is False
    assert "floor" in held["hold_reason"]


def test_held_on_exact_total_score_tie():
    cards = _request(ca=2, cb=2)
    plants = [_plant(f"P{i}") for i in range(1, 5)]
    # Strong anchors plus two identical soft pots: two partitions tie exactly.
    evidence = {
        "P1": _evidence("P1", {"fern": 1.0, "trailing": 0.0, "succulent": 0.0}),
        "P2": _evidence("P2", {"fern": 0.55, "trailing": 0.45, "succulent": 0.0}),
        "P3": _evidence("P3", {"fern": 0.55, "trailing": 0.45, "succulent": 0.0}),
        "P4": _evidence("P4", {"fern": 0.0, "trailing": 1.0, "succulent": 0.0}),
    }
    forms = {"CARD-A": "fern", "CARD-B": "trailing"}
    winner, held = r._plan(cards, plants, evidence, forms)
    assert winner is None
    assert held["tied"] is True
    assert held["eligible_count"] == 2


def test_counts_must_cover_every_pot():
    cards = _request(ca=1, cb=1)
    plants = [_plant("P1"), _plant("P2"), _plant("P3")]
    evidence = {f"P{i}": _evidence(f"P{i}", {"fern": 0.9, "trailing": 0.1}) for i in range(1, 4)}
    forms = {"CARD-A": "fern", "CARD-B": "trailing"}
    with pytest.raises(DomainError) as exc:
        r._plan(cards, plants, evidence, forms)
    assert exc.value.status == 409


def test_pair_rejects_duplicate_cards():
    body = r.ReallocationRequest(cards=[_card("SAME", 1), _card("SAME", 1)])
    with pytest.raises(DomainError) as exc:
        r._pair(body)
    assert exc.value.status == 409


def test_pair_rejects_zero_counts():
    for counts in ((0, 0), (0, 1), (1, 0)):
        body = r.ReallocationRequest(cards=[
            _card("AAA", counts[0]), _card("BBB", counts[1]),
        ])
        with pytest.raises(DomainError) as exc:
            r._pair(body)
        assert exc.value.status == 409
        assert "at least one pot" in exc.value.detail


def test_probability_map_rejects_duplicate_forms():
    measured = {"options": [
        {"form": "fern", "probability": 0.5},
        {"form": "fern", "probability": 0.5},
    ]}
    with pytest.raises(DomainError) as exc:
        r._probability_map(measured)
    assert exc.value.status == 409
