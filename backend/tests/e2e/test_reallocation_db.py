"""Domain-level guarantees checked directly against transactional connections.

These complement the HTTP suite for rules that cannot be driven through the
public API alone: same-batch reference hashes, sign-time re-verification after
the evidence changes, and the open-case uniqueness guard.
"""
import threading
import uuid

import pytest

from core.db import transaction
from core.errors import DomainError
from domain import (
    alerts,
    assessments,
    origins,
    reallocations,
    shape_readings,
)

FERN = {"leaflet_ratio": 0.78, "thickness": 0.18, "edge_variation": 0.75}
TRAIL = {"leaflet_ratio": 0.40, "thickness": 0.34, "edge_variation": 0.44}


def _tag(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def _origin(code, form):
    return {
        "origin": f"{code}-ORG", "donor_badge": f"{code}-DON",
        "source_stub": f"{code}-STUB", "growth_form": form,
    }


def _build_pair(conn, code):
    """Two cards, one pot each, each with an open alert and one assessment."""
    fern = _origin(f"{code}F", "fern")
    trail = _origin(f"{code}T", "trailing")
    origins.add(conn, origins.Origin(**fern))
    origins.add(conn, origins.Origin(**trail))
    origins.register_pot(conn, fern["origin"], origins.Pot(
        pot=f"{code}-P1", location="Rack test slot 1", tag=f"{code}-TAG1"))
    origins.register_pot(conn, trail["origin"], origins.Pot(
        pot=f"{code}-P2", location="Rack test slot 2", tag=f"{code}-TAG2"))
    alerts.add(conn, f"{code}-P1", alerts.Alert(
        code=f"{code}-A1", observed_tag=f"{code}-TAG1", reader="OPERATOR", **FERN))
    alerts.add(conn, f"{code}-P2", alerts.Alert(
        code=f"{code}-A2", observed_tag=f"{code}-TAG2", reader="OPERATOR", **TRAIL))
    first = assessments.run(conn, f"{code}-A1")
    second = assessments.run(conn, f"{code}-A2")
    return fern, trail, first, second


def _request(fern, trail):
    return reallocations.ReallocationRequest(cards=[
        reallocations.StubCount(origin=fern["origin"], expected_pots=1),
        reallocations.StubCount(origin=trail["origin"], expected_pots=1),
    ])


def test_same_batch_required_across_cards():
    with transaction() as conn:
        fern, trail, first, second = _build_pair(conn, "SB")
        assert first["sample_hash"] == second["sample_hash"]

        # Mutate the reference batch, then run a fresh comparison on one alert.
        shape_readings.add(conn, shape_readings.Reference(
            ref="SB-EXTRA", growth_form="fern",
            leaflet_ratio=0.7, thickness=0.2, edge_variation=0.7,
        ))
        refreshed = assessments.run(conn, "SB-A2")
        assert refreshed["sample_hash"] != first["sample_hash"]

        with pytest.raises(DomainError) as exc:
            reallocations.register(conn, _request(fern, trail))
        assert exc.value.status == 409
        assert "same reference batch" in exc.value.detail
        conn.rollback()


def test_signing_reverifies_floor_against_latest_evidence():
    with transaction() as conn:
        fern, trail, _first, _second = _build_pair(conn, "RV")
        case = reallocations.register(conn, _request(fern, trail))
        assert case["status"] == "ready"
        case_id = case["id"]

        # Independent witnesses for both cards.
        for card in (fern, trail):
            conn.execute(
                "INSERT INTO donor_attestations(origin,donor_badge,source_stub,witness) "
                "VALUES(%s,%s,%s,%s)",
                (card["origin"], card["donor_badge"], card["source_stub"],
                 f"WITNESS-{card['origin']}"),
            )

        # After the batch changes, a newer assessment for the fern-side pot no
        # longer supports fern strongly enough, so signing must re-audit and fail.
        shape_readings.add(conn, shape_readings.Reference(
            ref="RV-EXTRA", growth_form="fern",
            leaflet_ratio=0.5, thickness=0.4, edge_variation=0.5,
        ))
        # Replace the strong evidence with trailing-shaped readings on pot 1.
        conn.execute("UPDATE label_alerts SET status='replaced' WHERE code='RV-A1'")
        alerts.add(conn, "RV-P1", alerts.Alert(
            code="RV-A1B", observed_tag="RV-TAG1", reader="OPERATOR", **TRAIL))
        weak = assessments.run(conn, "RV-A1B")
        assert next(o for o in weak["options"] if o["form"] == "fern")["probability"] < 0.70

        with pytest.raises(DomainError) as exc:
            reallocations.sign(conn, case_id, reallocations.ReallocationSign(
                act_ref="RV-ACT",
                new_tags={"RV-P1": "RV-NEW1", "RV-P2": "RV-NEW2"},
            ), reviewer="SUPERVISOR-RV")
        assert exc.value.status == 409
        conn.rollback()


def test_only_one_open_case_per_card_pair():
    with transaction() as conn:
        fern, trail, _first, _second = _build_pair(conn, "OC")
        first_case = reallocations.register(conn, _request(fern, trail))
        assert first_case["status"] == "ready"
        with pytest.raises(DomainError) as exc:
            reallocations.register(conn, _request(fern, trail))
        assert exc.value.status == 409
        assert "open reallocation case" in exc.value.detail
        conn.rollback()


def test_concurrent_registrations_leave_single_open_case():
    run = uuid.uuid4().hex[:8].upper()
    with transaction() as setup:
        fern, trail, _first, _second = _build_pair(setup, f"CC{run}")
        setup.commit()

    outcomes = []

    def worker():
        try:
            with transaction() as conn:
                reallocations.register(conn, _request(fern, trail))
                conn.commit()
            outcomes.append("created")
        except DomainError as exc:
            outcomes.append(exc.status)
        except Exception as exc:  # pragma: no cover - surfaces lock failures
            outcomes.append(f"error:{type(exc).__name__}")

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("created") == 1
    assert set(outcomes) - {"created"} <= {409}
    with transaction() as conn:
        rows = conn.execute(
            "SELECT count(*) AS n FROM pot_reallocations "
            "WHERE origin_a=%s AND origin_b=%s AND status IN ('ready','held')",
            (min(fern["origin"], trail["origin"]),
             max(fern["origin"], trail["origin"])),
        ).fetchone()
        assert rows["n"] == 1
        conn.rollback()


def test_held_case_cannot_be_signed():
    with transaction() as conn:
        fern = _origin("HDF", "fern")
        trail = _origin("HDT", "trailing")
        origins.add(conn, origins.Origin(**fern))
        origins.add(conn, origins.Origin(**trail))
        origins.register_pot(conn, fern["origin"], origins.Pot(
            pot="HD-P1", location="Rack test slot 1", tag="HD-TAG1"))
        origins.register_pot(conn, trail["origin"], origins.Pot(
            pot="HD-P2", location="Rack test slot 2", tag="HD-TAG2"))
        # Both pots look trailing: the fern card can never reach the floor.
        alerts.add(conn, "HD-P1", alerts.Alert(
            code="HD-A1", observed_tag="HD-TAG1", reader="OPERATOR", **TRAIL))
        alerts.add(conn, "HD-P2", alerts.Alert(
            code="HD-A2", observed_tag="HD-TAG2", reader="OPERATOR", **TRAIL))
        assessments.run(conn, "HD-A1")
        assessments.run(conn, "HD-A2")

        case = reallocations.register(conn, _request(fern, trail))
        assert case["status"] == "held"
        with pytest.raises(DomainError) as exc:
            reallocations.sign(conn, case["id"], reallocations.ReallocationSign(
                act_ref="HD-ACT", new_tags={"HD-P1": "HD-NEW1", "HD-P2": "HD-NEW2"},
            ), reviewer="SUPERVISOR-HD")
        assert exc.value.status == 409
        assert "Held reallocation" in exc.value.detail
        conn.rollback()
