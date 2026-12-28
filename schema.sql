PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- ============ AUTH ============
CREATE TABLE users (
    id            INTEGER PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,                 -- argon2id
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'keeper'
                  CHECK (role IN ('admin','keeper','viewer')),
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    last_login_at TEXT
);

CREATE TABLE password_reset_otps (               -- forgot-password flow
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    otp_hash      TEXT NOT NULL,                 -- argon2id hash of the 6-digit code
    expires_at    TEXT NOT NULL,                 -- UTC, 15 min after issue
    attempts      INTEGER NOT NULL DEFAULT 0,    -- max 5 verification tries
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX idx_password_reset_otps_user ON password_reset_otps(user_id);

-- ============ ENCLOSURES & REPTILES ============
CREATE TABLE enclosures (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,             -- "Rack 1 / Top"
    location   TEXT,                             -- "Vivarium room"
    notes      TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE reptiles (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    species       TEXT NOT NULL,                 -- "Bearded Dragon"
    morph         TEXT,                          -- "Lemon" / "Hypo" ...
    sex           TEXT CHECK (sex IN ('male','female','unknown')),
    hatch_date    TEXT,                          -- ISO date, nullable
    acquired_date TEXT,
    enclosure_id  INTEGER REFERENCES enclosures(id) ON DELETE SET NULL,
    location      TEXT,                          -- free text, e.g. "Vivarium room"
    photo_path    TEXT,                          -- /data/photos/<uuid>.jpg
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deceased')),
    notes         TEXT,
    default_feeder_size_id INTEGER REFERENCES feeder_sizes(id) ON DELETE SET NULL,
    default_feeder_qty INTEGER,                  -- default prey count on the feeding form
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%F','now'))
);
CREATE INDEX idx_reptiles_enclosure ON reptiles(enclosure_id) WHERE status='active';

-- ============ FEEDER INVENTORY ============
CREATE TABLE feeder_items (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,            -- "Dubia Roach"
    category    TEXT NOT NULL DEFAULT 'other'
                CHECK (category IN ('rodent','roach','insect','worm','other')),
    is_active   INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE feeder_sizes (
    id             INTEGER PRIMARY KEY,
    feeder_item_id INTEGER NOT NULL REFERENCES feeder_items(id) ON DELETE CASCADE,
    name           TEXT NOT NULL,                -- "Pinky", "Medium Rat"
    sort_order     INTEGER NOT NULL DEFAULT 0,
    pack_size      INTEGER,                     -- units per pack (NULL = not pack-priced)
    pack_cost      REAL,                        -- pack price in dollars (NULL = unknown)
    unit_cost      REAL,                        -- direct per-unit price in dollars (NULL = unknown)
    UNIQUE (feeder_item_id, name)
);

CREATE TABLE feeder_stock (                      -- current state, 1 row per size
    id             INTEGER PRIMARY KEY,
    feeder_size_id INTEGER NOT NULL UNIQUE REFERENCES feeder_sizes(id) ON DELETE CASCADE,
    quantity       INTEGER NOT NULL DEFAULT 0 CHECK (quantity >= 0),
    low_stock_at   INTEGER NOT NULL DEFAULT 5,   -- alert threshold
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE stock_movements (                   -- ledger: audit + history
    id            INTEGER PRIMARY KEY,
    feeder_size_id INTEGER NOT NULL REFERENCES feeder_sizes(id) ON DELETE CASCADE,
    delta         INTEGER NOT NULL,              -- +20 restock, -1 feeding, ...
    reason        TEXT NOT NULL CHECK (reason IN ('restock','feeding','waste','correction','replacement')),
    feeding_id    INTEGER,                       -- set when reason='feeding' (FK added after feedings)
    user_id       INTEGER REFERENCES users(id),
    note          TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX idx_stock_movements_size_time ON stock_movements(feeder_size_id, created_at DESC);

-- ============ FEEDINGS ============
CREATE TABLE feedings (
    id             INTEGER PRIMARY KEY,
    reptile_id     INTEGER NOT NULL REFERENCES reptiles(id) ON DELETE CASCADE,
    feeder_size_id INTEGER REFERENCES feeder_sizes(id) ON DELETE SET NULL, -- null if no inventory item (e.g. insects by hand)
    count          INTEGER NOT NULL DEFAULT 1 CHECK (count > 0),
    accepted       TEXT NOT NULL DEFAULT 'accepted' CHECK (accepted IN ('accepted','refused')),
    feed_type      TEXT CHECK (feed_type IN ('frozen_thawed','live','other')),
    assisted       INTEGER NOT NULL DEFAULT 0,
    notes          TEXT,
    user_id        INTEGER REFERENCES users(id),
    fed_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX idx_feedings_reptile_time ON feedings(reptile_id, fed_at DESC);
CREATE INDEX idx_feedings_time ON feedings(fed_at DESC);

-- FK added here (circular dependency with stock_movements):
ALTER TABLE stock_movements ADD CONSTRAINT fk_movements_feeding
    REFERENCES feedings(id) ON DELETE SET NULL;

-- ============ WEIGHTS & GROWTH ============
CREATE TABLE weights (
    id         INTEGER PRIMARY KEY,
    reptile_id INTEGER NOT NULL REFERENCES reptiles(id) ON DELETE CASCADE,
    grams      REAL NOT NULL CHECK (grams > 0),
    weighed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    notes      TEXT,
    user_id    INTEGER REFERENCES users(id),
    UNIQUE (reptile_id, weighed_at)              -- one entry per second; UI enforces one per day
);
CREATE INDEX idx_weights_reptile_time ON weights(reptile_id, weighed_at DESC);

-- ============ SHEDS & HEALTH EVENTS ============
CREATE TABLE events (                            -- generic, typed log
    id         INTEGER PRIMARY KEY,
    reptile_id INTEGER NOT NULL REFERENCES reptiles(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type IN
        ('shed_pre','shed_complete','shed_incomplete','substrate_change','fecal','vet','health_note',
         'medication','cleaning','handling','water_change')),
    occurred_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    notes      TEXT,
    user_id    INTEGER REFERENCES users(id)
);
CREATE INDEX idx_events_reptile_time ON events(reptile_id, occurred_at DESC);

CREATE TABLE sheds (                             -- extra fields for shed events
    id             INTEGER PRIMARY KEY,
    event_id       INTEGER NOT NULL UNIQUE REFERENCES events(id) ON DELETE CASCADE,
    quality        TEXT NOT NULL DEFAULT 'complete' CHECK (quality IN ('complete','incomplete')),
    duration_days  INTEGER,                      -- pre-shed/blue -> complete
    difficulty     TEXT CHECK (difficulty IN ('easy','moderate','hard')),
    assisted       INTEGER NOT NULL DEFAULT 0    -- 1 = assisted shed
);

-- ============ SCHEDULES & REMINDERS ============
CREATE TABLE schedules (
    id            INTEGER PRIMARY KEY,
    target_type   TEXT NOT NULL CHECK (target_type IN ('reptile','enclosure')),
    target_id     INTEGER NOT NULL,              -- polymorphic; app-enforced
    name          TEXT NOT NULL,                 -- "Feeding", "Substrate cleaning"
    kind          TEXT NOT NULL CHECK (kind IN ('feeding','cleaning','supplement','weighing','custom','water_change','bulb_replacement')),
    period        INTEGER NOT NULL,              -- 3 (days), 2 (weeks)...
    unit          TEXT NOT NULL CHECK (unit IN ('day','week','month')),
    anchor_date   TEXT NOT NULL,                 -- first due date; subsequent = anchor + n*period
    next_due_at   TEXT NOT NULL,                 -- maintained by scheduler
    feeder_size_id INTEGER REFERENCES feeder_sizes(id) ON DELETE SET NULL, -- default prey for feeding schedules
    default_feeder_qty INTEGER,                 -- default prey count; NULL = fall back to last logged / 1
    days_of_week  TEXT,                          -- "0,1,2,3,4" (0=Mon..6=Sun); NULL = every day
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX idx_schedules_due ON schedules(next_due_at) WHERE is_active = 1;

CREATE TABLE schedule_runs (                     -- which due dates were completed or skipped
    id           INTEGER PRIMARY KEY,
    schedule_id  INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    due_date     TEXT NOT NULL,                  -- the anchor+n*period this run satisfied
    feeding_id   INTEGER REFERENCES feedings(id) ON DELETE SET NULL,
    event_id     INTEGER REFERENCES events(id) ON DELETE SET NULL,
    skipped      INTEGER NOT NULL DEFAULT 0,    -- 1 = cycle skipped, no record logged
    note         TEXT,                          -- optional reason captured on skip
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (schedule_id, due_date)
);

-- ============ HOME ASSISTANT ============
CREATE TABLE ha_settings (                       -- exactly one row
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    base_url      TEXT NOT NULL,                 -- http://ha.local:8123
    token_ciphertext BLOB NOT NULL,              -- Fernet-encrypted LLT
    poll_interval_seconds INTEGER NOT NULL DEFAULT 120,
    notify_service  TEXT,                        -- e.g. "notify.mobile_app_rick_phone"
    last_sync_at  TEXT,
    last_error    TEXT,
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE ha_entity_mappings (
    id           INTEGER PRIMARY KEY,
    entity_id    TEXT NOT NULL UNIQUE,           -- sensor.rack1_top_temp
    enclosure_id INTEGER NOT NULL REFERENCES enclosures(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('temperature','humidity','thermostat')),
    unit         TEXT,                           -- °C / %
    display_name TEXT,                           -- label shown on tiles/charts (NULL = derived from entity_id)
    min_value    REAL,                           -- alert threshold bounds
    max_value    REAL,
    is_active    INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- ============ ALERTS ============
CREATE TABLE alerts (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('low_stock','missed_feeding','missed_task','ha_offline')),
    reference_type TEXT,                         -- 'feeder_size' | 'schedule' | 'enclosure'
    reference_id  INTEGER,
    message       TEXT NOT NULL,
    dedupe_key    TEXT UNIQUE,                   -- e.g. low_stock:feeder_size:7
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    resolved_at   TEXT
);
CREATE INDEX idx_alerts_open ON alerts(created_at DESC) WHERE resolved_at IS NULL;

-- ============ EMAIL ============
CREATE TABLE email_settings (                    -- exactly one row; SMTP for password resets
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    host          TEXT,                          -- NULL/empty = fall back to SMTP_* env vars
    port          INTEGER,
    user          TEXT,
    password_ciphertext BLOB,                    -- Fernet-encrypted (same key as HA token)
    from_addr     TEXT,
    use_tls       INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
