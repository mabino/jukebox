CREATE TABLE queue_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id    TEXT NOT NULL REFERENCES tracks (video_id),
    added_by    TEXT NOT NULL,
    added_at    REAL NOT NULL,
    status      TEXT NOT NULL
                CHECK (status IN ('queued', 'playing', 'played', 'skipped', 'removed', 'failed')),
    finished_at REAL
);

CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL);

CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE skip_votes (
    item_id INTEGER NOT NULL REFERENCES queue_items (id) ON DELETE CASCADE,
    email   TEXT NOT NULL,
    PRIMARY KEY (item_id, email)
);

CREATE TABLE tracks (
    video_id       TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    channel        TEXT NOT NULL DEFAULT '',
    duration_s     INTEGER NOT NULL DEFAULT 0,
    cache_file     TEXT,
    cache_bytes    INTEGER NOT NULL DEFAULT 0,
    cache_status   TEXT NOT NULL DEFAULT 'none'
                   CHECK (cache_status IN ('none', 'pending', 'ready', 'failed')),
    cache_error    TEXT,
    play_count     INTEGER NOT NULL DEFAULT 0,
    last_played_at REAL,
    autodj_banned  INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL
);

CREATE TABLE users (
    email     TEXT PRIMARY KEY,
    nickname  TEXT,
    last_seen REAL NOT NULL
);

CREATE TABLE votes (
    item_id INTEGER NOT NULL REFERENCES queue_items (id) ON DELETE CASCADE,
    email   TEXT NOT NULL, value INTEGER NOT NULL DEFAULT 1 CHECK (value IN (-1, 1)),
    PRIMARY KEY (item_id, email)
);

CREATE TABLE watchlist (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id    TEXT NOT NULL UNIQUE,
    is_short    INTEGER NOT NULL CHECK (is_short IN (0, 1)),
    title       TEXT NOT NULL,
    channel     TEXT NOT NULL,
    duration_s  INTEGER NOT NULL,
    added_by    TEXT NOT NULL,
    watched_at  REAL
);

CREATE TABLE watchlist_votes (
    item_id INTEGER NOT NULL REFERENCES watchlist (id) ON DELETE CASCADE,
    email   TEXT NOT NULL,
    value   INTEGER NOT NULL CHECK (value IN (-1, 1)),
    PRIMARY KEY (item_id, email)
);

CREATE INDEX queue_items_status ON queue_items (status, added_at);
