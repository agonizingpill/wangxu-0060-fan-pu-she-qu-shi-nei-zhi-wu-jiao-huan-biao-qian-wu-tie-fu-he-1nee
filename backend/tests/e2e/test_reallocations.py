"""End-to-end checks for cross-card pot reallocation.

Run against the live API (uvicorn) plus the queue worker:

    BASE_URL=http://127.0.0.1:19639 python -m pytest tests/e2e -q
"""
import os
import time
import uuid

import httpx
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:19639").rstrip("/")
PASSWORDS = {
    "admin": "admin-wangxu-demo",
    "operator": "operator-wangxu-demo",
    "viewer": "viewer-wangxu-demo",
}
FERN_STRONG = {"leaflet_ratio": 0.78, "thickness": 0.18, "edge_variation": 0.75}
SUCC_STRONG = {"leaflet_ratio": 0.27, "thickness": 0.79, "edge_variation": 0.13}
TRAIL_STRONG = {"leaflet_ratio": 0.40, "thickness": 0.34, "edge_variation": 0.44}
# Steps 5 and 6 on the fern->trailing line: soft mixed evidence.
FERN_SOFT = {"leaflet_ratio": 0.570, "thickness": 0.270, "edge_variation": 0.570}
TRAIL_SOFT = {"leaflet_ratio": 0.534, "thickness": 0.286, "edge_variation": 0.540}


@pytest.fixture(scope="session")
def client():
    with httpx.Client(base_url=BASE_URL, timeout=15) as api:
        yield api


def login(client, role):
    resp = client.post("/auth/login", json={"username": role, "password": PASSWORDS[role]})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest.fixture(scope="session")
def admin(client):
    return login(client, "admin")


@pytest.fixture(scope="session")
def operator(client):
    return login(client, "operator")


