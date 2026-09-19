-- PDF attachments for vision models (M8.6): a PDF is stored once as a
-- `document` row — kept for download, never sent — and rendered into one
-- `image` row per page that points back at it (`source_id`, `page`). Pages
-- are ordinary images to every reader; the document row is skipped by the
-- history assembly. `kind` is a CHECK constraint, which SQLite cannot widen
-- in place, so the table is rebuilt: same columns and defaults plus the two
-- new ones, the message index recreated, rows copied verbatim. Nothing else
-- references `attachments`, so the rebuild has no foreign-key fallout; the
-- ON DELETE SET NULL on `source_id` means deleting a document row leaves its
-- pages standing as plain images.
CREATE TABLE attachments_new (
    id TEXT PRIMARY KEY,
    message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    user_uid TEXT NOT NULL REFERENCES users(uid),
    kind TEXT NOT NULL CHECK (kind IN ('image', 'text', 'document')),
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    stored_path TEXT NOT NULL,
    token_estimate INTEGER,
    created_at TEXT NOT NULL,
    source_id TEXT REFERENCES attachments_new(id) ON DELETE SET NULL,
    page INTEGER
);
INSERT INTO attachments_new (id, message_id, user_uid, kind, filename, mime, size,
    stored_path, token_estimate, created_at)
  SELECT id, message_id, user_uid, kind, filename, mime, size, stored_path, token_estimate,
    created_at FROM attachments;
DROP TABLE attachments;
ALTER TABLE attachments_new RENAME TO attachments;
CREATE INDEX idx_attachments_message ON attachments(message_id);
CREATE INDEX idx_attachments_source ON attachments(source_id);
