-- Attachments. New table only — the DB is user data.

-- message_id is NULL between upload and send (uploads happen first, the send
-- links them). ON DELETE SET NULL, not CASCADE: a rollback-to-draft deletes
-- the user message and must leave its attachments for the client to re-send;
-- the 24h orphan janitor (bungalow.attachments.sweep_orphans) is the backstop
-- for rows that never get re-linked. stored_path is relative to
-- BUNGALOW_DATA_DIR and server-named — the client filename is display only.
CREATE TABLE attachments (
    id TEXT PRIMARY KEY,
    message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    user_uid TEXT NOT NULL REFERENCES users(uid),
    kind TEXT NOT NULL CHECK (kind IN ('image', 'text')),
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    stored_path TEXT NOT NULL,
    token_estimate INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_attachments_message ON attachments(message_id);
-- The janitor's scan: unlinked rows by age.
CREATE INDEX idx_attachments_orphans ON attachments(created_at) WHERE message_id IS NULL;