@pytest.fixture(scope="session")
def viewer(client):
    return login(client, "viewer")


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def unique(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def create_origin(client, token, origin, donor, stub, form):
    resp = client.post("/origins", headers=auth(token), json={
        "origin": origin, "donor_badge": donor, "source_stub": stub, "growth_form": form,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


def register_pot(client, token, origin, pot, tag):
    resp = client.post(f"/origins/{origin}/pots", headers=auth(token), json={
        "pot": pot, "location": f"Rack test, slot {pot[-3:]}", "tag": tag,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


def open_alert(client, token, pot, tag, code, reading):
    payload = {"code": code, "observed_tag": tag, "reader": "OPERATOR", **reading}
    resp = client.post(f"/pots/{pot}/alerts", headers=auth(token), json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def assess(client, token, alert_code):
    resp = client.post(f"/alerts/{alert_code}/compare", headers=auth(token))
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    for _ in range(60):
        job = client.get(f"/jobs/{job_id}", headers=auth(token)).json()
        if job["status"] == "succeeded":
            return job["result"]
        if job["status"] == "failed":
            pytest.fail(f"classification job failed: {job['error']}")
        time.sleep(0.25)
    pytest.fail("classification job timed out")


def attest(client, token, origin, donor, stub):
    resp = client.post(f"/origins/{origin}/attestation", headers=auth(token),
                       json={"donor_badge": donor, "source_stub": stub})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_correction_partition_sign_and_idempotent_retry(client, admin, operator):
    """Two swapped cards: unique winning partition, then idempotent signing."""
    run = uuid.uuid4().hex[:8].upper()
    origin_fern = f"ORG-F-{run}"
    origin_succ = f"ORG-S-{run}"
    donor_f, stub_f = f"DON-F-{run}", f"STUB-F-{run}"
    donor_s, stub_s = f"DON-S-{run}", f"STUB-S-{run}"

    # Every pot is mis-homed: the fern card currently holds succulent-shaped
    # plants and vice versa, so the winning partition moves all four pots.
    fern_pots = [
        (f"POT-{run}-F1", f"TAG-{run}-F1", SUCC_STRONG),
        (f"POT-{run}-F2", f"TAG-{run}-F2", SUCC_STRONG),
    ]
    succ_pots = [
        (f"POT-{run}-S1", f"TAG-{run}-S1", FERN_STRONG),
        (f"POT-{run}-S2", f"TAG-{run}-S2", FERN_STRONG),
    ]
    create_origin(client, admin, origin_fern, donor_f, stub_f, "fern")
    create_origin(client, admin, origin_succ, donor_s, stub_s, "succulent")
    alert_codes = {}
    for origin, pots in ((origin_fern, fern_pots), (origin_succ, succ_pots)):
        for pot, tag, reading in pots:
            register_pot(client, operator, origin, pot, tag)
            code = unique("ALR")
            open_alert(client, operator, pot, tag, code, reading)
            alert_codes[pot] = code
            assess(client, operator, code)

    # Stub counts confirm each card truly holds two pots.
    resp = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_fern, "expected_pots": 2},
            {"origin": origin_succ, "expected_pots": 2},
        ],
    })
    assert resp.status_code == 201, resp.text
    case = resp.json()
    case_id = case["id"]
    assert case["status"] == "ready"
    assert case["eligible_count"] >= 1
    assert case["tied"] is False
    assignment = case["assignments"]
    assert set(assignment) == {origin_fern, origin_succ}
    # The fern card receives the two fern-shaped plants it was missing.
    assert sorted(assignment[origin_fern]) == sorted([succ_pots[0][0], succ_pots[1][0]])
    assert sorted(assignment[origin_succ]) == sorted([fern_pots[0][0], fern_pots[1][0]])
    for mean in case["card_means"].values():
        assert mean >= 0.70

    # The query interface exposes the same plan snapshot before signing.
    preview = client.get(f"/pot-reallocations/{case_id}", headers=auth(operator)).json()
    assert preview["status"] == "ready"
    assert preview["lines"] == []
    assert preview["card_means"] == case["card_means"]
    assert preview["card_scores"] == case["card_scores"]
    assert preview["plan_summary"]["card_means"] == case["card_means"]

    # Both cards carry independent donor attestations, neither is the supervisor.
    attest(client, operator, origin_fern, donor_f, stub_f)
    attest(client, operator, origin_succ, donor_s, stub_s)

    moved = [pot for group in assignment.values() for pot in group]
    new_tags = {pot: f"NEW-{pot[4:]}" for pot in moved}
    sign_resp = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-{run}-01", "new_tags": new_tags,
    })
    assert sign_resp.status_code == 201, sign_resp.text
    signed = sign_resp.json()
    assert signed["status"] == "signed"
    assert signed["act_ref"] == f"ACT-{run}-01"
    assert len(signed["lines"]) == 4
    for line in signed["lines"]:
        assert line["origin_before"] != line["origin_after"]
        assert line["tag_before"] != line["tag_after"]
        assert line["probability"] >= 0.70
    for card in signed["card_results"]:
        assert card["mean_probability"] >= 0.70
        assert len(card["pots"]) == 2

    # Pot records now reflect corrected attribution and labels.
    for pot in moved:
        row = client.get(
            f"/origins/{_origin_of(signed, pot)}/pots", headers=auth(operator)
        ).json()
        match = next(item for item in row if item["pot"] == pot)
        assert match["tag"] == new_tags[pot]
    for pot, code in alert_codes.items():
        alert = client.get(f"/alerts/{code}", headers=auth(operator)).json()
        assert alert["status"] == "replaced"

    # Retrying the signature must not move any pot again.
    retry = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-{run}-01", "new_tags": new_tags,
    })
    assert retry.status_code == 201, retry.text
    assert retry.json()["status"] == "signed"
    for pot in moved:
        row = client.get(
            f"/origins/{_origin_of(signed, pot)}/pots", headers=auth(operator)
        ).json()
        match = next(item for item in row if item["pot"] == pot)
        assert match["tag"] == new_tags[pot]

    # A different act reference on the same case is rejected.
    conflict = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-{run}-99", "new_tags": new_tags,
    })
    assert conflict.status_code == 409

    # The correction interface exposes before/after attribution and scores.
    detail = client.get(f"/pot-reallocations/{case_id}", headers=auth(operator)).json()
    assert {line["origin_before"] for line in detail["lines"]} == {origin_fern, origin_succ}
    assert {line["origin_after"] for line in detail["lines"]} == {origin_fern, origin_succ}
    assert all("probability" in line for line in detail["lines"])


def _origin_of(signed_case, pot):
    for line in signed_case["lines"]:
        if line["pot"] == pot:
            return line["origin_after"]
    raise KeyError(pot)


