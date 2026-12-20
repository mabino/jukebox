-- Watchlist entries never enter the song catalog, cache or playback engine.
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
