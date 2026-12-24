-- A chat forked from another (M18): copied rows and frozen copies of the
-- mail they carried. Ids and snapshots are plain (never joined): the source
-- may be deleted and the fork keeps everything it copied.
ALTER TABLE conversations ADD COLUMN forked_from TEXT;
ALTER TABLE conversations ADD COLUMN forked_from_number INTEGER;
ALTER TABLE conversations ADD COLUMN forked_from_title TEXT;
ALTER TABLE conversations ADD COLUMN forked_at TEXT;
-- 1: copied history holds a request it sent with no answer copied / one it
-- received and had not answered. Decided at fork time, never recomputed.
ALTER TABLE conversations ADD COLUMN fork_note_sent INTEGER NOT NULL DEFAULT 0;
ALTER TABLE conversations ADD COLUMN fork_note_received INTEGER NOT NULL DEFAULT 0;
-- The source row a copied row was made from: display and replay lookups only.
ALTER TABLE messages ADD COLUMN copied_from TEXT;

-- A carried piece frozen on a copied start row: the render and wire fields of
-- a mail row, with no id that leads back into live mail.
CREATE TABLE mail_copies (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    number INTEGER NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    hold TEXT,
    reason TEXT,
    asked INTEGER,
    sender_number INTEGER,
    sender_title TEXT,
    recipient_number INTEGER NOT NULL,
    recipient_title TEXT NOT NULL,
    request_number INTEGER,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    queued_at TEXT,
    delivered_at TEXT,
    read_at TEXT,
    closed_at TEXT
);
CREATE INDEX idx_mail_copies_message ON mail_copies(message_id, position);