def test_tied_top_score_is_held(client, admin, operator):
    """Two equally good partitions must suspend the case instead of guessing.

    Four pots, two per card: one strong fern anchor, one strong trailing
    anchor, and two pots carrying identical soft mixed evidence.  Exactly two
    partitions clear the 0.70 means and their summed scores coincide.
    """
    run = uuid.uuid4().hex[:8].upper()
    origin_fern = f"ORG-TF-{run}"
    origin_trail = f"ORG-TT-{run}"
    create_origin(client, admin, origin_fern, f"DON-TF-{run}", f"STUB-TF-{run}", "fern")
    create_origin(client, admin, origin_trail, f"DON-TT-{run}", f"STUB-TT-{run}", "trailing")
    readings = (FERN_STRONG, FERN_SOFT, FERN_SOFT, TRAIL_STRONG)
    homes = (origin_fern, origin_fern, origin_trail, origin_trail)
    pots = []
    for index, (reading, home) in enumerate(zip(readings, homes, strict=True)):
        pot = f"POT-T{run}-{index}"
        tag = f"TAG-T{run}-{index}"
        register_pot(client, operator, home, pot, tag)
        code = unique("ALR")
        open_alert(client, operator, pot, tag, code, reading)
        assess(client, operator, code)
        pots.append(pot)

    resp = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_fern, "expected_pots": 2},
            {"origin": origin_trail, "expected_pots": 2},
        ],
    })
    assert resp.status_code == 201, resp.text
    case = resp.json()
    assert case["status"] == "held"
    assert case["tied"] is True
    assert case["assignments"] is None
    assert case["eligible_count"] == 2

    attest(client, operator, origin_fern, f"DON-TF-{run}", f"STUB-TF-{run}")
    attest(client, operator, origin_trail, f"DON-TT-{run}", f"STUB-TT-{run}")
    rejected = client.post(f"/pot-reallocations/{case['id']}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-T{run}-01",
        "new_tags": {pot: f"NEW-T{pot[3:]}" for pot in pots},
    })
    assert rejected.status_code == 409


def test_no_eligible_partition_is_held(client, admin, operator):
    """When every card would fall under the 0.70 mean, the case is suspended."""
    run = uuid.uuid4().hex[:8].upper()
    origin_a = f"ORG-H1-{run}"
    origin_b = f"ORG-H2-{run}"
    create_origin(client, admin, origin_a, f"DON-H1-{run}", f"STUB-H1-{run}", "fern")
    create_origin(client, admin, origin_b, f"DON-H2-{run}", f"STUB-H2-{run}", "fern")
    pots = []
    for index in range(4):
        pot = f"POT-H{run}-{index}"
        tag = f"TAG-H{run}-{index}"
        home = origin_a if index < 2 else origin_b
        register_pot(client, operator, home, pot, tag)
        code = unique("ALR")
        open_alert(client, operator, pot, tag, code, TRAIL_STRONG)
        assess(client, operator, code)
        pots.append(pot)

    resp = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_a, "expected_pots": 2},
            {"origin": origin_b, "expected_pots": 2},
        ],
    })
    assert resp.status_code == 201, resp.text
    case = resp.json()
    assert case["status"] == "held"
    assert case["eligible_count"] == 0
    assert case["tied"] is False
    assert "floor" in case["hold_reason"]


def test_stub_count_mismatch_and_duplicate_case_are_rejected(client, admin, operator):
    run = uuid.uuid4().hex[:8].upper()
    origin_a = f"ORG-D1-{run}"
    origin_b = f"ORG-D2-{run}"
    create_origin(client, admin, origin_a, f"DON-D1-{run}", f"STUB-D1-{run}", "fern")
    create_origin(client, admin, origin_b, f"DON-D2-{run}", f"STUB-D2-{run}", "succulent")
    for index, (home, reading) in enumerate(((origin_a, FERN_STRONG), (origin_b, SUCC_STRONG))):
        pot = f"POT-D{run}-{index}"
        tag = f"TAG-D{run}-{index}"
        register_pot(client, operator, home, pot, tag)
        code = unique("ALR")
        open_alert(client, operator, pot, tag, code, reading)
        assess(client, operator, code)

    bad_counts = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_a, "expected_pots": 1},
            {"origin": origin_b, "expected_pots": 2},
        ],
    })
    assert bad_counts.status_code == 409

    ok = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_a, "expected_pots": 1},
            {"origin": origin_b, "expected_pots": 1},
        ],
    })
    assert ok.status_code == 201, ok.text
    duplicate = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_a, "expected_pots": 1},
            {"origin": origin_b, "expected_pots": 1},
        ],
    })
    assert duplicate.status_code == 409


