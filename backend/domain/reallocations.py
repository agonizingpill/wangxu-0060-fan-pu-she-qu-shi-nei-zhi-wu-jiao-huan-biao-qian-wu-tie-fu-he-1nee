"""Re-attribute pots between two donor cards whose stubs were swapped.

The duty officer supplements the actual stub counts for the two cards, then the
same-batch QDA references decide whether every pot can be covered: each card
gets exactly as many pots as its stub records, one pot can only belong to one
card, and the mean probability of the card's attested growth form must reach
0.70.  Eligible partitions are ranked by the summed form probabilities.  When
no partition qualifies, or the best total score is tied, the case is held.
The supervisor signs with an independent witness from each card; signing is
idempotent and never moves a pot twice.
"""
from itertools import combinations
import re

from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator

from core.errors import DomainError
from domain import assessments, origins, provenance

PROBABILITY_FLOOR = 0.70
_CODE_RE = re.compile(origins.CODE)


class StubCount(BaseModel):
    origin: str = Field(pattern=origins.CODE)
    expected_pots: int = Field(ge=0)


class ReallocationRequest(BaseModel):
    cards: list[StubCount] = Field(min_length=2, max_length=2)


class ReallocationSign(BaseModel):
    act_ref: str = Field(pattern=origins.CODE)
    new_tags: dict[str, str] = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def _check_codes(self):
        for pot, tag in self.new_tags.items():
            if not _CODE_RE.fullmatch(pot) or not _CODE_RE.fullmatch(tag):
                raise ValueError("Pot and replacement tag must match the inventory code pattern")
        return self


def _pair(body):
    cards = sorted(body.cards, key=lambda item: item.origin)
    if cards[0].origin == cards[1].origin:
        raise DomainError(409, "Two distinct donor cards are required")
    if any(card.expected_pots <= 0 for card in cards):
        raise DomainError(409, "Each donor card must receive at least one pot")
    return cards


def _form_probability(measured, form):
    for option in measured["options"]:
        if option["form"] == form:
            return float(option["probability"])
    raise DomainError(409, "Shape comparison does not cover the attested growth form")


def _probability_map(measured):
    values = {option["form"]: float(option["probability"]) for option in measured["options"]}
    if len(values) != len(measured["options"]):
        raise DomainError(409, "Shape comparison returned duplicate growth forms")
    return values


def _open_alert(conn, pot):
    rows = conn.execute(
        "SELECT * FROM label_alerts WHERE pot=%s AND status='open' ORDER BY code",
        (pot,),
    ).fetchall()
    if len(rows) != 1:
        raise DomainError(409, "Each disputed pot needs exactly one open mislabel alert")
    return rows[0]


def _latest_assessment(conn, code):
    row = conn.execute(
        "SELECT max(id) AS id FROM shape_assessments WHERE alert=%s", (code,)
    ).fetchone()
    if row["id"] is None:
        raise DomainError(409, "A same-batch shape comparison is required for every disputed pot")
    return assessments.get(conn, row["id"])


def _one_sample_batch(measured_rows):
    digests = {row["sample_hash"] for row in measured_rows}
    if len(digests) != 1:
        raise DomainError(409, "All disputed pots must be judged from the same reference batch")
    return digests.pop()


def _evidence(conn, plants):
    """Map every disputed pot to its open alert, QDA assessment and form score."""
    evidence = {}
    measured_rows = []
    for plant in plants:
        code = plant["pot"]
        alert_row = _open_alert(conn, code)
        if alert_row["observed_tag"] != plant["tag"]:
            raise DomainError(409, "Alert does not describe the current label on this pot")
        measured = _latest_assessment(conn, alert_row["code"])
        if measured["alert"] != alert_row["code"]:
            raise DomainError(409, "Shape comparison must belong to the pot alert")
        measured_rows.append(measured)
        evidence[code] = {
            "alert": alert_row["code"],
            "assessment": measured["id"],
            "probabilities": _probability_map(measured),
        }
    _one_sample_batch(measured_rows)
    return evidence


