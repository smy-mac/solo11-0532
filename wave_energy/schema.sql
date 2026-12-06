BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS scenes (
    scene_id TEXT PRIMARY KEY, mode TEXT NOT NULL,
    config TEXT NOT NULL, initial TEXT NOT NULL,
    tick INTEGER NOT NULL CHECK(tick BETWEEN 0 AND 10000),
    version INTEGER NOT NULL CHECK(version > 0)
);
CREATE TABLE IF NOT EXISTS floats (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS moorings (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cylinders (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accumulators (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS buses (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS critical_loads (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ordinary_loads (scene_id TEXT PRIMARY KEY REFERENCES scenes, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts (
    scene_id TEXT NOT NULL, request_id TEXT NOT NULL, command TEXT NOT NULL,
    payload TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(scene_id, request_id)
);
CREATE TABLE IF NOT EXISTS facts (
    seq INTEGER PRIMARY KEY, scene_id TEXT NOT NULL REFERENCES scenes,
    version INTEGER NOT NULL, tick INTEGER NOT NULL, command TEXT NOT NULL,
    request_id TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(scene_id, version), UNIQUE(scene_id, request_id)
);
CREATE TABLE IF NOT EXISTS samples (
    scene_id TEXT NOT NULL REFERENCES scenes, tick INTEGER NOT NULL,
    source_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), UNIQUE(scene_id, source_id), UNIQUE(scene_id, tick, source_id)
);
CREATE TABLE IF NOT EXISTS maintenance (
    scene_id TEXT NOT NULL REFERENCES scenes, version INTEGER NOT NULL,
    tick INTEGER NOT NULL, action TEXT NOT NULL, evidence_id TEXT, payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, version), UNIQUE(scene_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS heave_frames (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, source_id TEXT NOT NULL,
    upstream_tick INTEGER CHECK(upstream_tick IS NULL), payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), FOREIGN KEY(scene_id,tick,source_id) REFERENCES samples(scene_id,tick,source_id)
);
CREATE TABLE IF NOT EXISTS pump_entries (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, source_id TEXT NOT NULL,
    upstream_tick INTEGER CHECK(upstream_tick = tick), payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), FOREIGN KEY(scene_id,tick,source_id) REFERENCES samples(scene_id,tick,source_id),
    FOREIGN KEY(scene_id,upstream_tick) REFERENCES heave_frames(scene_id,tick)
);
CREATE TABLE IF NOT EXISTS generation_entries (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, source_id TEXT NOT NULL,
    upstream_tick INTEGER NOT NULL CHECK(upstream_tick = tick), payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), FOREIGN KEY(scene_id,tick,source_id) REFERENCES samples(scene_id,tick,source_id),
    FOREIGN KEY(scene_id,upstream_tick) REFERENCES pump_entries(scene_id,tick)
);
CREATE TABLE IF NOT EXISTS bus_entries (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, source_id TEXT NOT NULL,
    upstream_tick INTEGER CHECK(upstream_tick = tick), payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), FOREIGN KEY(scene_id,tick,source_id) REFERENCES samples(scene_id,tick,source_id),
    FOREIGN KEY(scene_id,upstream_tick) REFERENCES generation_entries(scene_id,tick)
);
CREATE TABLE IF NOT EXISTS supply_entries (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, source_id TEXT NOT NULL,
    upstream_tick INTEGER NOT NULL CHECK(upstream_tick = tick), payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), FOREIGN KEY(scene_id,tick,source_id) REFERENCES samples(scene_id,tick,source_id),
    FOREIGN KEY(scene_id,upstream_tick) REFERENCES bus_entries(scene_id,tick)
);
CREATE TABLE IF NOT EXISTS trim_orders (
    scene_id TEXT NOT NULL REFERENCES scenes,
    order_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    opened_tick INTEGER NOT NULL CHECK(opened_tick BETWEEN 0 AND 10000),
    status TEXT NOT NULL CHECK(status IN ('ACTIVE','CLOSED')),
    definition TEXT NOT NULL,
    opened_version INTEGER NOT NULL,
    closed_version INTEGER,
    handover TEXT,
    PRIMARY KEY(scene_id, order_id),
    UNIQUE(scene_id, version)
);
CREATE TABLE IF NOT EXISTS trim_moves (
    scene_id TEXT NOT NULL REFERENCES scenes,
    order_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK(seq >= 1),
    version INTEGER NOT NULL,
    tick INTEGER NOT NULL CHECK(tick BETWEEN 0 AND 10000),
    request_id TEXT NOT NULL,
    to_height INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(scene_id, order_id, seq),
    UNIQUE(scene_id, version),
    FOREIGN KEY(scene_id, order_id) REFERENCES trim_orders(scene_id, order_id)
);
PRAGMA user_version=1;
COMMIT;
