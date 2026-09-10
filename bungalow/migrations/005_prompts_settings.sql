-- System prompts, the prompt library, per-user settings. ALTERs, new
-- tables and one index drop — the DB is user data.

-- Snapshot pinned at creation and immutable like the model: the TEXT is
-- stored, not a library reference, so editing or deleting a library row never
-- changes what an existing conversation sends. NULL = no system prompt.
ALTER TABLE conversations ADD COLUMN system_prompt TEXT;
ALTER TABLE conversations ADD COLUMN system_prompt_name TEXT;

-- The library. owner_uid NULL = shared preset (admin-managed); an owned row is
-- one user's custom. No cascade from users: nothing deletes user rows.
CREATE TABLE prompts (
    id TEXT PRIMARY KEY,
    owner_uid TEXT REFERENCES users(uid),
    name TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_prompts_owner ON prompts(owner_uid, name);

-- One row per user, written by the first PUT /api/settings; no row = these
-- defaults (GET never creates one). Streaming defaults ON, the other two OFF.
CREATE TABLE user_settings (
    uid TEXT PRIMARY KEY REFERENCES users(uid),
    color_scheme TEXT NOT NULL DEFAULT 'lavender-light',
    default_reasoning INTEGER NOT NULL DEFAULT 0,
    default_streaming INTEGER NOT NULL DEFAULT 1,
    default_long_response INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

-- The M2 partial index meant for the janitor's scan. In the shipped
-- configuration (no ANALYZE ever runs, so no sqlite_stat1) the planner never
-- picks it for that query — it probes idx_attachments_message with
-- message_id = NULL instead (EXPLAIN QUERY PLAN, SQLite 3.45, empty and
-- 5000-row tables alike) — so it was a write cost on every attachment row for
-- nothing. IF EXISTS: a DB that already lost it by hand must still migrate.
DROP INDEX IF EXISTS idx_attachments_orphans;
