-- Encrypted projects, files (E2). Names and paths of an encrypted project's
-- files and attachments hold sealed BLOBs (bungalow.crypto); its name keys
-- and blob hashes are keyed HMACs starting with char(1), which no plain name
-- key or hex digest can. An attachment uploaded into an encrypted project
-- names it in sealed_for, and may only join that project's chats.
ALTER TABLE attachments ADD COLUMN sealed_for TEXT;

CREATE TRIGGER sealed_project_entries_insert_plain BEFORE INSERT ON project_entries
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.encrypted = 1)) AND (((typeof(NEW.name) = 'text' AND NEW.name <> '') OR (typeof(NEW.created_name) = 'text' AND NEW.created_name <> '')) OR substr(NEW.name_key, 1, 1) <> char(1))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_project_entries_insert_misplaced BEFORE INSERT ON project_entries
WHEN (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.encrypted = 1)) AND (((typeof(NEW.name) = 'blob' AND substr(NEW.name, 1, 3) = x'424b31') OR (typeof(NEW.created_name) = 'blob' AND substr(NEW.created_name, 1, 3) = x'424b31')) OR substr(NEW.name_key, 1, 1) = char(1))) OR ((typeof(NEW.name) = 'blob' AND substr(NEW.name, 1, 3) = x'424b31') AND (NEW.project_id IS NULL OR hex(substr(NEW.name, 5, 1)) <> printf('%02X', length(CAST(NEW.project_id AS BLOB))) OR substr(NEW.name, 6, length(CAST(NEW.project_id AS BLOB))) <> CAST(NEW.project_id AS BLOB))) OR ((typeof(NEW.created_name) = 'blob' AND substr(NEW.created_name, 1, 3) = x'424b31') AND (NEW.project_id IS NULL OR hex(substr(NEW.created_name, 5, 1)) <> printf('%02X', length(CAST(NEW.project_id AS BLOB))) OR substr(NEW.created_name, 6, length(CAST(NEW.project_id AS BLOB))) <> CAST(NEW.project_id AS BLOB)))
BEGIN SELECT RAISE(ABORT, 'sealed_value_misplaced'); END;

CREATE TRIGGER sealed_project_entries_update_plain BEFORE UPDATE OF name, created_name, name_key, project_id ON project_entries
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.encrypted = 1)) AND (((typeof(NEW.name) = 'text' AND NEW.name <> '') OR (typeof(NEW.created_name) = 'text' AND NEW.created_name <> '')) OR substr(NEW.name_key, 1, 1) <> char(1))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_project_entries_update_misplaced BEFORE UPDATE OF name, created_name, name_key, project_id ON project_entries
WHEN (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.encrypted = 1)) AND (((typeof(NEW.name) = 'blob' AND substr(NEW.name, 1, 3) = x'424b31') OR (typeof(NEW.created_name) = 'blob' AND substr(NEW.created_name, 1, 3) = x'424b31')) OR substr(NEW.name_key, 1, 1) = char(1))) OR ((typeof(NEW.name) = 'blob' AND substr(NEW.name, 1, 3) = x'424b31') AND (NEW.project_id IS NULL OR hex(substr(NEW.name, 5, 1)) <> printf('%02X', length(CAST(NEW.project_id AS BLOB))) OR substr(NEW.name, 6, length(CAST(NEW.project_id AS BLOB))) <> CAST(NEW.project_id AS BLOB))) OR ((typeof(NEW.created_name) = 'blob' AND substr(NEW.created_name, 1, 3) = x'424b31') AND (NEW.project_id IS NULL OR hex(substr(NEW.created_name, 5, 1)) <> printf('%02X', length(CAST(NEW.project_id AS BLOB))) OR substr(NEW.created_name, 6, length(CAST(NEW.project_id AS BLOB))) <> CAST(NEW.project_id AS BLOB)))
BEGIN SELECT RAISE(ABORT, 'sealed_value_misplaced'); END;

CREATE TRIGGER sealed_file_proposals_insert_plain BEFORE INSERT ON file_proposals
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1)) AND ((typeof(NEW.path) = 'text' AND NEW.path <> ''))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_file_proposals_insert_misplaced BEFORE INSERT ON file_proposals
WHEN (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1)) AND ((typeof(NEW.path) = 'blob' AND substr(NEW.path, 1, 3) = x'424b31'))) OR ((typeof(NEW.path) = 'blob' AND substr(NEW.path, 1, 3) = x'424b31') AND ((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) IS NULL OR hex(substr(NEW.path, 5, 1)) <> printf('%02X', length(CAST((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AS BLOB))) OR substr(NEW.path, 6, length(CAST((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AS BLOB))) <> CAST((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AS BLOB)))
BEGIN SELECT RAISE(ABORT, 'sealed_value_misplaced'); END;

CREATE TRIGGER sealed_file_proposals_update_plain BEFORE UPDATE OF path, message_id ON file_proposals
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1)) AND ((typeof(NEW.path) = 'text' AND NEW.path <> ''))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_file_proposals_update_misplaced BEFORE UPDATE OF path, message_id ON file_proposals
WHEN (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1)) AND ((typeof(NEW.path) = 'blob' AND substr(NEW.path, 1, 3) = x'424b31'))) OR ((typeof(NEW.path) = 'blob' AND substr(NEW.path, 1, 3) = x'424b31') AND ((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) IS NULL OR hex(substr(NEW.path, 5, 1)) <> printf('%02X', length(CAST((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AS BLOB))) OR substr(NEW.path, 6, length(CAST((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AS BLOB))) <> CAST((SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AS BLOB)))
BEGIN SELECT RAISE(ABORT, 'sealed_value_misplaced'); END;

CREATE TRIGGER sealed_attachments_insert_plain BEFORE INSERT ON attachments
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AND p.encrypted = 1)) AND ((typeof(NEW.filename) = 'text' AND NEW.filename <> ''))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_attachments_insert_misplaced BEFORE INSERT ON attachments
WHEN (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AND p.encrypted = 1)) AND ((typeof(NEW.filename) = 'blob' AND substr(NEW.filename, 1, 3) = x'424b31'))) OR ((typeof(NEW.filename) = 'blob' AND substr(NEW.filename, 1, 3) = x'424b31') AND (COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) IS NULL OR hex(substr(NEW.filename, 5, 1)) <> printf('%02X', length(CAST(COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AS BLOB))) OR substr(NEW.filename, 6, length(CAST(COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AS BLOB))) <> CAST(COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AS BLOB))) OR ((typeof(NEW.filename) = 'blob' AND substr(NEW.filename, 1, 3) = x'424b31') AND NEW.sealed_for IS NULL)
BEGIN SELECT RAISE(ABORT, 'sealed_value_misplaced'); END;

