CREATE TABLE forecast_bundles (
    bundle_id INTEGER PRIMARY KEY,
    origin_time_utc TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('dry-run', 'live')),
    decision_time_utc TEXT NOT NULL,
    deadline_utc TEXT NOT NULL,
    model_version TEXT NOT NULL,
    request_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'prepared'
        CHECK (state IN ('prepared', 'accepted', 'expired', 'conflict')),
    receipt_json TEXT,
    submission_id TEXT,
    submitted_at_utc TEXT,
    last_error TEXT,
    UNIQUE (origin_time_utc, mode)
);

CREATE TABLE forecast_values (
    bundle_id INTEGER NOT NULL REFERENCES forecast_bundles(bundle_id),
    building_id TEXT NOT NULL REFERENCES buildings(building_id),
    horizon_hours INTEGER NOT NULL CHECK (horizon_hours IN (6, 24)),
    target_time_utc TEXT NOT NULL,
    demand_kw REAL NOT NULL CHECK (demand_kw BETWEEN 0 AND 100000),
    source_cursor INTEGER NOT NULL,
    source_method TEXT NOT NULL CHECK (length(source_method) > 0),
    PRIMARY KEY (bundle_id, building_id, horizon_hours),
    FOREIGN KEY (source_cursor, building_id)
        REFERENCES demand_readings(cursor, building_id)
);

CREATE TABLE submission_attempts (
    attempt_id INTEGER PRIMARY KEY,
    bundle_id INTEGER NOT NULL REFERENCES forecast_bundles(bundle_id),
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT,
    http_status INTEGER,
    error TEXT
);

CREATE INDEX bundles_by_state ON forecast_bundles(mode, state, origin_time_utc);