def _plan(cards, plants, evidence, card_forms):
    total = len(plants)
    need_a = cards[0].expected_pots
    if need_a + cards[1].expected_pots != total:
        raise DomainError(409, "Stub counts must account for every disputed pot exactly once")
    codes = sorted(plant["pot"] for plant in plants)
    eligible = []
    for chosen in combinations(codes, need_a):
        group_a = set(chosen)
        split = {
            cards[0].origin: sorted(group_a),
            cards[1].origin: sorted(code for code in codes if code not in group_a),
        }
        means, totals = {}, {}
        for card in cards:
            members = split[card.origin]
            form = card_forms[card.origin]
            values = [evidence[code]["probabilities"][form] for code in members]
            mean = sum(values) / len(members)
            if mean < PROBABILITY_FLOOR:
                means = None
                break
            means[card.origin] = round(mean, 6)
            totals[card.origin] = round(sum(values), 6)
        if means is None:
            continue
        eligible.append({
            "assignments": split,
            "card_means": means,
            "card_scores": totals,
            "total_score": round(sum(totals.values()), 6),
        })
    if not eligible:
        return None, {
            "status": "held",
            "hold_reason": "No partition keeps each card above the probability floor",
            "eligible_count": 0,
            "top_score": None,
            "tied": False,
        }
    best = max(item["total_score"] for item in eligible)
    leaders = [item for item in eligible if item["total_score"] == best]
    if len(leaders) > 1:
        return None, {
            "status": "held",
            "hold_reason": "Highest total score is tied between partitions",
            "eligible_count": len(eligible),
            "top_score": best,
            "tied": True,
        }
    winner = leaders[0]
    winner.update({
        "status": "ready",
        "eligible_count": len(eligible),
        "tied": False,
    })
    return winner, None


def register(conn, body):
    cards = _pair(body)
    origin_a, origin_b = cards[0].origin, cards[1].origin
    family_a = origins.get(conn, origin_a, lock=True)
    family_b = origins.get(conn, origin_b, lock=True)
    card_forms = {origin_a: family_a["growth_form"], origin_b: family_b["growth_form"]}
    open_case = conn.execute(
        "SELECT id FROM pot_reallocations WHERE origin_a=%s AND origin_b=%s "
        "AND status IN ('ready','held') FOR UPDATE",
        (origin_a, origin_b),
    ).fetchone()
    if open_case is not None:
        raise DomainError(409, "An open reallocation case already exists for this card pair")

    plants = conn.execute(
        "SELECT p.*, o.growth_form AS form FROM pots p "
        "JOIN exchange_origins o ON o.origin=p.origin "
        "WHERE p.origin IN (%s,%s) ORDER BY p.pot FOR UPDATE",
        (origin_a, origin_b),
    ).fetchall()
    if not plants:
        raise DomainError(404, "No potted items registered under these donor cards")
    evidence = _evidence(conn, plants)
    winner, held = _plan(cards, plants, evidence, card_forms)

    if held is not None:
        row = conn.execute(
            "INSERT INTO pot_reallocations(origin_a,origin_b,expected_a,expected_b,status,"
            "hold_reason,eligible_count,top_score,tied) VALUES(%s,%s,%s,%s,'held',%s,%s,%s,%s) "
            "RETURNING *",
            (origin_a, origin_b, cards[0].expected_pots, cards[1].expected_pots,
             held["hold_reason"], held["eligible_count"], held["top_score"], held["tied"]),
        ).fetchone()
        return detail(conn, row["id"])

    row = conn.execute(
        "INSERT INTO pot_reallocations(origin_a,origin_b,expected_a,expected_b,status,"
        "assignments,plan_summary,eligible_count,top_score,tied) "
        "VALUES(%s,%s,%s,%s,'ready',%s,%s,%s,%s,false) RETURNING *",
        (origin_a, origin_b, cards[0].expected_pots, cards[1].expected_pots,
         Jsonb(winner["assignments"]),
         Jsonb({"card_means": winner["card_means"], "card_scores": winner["card_scores"]}),
         winner["eligible_count"], winner["total_score"]),
    ).fetchone()
    return detail(conn, row["id"])


