-- Back to schema 28: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 029_encrypted_projects.sql
-- Never applied by the app (the runner reads migrations/ only).
-- Refused while any encrypted project exists: schema 28 cannot read one,
-- and there is no way to decrypt it here. Delete those projects in the app
-- first. (Deleted projects leave ciphertext in free pages; harmless.)
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_029 (v INTEGER CHECK (v = 29));
INSERT INTO _not_schema_029 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_029;
CREATE TEMP TABLE _refuse_029 (n INTEGER CHECK (n = 0));
INSERT INTO _refuse_029 SELECT count(*) FROM projects WHERE encrypted = 1;
DROP TABLE _refuse_029;
DROP TRIGGER projects_encrypted_fixed;
DROP TRIGGER sealed_projects_insert_plain;
DROP TRIGGER sealed_projects_insert_misplaced;
DROP TRIGGER sealed_projects_update_plain;
DROP TRIGGER sealed_projects_update_misplaced;
DROP TRIGGER sealed_conversations_insert_plain;
DROP TRIGGER sealed_conversations_insert_misplaced;
DROP TRIGGER sealed_conversations_update_plain;
DROP TRIGGER sealed_conversations_update_misplaced;
DROP TRIGGER sealed_messages_insert_plain;
DROP TRIGGER sealed_messages_insert_misplaced;
DROP TRIGGER sealed_messages_update_plain;
DROP TRIGGER sealed_messages_update_misplaced;
ALTER TABLE projects DROP COLUMN key_version;
ALTER TABLE projects DROP COLUMN wrapped_key;
ALTER TABLE projects DROP COLUMN kdf;
ALTER TABLE projects DROP COLUMN encrypted;
PRAGMA user_version = 28;
COMMIT;