CREATE TRIGGER sealed_attachments_update_plain BEFORE UPDATE OF filename, sealed_for, message_id ON attachments
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AND p.encrypted = 1)) AND ((typeof(NEW.filename) = 'text' AND NEW.filename <> ''))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_attachments_update_misplaced BEFORE UPDATE OF filename, sealed_for, message_id ON attachments
WHEN (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AND p.encrypted = 1)) AND ((typeof(NEW.filename) = 'blob' AND substr(NEW.filename, 1, 3) = x'424b31'))) OR ((typeof(NEW.filename) = 'blob' AND substr(NEW.filename, 1, 3) = x'424b31') AND (COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) IS NULL OR hex(substr(NEW.filename, 5, 1)) <> printf('%02X', length(CAST(COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AS BLOB))) OR substr(NEW.filename, 6, length(CAST(COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AS BLOB))) <> CAST(COALESCE(NEW.sealed_for, (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) AS BLOB))) OR ((typeof(NEW.filename) = 'blob' AND substr(NEW.filename, 1, 3) = x'424b31') AND NEW.sealed_for IS NULL)
BEGIN SELECT RAISE(ABORT, 'sealed_value_misplaced'); END;

CREATE TRIGGER attachments_project_insert BEFORE INSERT ON attachments
WHEN (NEW.sealed_for IS NOT NULL AND NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.sealed_for AND p.encrypted = 1))) OR (NEW.message_id IS NOT NULL AND ((EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1) AND NEW.sealed_for IS NOT (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) OR (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1)) AND NEW.sealed_for IS NOT NULL))) OR (NEW.version_id IS NOT NULL AND ((EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT v.project_id FROM project_file_versions v WHERE v.id = NEW.version_id) AND p.encrypted = 1) AND NEW.sealed_for IS NOT (SELECT v.project_id FROM project_file_versions v WHERE v.id = NEW.version_id)) OR (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT v.project_id FROM project_file_versions v WHERE v.id = NEW.version_id) AND p.encrypted = 1)) AND NEW.sealed_for IS NOT NULL)))
BEGIN SELECT RAISE(ABORT, 'attachment_project_mismatch'); END;

CREATE TRIGGER attachments_project_update BEFORE UPDATE OF message_id, sealed_for, version_id ON attachments
WHEN (NEW.sealed_for IS NOT NULL AND NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.sealed_for AND p.encrypted = 1))) OR (NEW.message_id IS NOT NULL AND ((EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1) AND NEW.sealed_for IS NOT (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id)) OR (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT c.project_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = NEW.message_id) AND p.encrypted = 1)) AND NEW.sealed_for IS NOT NULL))) OR (NEW.version_id IS NOT NULL AND ((EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT v.project_id FROM project_file_versions v WHERE v.id = NEW.version_id) AND p.encrypted = 1) AND NEW.sealed_for IS NOT (SELECT v.project_id FROM project_file_versions v WHERE v.id = NEW.version_id)) OR (NOT (EXISTS (SELECT 1 FROM projects p WHERE p.id = (SELECT v.project_id FROM project_file_versions v WHERE v.id = NEW.version_id) AND p.encrypted = 1)) AND NEW.sealed_for IS NOT NULL)))
BEGIN SELECT RAISE(ABORT, 'attachment_project_mismatch'); END;

CREATE TRIGGER versions_blob_insert BEFORE INSERT ON project_file_versions
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.encrypted = 1)) IS NOT (substr((SELECT b.sha256 FROM file_blobs b WHERE b.id = NEW.blob_id), 1, 1) = char(1)) AND NEW.blob_id IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'blob_project_mismatch'); END;

CREATE TRIGGER versions_blob_update BEFORE UPDATE OF blob_id, project_id ON project_file_versions
WHEN (EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.encrypted = 1)) IS NOT (substr((SELECT b.sha256 FROM file_blobs b WHERE b.id = NEW.blob_id), 1, 1) = char(1)) AND NEW.blob_id IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'blob_project_mismatch'); END;
