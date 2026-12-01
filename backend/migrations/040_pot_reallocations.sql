CREATE TABLE pot_reallocations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    origin_a text NOT NULL REFERENCES exchange_origins(origin),
    origin_b text NOT NULL REFERENCES exchange_origins(origin),
    expected_a int NOT NULL CHECK(expected_a >= 1),
    expected_b int NOT NULL CHECK(expected_b >= 1),
    status text NOT NULL CHECK(status IN ('ready','held','signed')),
    hold_reason text,
    assignments jsonb,
    plan_summary jsonb,
    eligible_count int,
    top_score double precision,
    tied boolean NOT NULL DEFAULT false,
    act_ref text UNIQUE,
    reviewed_by text,
    signed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK(origin_a < origin_b),
    CHECK((status = 'held') = (assignments IS NULL)),
    CHECK((status = 'signed') = (act_ref IS NOT NULL))
);
CREATE TABLE pot_reallocation_lines (
    board bigint NOT NULL REFERENCES pot_reallocations(id),
    pot text NOT NULL REFERENCES pots(pot),
    origin_before text NOT NULL,
    origin_after text NOT NULL,
    tag_before text NOT NULL,
    tag_after text NOT NULL,
    alert text NOT NULL REFERENCES label_alerts(code),
    assessment bigint NOT NULL REFERENCES shape_assessments(id),
    form text NOT NULL CHECK(form IN ('fern','succulent','trailing')),
    probability real NOT NULL CHECK(probability BETWEEN 0 AND 1),
    PRIMARY KEY(board, pot)
);
CREATE UNIQUE INDEX one_open_reallocation_pair
    ON pot_reallocations(origin_a, origin_b) WHERE status IN ('ready','held');
