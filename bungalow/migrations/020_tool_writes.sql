-- Model writes. A version a tool wrote records the chat (SET NULL when the
-- chat goes), the turn and the tool row that wrote it, the version it was made
-- from, and the version the file had before the turn first wrote it; turn,
-- row and versions are plain ids (the revert reads them while the turn's rows
-- are deleted, and a key to versions would block version deletes).
ALTER TABLE project_file_versions ADD COLUMN conversation_id TEXT
    REFERENCES conversations(id) ON DELETE SET NULL;
ALTER TABLE project_file_versions ADD COLUMN turn_id TEXT;
ALTER TABLE project_file_versions ADD COLUMN message_id TEXT;
ALTER TABLE project_file_versions ADD COLUMN parent_version_id TEXT;
ALTER TABLE project_file_versions ADD COLUMN turn_base_version_id TEXT;
ALTER TABLE project_file_versions ADD COLUMN undone_at TEXT;

-- An entry (file or folder) a model's turn created, and where it put it: Undo
-- or Stop deletes it unless someone changed, renamed or moved it since.
ALTER TABLE project_entries ADD COLUMN created_turn_id TEXT;
ALTER TABLE project_entries ADD COLUMN created_parent_id TEXT;
ALTER TABLE project_entries ADD COLUMN created_name TEXT;

-- How a turn ended, on its last row, when that isn't an answer:
-- 'changes_limit' (the change limit ended it and kept what it made). A turn
-- ending on a step or tool row without it was never finished.
ALTER TABLE messages ADD COLUMN turn_end TEXT;

CREATE INDEX idx_versions_conversation ON project_file_versions(conversation_id)
    WHERE conversation_id IS NOT NULL;
CREATE INDEX idx_versions_turn ON project_file_versions(owner_uid, turn_id)
    WHERE turn_id IS NOT NULL;
CREATE INDEX idx_versions_message ON project_file_versions(message_id)
    WHERE message_id IS NOT NULL;
CREATE INDEX idx_entries_created_turn ON project_entries(owner_uid, created_turn_id)
    WHERE created_turn_id IS NOT NULL;