def test_witness_and_role_rules(client, admin, operator, viewer):
    run = uuid.uuid4().hex[:8].upper()
    origin_fern = f"ORG-WF-{run}"
    origin_succ = f"ORG-WS-{run}"
    donor_f, stub_f = f"DON-WF-{run}", f"STUB-WF-{run}"
    donor_s, stub_s = f"DON-WS-{run}", f"STUB-WS-{run}"
    create_origin(client, admin, origin_fern, donor_f, stub_f, "fern")
    create_origin(client, admin, origin_succ, donor_s, stub_s, "succulent")
    pots = []
    for home, reading in ((origin_fern, FERN_STRONG), (origin_succ, SUCC_STRONG)):
        pot = f"POT-W{run}-{len(pots)}"
        tag = f"TAG-W{run}-{len(pots)}"
        register_pot(client, operator, home, pot, tag)
        code = unique("ALR")
        open_alert(client, operator, pot, tag, code, reading)
        assess(client, operator, code)
        pots.append(pot)

    case = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_fern, "expected_pots": 1},
            {"origin": origin_succ, "expected_pots": 1},
        ],
    }).json()
    case_id = case["id"]
    new_tags = {pot: f"NEW-W{pot[3:]}" for pot in pots}

    # Viewers cannot register or sign.
    forbidden = client.post("/pot-reallocations", headers=auth(viewer), json={
        "cards": [
            {"origin": origin_fern, "expected_pots": 1},
            {"origin": origin_succ, "expected_pots": 1},
        ],
    })
    assert forbidden.status_code in (403, 409)
    no_sign = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(viewer), json={
        "act_ref": f"ACT-W{run}-01", "new_tags": new_tags,
    })
    assert no_sign.status_code == 403

    # Without any attestation the supervisor lacks independent witnesses.
    missing = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-W{run}-01", "new_tags": new_tags,
    })
    assert missing.status_code == 409

    # Only one witness is not enough.
    attest(client, operator, origin_fern, donor_f, stub_f)
    half = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-W{run}-01", "new_tags": new_tags,
    })
    assert half.status_code == 409

    attest(client, operator, origin_succ, donor_s, stub_s)
    signed = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-W{run}-01", "new_tags": new_tags,
    })
    assert signed.status_code == 201, signed.text

    # Viewer may read the correction interface.
    seen = client.get(f"/pot-reallocations/{case_id}", headers=auth(viewer))
    assert seen.status_code == 200
    assert seen.json()["status"] == "signed"


def test_tag_payload_guards(client, admin, operator):
    run = uuid.uuid4().hex[:8].upper()
    origin_fern = f"ORG-GF-{run}"
    origin_succ = f"ORG-GS-{run}"
    donor_f, stub_f = f"DON-GF-{run}", f"STUB-GF-{run}"
    donor_s, stub_s = f"DON-GS-{run}", f"STUB-GS-{run}"
    create_origin(client, admin, origin_fern, donor_f, stub_f, "fern")
    create_origin(client, admin, origin_succ, donor_s, stub_s, "succulent")
    specs = [(origin_fern, FERN_STRONG), (origin_succ, SUCC_STRONG)]
    pots = []
    for index, (home, reading) in enumerate(specs):
        pot = f"POT-G{run}-{index}"
        tag = f"TAG-G{run}-{index}"
        register_pot(client, operator, home, pot, tag)
        code = unique("ALR")
        open_alert(client, operator, pot, tag, code, reading)
        assess(client, operator, code)
        pots.append((pot, tag))
    attest(client, operator, origin_fern, donor_f, stub_f)
    attest(client, operator, origin_succ, donor_s, stub_s)
    case_id = client.post("/pot-reallocations", headers=auth(operator), json={
        "cards": [
            {"origin": origin_fern, "expected_pots": 1},
            {"origin": origin_succ, "expected_pots": 1},
        ],
    }).json()["id"]

    # Missing a pot in the tag map.
    missing = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-G{run}-01",
        "new_tags": {pots[0][0]: f"NEW-G{run}-0"},
    })
    assert missing.status_code == 409

    # Duplicate replacement tags.
    dup = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-G{run}-01",
        "new_tags": {pots[0][0]: f"NEW-G{run}-X", pots[1][0]: f"NEW-G{run}-X"},
    })
    assert dup.status_code == 409

    # Keeping the current physical tag is forbidden.
    same = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-G{run}-01",
        "new_tags": {pots[0][0]: pots[0][1], pots[1][0]: f"NEW-G{run}-1"},
    })
    assert same.status_code == 409

    # Invalid code pattern is a 422 validation error.
    invalid = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-G{run}-01",
        "new_tags": {pots[0][0]: "bad tag!", pots[1][0]: f"NEW-G{run}-1"},
    })
    assert invalid.status_code == 422

    # Reusing a tag already held by another pot is rejected cleanly.
    collision = client.post(f"/pot-reallocations/{case_id}/sign", headers=auth(admin), json={
        "act_ref": f"ACT-G{run}-01",
        "new_tags": {pots[0][0]: pots[1][1], pots[1][0]: f"NEW-G{run}-1"},
    })
    assert collision.status_code == 409


def test_unknown_case_detail_404(client, operator):
    resp = client.get("/pot-reallocations/99999999", headers=auth(operator))
    assert resp.status_code == 404
