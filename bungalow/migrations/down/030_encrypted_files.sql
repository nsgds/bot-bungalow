-- Back to schema 29: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 030_encrypted_files.sql
-- Never applied by the app (the runner reads migrations/ only).
-- Refused while any encrypted project exists (see 029's).
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_030 (v INTEGER CHECK (v = 30));
INSERT INTO _not_schema_030 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_030;
CREATE TEMP TABLE _refuse_030 (n INTEGER CHECK (n = 0));
INSERT INTO _refuse_030 SELECT count(*) FROM projects WHERE encrypted = 1;
DROP TABLE _refuse_030;
DROP TRIGGER sealed_project_entries_insert_plain;
DROP TRIGGER sealed_project_entries_insert_misplaced;
DROP TRIGGER sealed_project_entries_update_plain;
DROP TRIGGER sealed_project_entries_update_misplaced;
DROP TRIGGER sealed_file_proposals_insert_plain;
DROP TRIGGER sealed_file_proposals_insert_misplaced;
DROP TRIGGER sealed_file_proposals_update_plain;
DROP TRIGGER sealed_file_proposals_update_misplaced;
DROP TRIGGER sealed_attachments_insert_plain;
DROP TRIGGER sealed_attachments_insert_misplaced;
DROP TRIGGER sealed_attachments_update_plain;
DROP TRIGGER sealed_attachments_update_misplaced;
DROP TRIGGER attachments_project_insert;
DROP TRIGGER attachments_project_update;
DROP TRIGGER versions_blob_insert;
DROP TRIGGER versions_blob_update;
ALTER TABLE attachments DROP COLUMN sealed_for;
PRAGMA user_version = 29;
COMMIT;