def sign(conn, case_id, body, reviewer):
    case = conn.execute(
        "SELECT * FROM pot_reallocations WHERE id=%s FOR UPDATE", (case_id,)
    ).fetchone()
    if case is None:
        raise DomainError(404, "Reallocation case not found")
    if case["status"] == "signed":
        if case["act_ref"] != body.act_ref:
            raise DomainError(409, "Reallocation was already signed under another act reference")
        return detail(conn, case_id)
    if case["status"] != "ready":
        raise DomainError(409, "Held reallocation cannot be signed")

    provenance.require(conn, case["origin_a"], reviewer)
    provenance.require(conn, case["origin_b"], reviewer)
    assignments = case["assignments"]
    moved = {pot for group in assignments.values() for pot in group}
    destination = {}
    for origin, group in assignments.items():
        for pot in group:
            destination[pot] = origin

    plants = {row["pot"]: row for row in conn.execute(
        "SELECT * FROM pots WHERE pot = ANY(%s) FOR UPDATE", (sorted(moved),)
    ).fetchall()}
    if set(plants) != moved:
        raise DomainError(404, "A disputed pot disappeared before signing")
    if set(body.new_tags) != moved:
        raise DomainError(409, "Replacement tags must name every disputed pot exactly once")
    if len(set(body.new_tags.values())) != len(body.new_tags):
        raise DomainError(409, "Replacement tags must be distinct")
    taken = {
        row["tag"] for row in conn.execute(
            "SELECT tag FROM pots WHERE tag = ANY(%s)", (sorted(set(body.new_tags.values())),)
        ).fetchall()
    }
    if taken:
        raise DomainError(409, "Replacement tag is already used by another pot")

    lines = []
    fresh_measurements = []
    card_probs = {card: [] for card in assignments}
    for pot in sorted(moved):
        plant = plants[pot]
        new_tag = body.new_tags[pot]
        if new_tag == plant["tag"]:
            raise DomainError(409, "Replacement tag must differ from the current physical tag")
        alert_row = _open_alert(conn, pot)
        if alert_row["observed_tag"] != plant["tag"]:
            raise DomainError(409, "Alert no longer describes the current label on this pot")
        measured = _latest_assessment(conn, alert_row["code"])
        fresh_measurements.append(measured)
        target_origin = destination[pot]
        form = origins.get(conn, target_origin)["growth_form"]
        probability = _form_probability(measured, form)
        card_probs[target_origin].append(probability)
        lines.append((pot, plant, target_origin, new_tag, alert_row["code"],
                      measured["id"], form, probability))
    _one_sample_batch(fresh_measurements)
    for card_origin, values in card_probs.items():
        if sum(values) / len(values) < PROBABILITY_FLOOR:
            raise DomainError(409, "Fresh evidence drops this card below the probability floor")

    conn.execute(
        "UPDATE pot_reallocations SET status='signed',act_ref=%s,reviewed_by=%s,"
        "signed_at=now() WHERE id=%s",
        (body.act_ref, reviewer, case_id),
    )
    for pot, plant, target_origin, new_tag, code, assessment_id, form, probability in lines:
        conn.execute(
            "UPDATE pots SET origin=%s,tag=%s WHERE pot=%s",
            (target_origin, new_tag, pot),
        )
        conn.execute(
            "UPDATE label_alerts SET status='replaced' WHERE code=%s", (code,)
        )
        conn.execute(
            "INSERT INTO pot_reallocation_lines(board,pot,origin_before,origin_after,"
            "tag_before,tag_after,alert,assessment,form,probability) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (case_id, pot, plant["origin"], target_origin, plant["tag"], new_tag,
             code, assessment_id, form, probability),
        )
    return detail(conn, case_id)


def detail(conn, case_id):
    header = conn.execute(
        "SELECT * FROM pot_reallocations WHERE id=%s", (case_id,)
    ).fetchone()
    if header is None:
        raise DomainError(404, "Reallocation case not found")
    lines = conn.execute(
        "SELECT * FROM pot_reallocation_lines WHERE board=%s ORDER BY pot", (case_id,)
    ).fetchall()
    result = dict(header)
    result["lines"] = lines
    if header["plan_summary"] is not None and not lines:
        result["card_means"] = header["plan_summary"]["card_means"]
        result["card_scores"] = header["plan_summary"]["card_scores"]
    if lines:
        cards = {}
        for line in lines:
            bucket = cards.setdefault(line["origin_after"], {
                "origin": line["origin_after"], "pots": [],
                "score": 0.0, "probabilities": [],
            })
            bucket["pots"].append(line["pot"])
            bucket["score"] = round(bucket["score"] + float(line["probability"]), 6)
            bucket["probabilities"].append(float(line["probability"]))
        for bucket in cards.values():
            bucket["mean_probability"] = round(
                sum(bucket["probabilities"]) / len(bucket["probabilities"]), 6
            )
            del bucket["probabilities"]
        result["card_results"] = sorted(cards.values(), key=lambda item: item["origin"])
    return result
