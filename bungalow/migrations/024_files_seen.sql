-- When the owner last looked at the project's Files tab: a file whose
-- current version a model's turn wrote after it is marked there. NULL =
-- never looked. Stamped like isoformat(timespec="microseconds") in UTC.
ALTER TABLE projects ADD COLUMN files_seen_at TEXT;
UPDATE projects SET files_seen_at = strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now');   -- nothing reads as changed at the deploy

-- A write refused in a reply whose chat holds another chat's words is kept
-- as a proposal the owner may apply: its tool row (the call's arguments are
-- on the step row), the path as the call named it, why (the reply carried
-- such words, or its chat held them), the file the path named then (NULL:
-- none), and once applied the version it made (plain ids, as 020's provenance).
CREATE TABLE file_proposals (
    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    path TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('carried', 'context')),
    file_id TEXT,
    applied_version_id TEXT,
    applied_number INTEGER,
    applied_at TEXT
);

-- A version the owner made by applying a proposal: the proposal's tool row.
-- It keeps its reply's turn and row (Undo takes it back), and never marks.
ALTER TABLE project_file_versions ADD COLUMN applied_from_message_id TEXT;
