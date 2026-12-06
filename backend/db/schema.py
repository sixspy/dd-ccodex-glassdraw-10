from __future__ import annotations

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'operator',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS furnace_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_code TEXT NOT NULL UNIQUE,
    furnace_lane TEXT NOT NULL,
    target_celsius REAL NOT NULL,
    actual_peak_celsius REAL,
    draw_speed_mm_min REAL NOT NULL DEFAULT 12.0,
    batch_status TEXT NOT NULL DEFAULT 'draft',
    maint_plate_on INTEGER NOT NULL DEFAULT 0,
    opened_at TEXT,
    closed_at TEXT,
    operator_id INTEGER,
    notes TEXT,
    FOREIGN KEY (operator_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS anneal_curves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    segment_no INTEGER NOT NULL,
    hold_minutes INTEGER NOT NULL,
    setpoint_celsius REAL NOT NULL,
    cool_rate_c_per_min REAL NOT NULL,
    segment_status TEXT NOT NULL DEFAULT 'pending',
  fan_feedback_ok INTEGER NOT NULL DEFAULT 1,
    logged_to_kiln INTEGER NOT NULL DEFAULT 0,
    UNIQUE(run_id, segment_no),
    FOREIGN KEY (run_id) REFERENCES furnace_runs(id)
);

CREATE TABLE IF NOT EXISTS wall_gauges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_tube_no TEXT NOT NULL,
    kiln_slot_code TEXT NOT NULL,
    measured_mm REAL,
    gauge_reading_ok INTEGER NOT NULL DEFAULT 1,
    sample_returned INTEGER NOT NULL DEFAULT 0,
    inspected_at TEXT,
    inspector_id INTEGER,
    remark TEXT,
    FOREIGN KEY (inspector_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS kiln_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_code TEXT NOT NULL UNIQUE,
    zone TEXT NOT NULL,
    capacity_tubes INTEGER NOT NULL DEFAULT 120,
    occupied_count INTEGER NOT NULL DEFAULT 0,
    cooling_lane INTEGER NOT NULL DEFAULT 0,
    lock_token TEXT,
    lock_owner TEXT,
    lock_expires_at TEXT
);

CREATE TABLE IF NOT EXISTS ship_lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_code TEXT NOT NULL UNIQUE,
    run_id INTEGER,
    slot_id INTEGER,
    in_tube_count INTEGER NOT NULL,
    out_tube_count INTEGER,
    stress_checked INTEGER NOT NULL DEFAULT 0,
    stamp_applied INTEGER NOT NULL DEFAULT 0,
    trial_batch INTEGER NOT NULL DEFAULT 0,
    retail_tag TEXT NOT NULL DEFAULT 'hold',
    ship_status TEXT NOT NULL DEFAULT 'in_kiln',
    wrong_ship_flag INTEGER NOT NULL DEFAULT 0,
    disposition TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES furnace_runs(id),
    FOREIGN KEY (slot_id) REFERENCES kiln_slots(id)
);

CREATE TABLE IF NOT EXISTS stress_stamps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL,
    stress_mpa REAL,
    prefill_blocked INTEGER NOT NULL DEFAULT 1,
    stamped_at TEXT,
    stamper_id INTEGER,
    FOREIGN KEY (lot_id) REFERENCES ship_lots(id),
    FOREIGN KEY (stamper_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS maint_plates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plate_code TEXT NOT NULL UNIQUE,
    furnace_lane TEXT NOT NULL,
    reason TEXT NOT NULL,
    placed_at TEXT NOT NULL,
    lifted_at TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS mutex_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_key TEXT NOT NULL,
    winner TEXT NOT NULL,
    loser TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shadow_holds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL,
    hold_reason TEXT NOT NULL,
    qty_tubes INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    stage TEXT NOT NULL DEFAULT 'shadow',
    confirmed_by INTEGER,
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (lot_id) REFERENCES ship_lots(id),
    FOREIGN KEY (confirmed_by) REFERENCES users(id)
);

-- 错发处置分录（甲写法的整车退回冲销 / 乙写法的影子入库与升正分录）。
-- 同一笔处置的全部分录与 ship_lots 状态、编年留痕在同一个数据库事务内提交。
CREATE TABLE IF NOT EXISTS disposition_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_no TEXT NOT NULL UNIQUE,
    lot_id INTEGER NOT NULL,
    entry_kind TEXT NOT NULL,
    qty_tubes INTEGER NOT NULL,
    direction TEXT NOT NULL DEFAULT 'reversal',
    actor_id INTEGER,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (lot_id) REFERENCES ship_lots(id),
    FOREIGN KEY (actor_id) REFERENCES users(id)
);

-- 编年审计服务：处置留痕（含胜出 committed 终态事件与争用败方 denied 事件）。
-- append_event 使用处置事务传入的连接，因此留痕与处置同生共死。
CREATE TABLE IF NOT EXISTS audit_chronicle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL UNIQUE,
    event_code TEXT NOT NULL,
    lot_id INTEGER,
    lot_code TEXT,
    actor_id INTEGER,
    actor_name TEXT,
    mode TEXT,
    qty_tubes INTEGER NOT NULL DEFAULT 0,
    before_status TEXT,
    after_status TEXT,
    outcome TEXT NOT NULL,
    terminal INTEGER NOT NULL DEFAULT 1,
    detail_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_disposition_entries_lot ON disposition_entries(lot_id);
CREATE INDEX IF NOT EXISTS idx_audit_chronicle_lot ON audit_chronicle(lot_id, id);
"""

TABLE_NAMES = [
    "users",
    "furnace_runs",
    "anneal_curves",
    "wall_gauges",
    "kiln_slots",
    "ship_lots",
    "stress_stamps",
    "maint_plates",
    "mutex_events",
    "shadow_holds",
    "disposition_entries",
    "audit_chronicle",
]