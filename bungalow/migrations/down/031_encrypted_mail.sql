-- Back to schema 30: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 031_encrypted_mail.sql
-- Never applied by the app (the runner reads migrations/ only).
-- Refused while any encrypted project exists (see 029's).
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_031 (v INTEGER CHECK (v = 31));
INSERT INTO _not_schema_031 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_031;
CREATE TEMP TABLE _refuse_031 (n INTEGER CHECK (n = 0));
INSERT INTO _refuse_031 SELECT count(*) FROM projects WHERE encrypted = 1;
DROP TABLE _refuse_031;
DROP TRIGGER sealed_mail_insert_plain;
DROP TRIGGER sealed_mail_insert_misplaced;
DROP TRIGGER sealed_mail_update_plain;
DROP TRIGGER sealed_mail_update_misplaced;
DROP TRIGGER sealed_mail_chains_insert_plain;
DROP TRIGGER sealed_mail_chains_insert_misplaced;
DROP TRIGGER sealed_mail_chains_update_plain;
DROP TRIGGER sealed_mail_chains_update_misplaced;
DROP TRIGGER sealed_mail_copies_insert_plain;
DROP TRIGGER sealed_mail_copies_insert_misplaced;
DROP TRIGGER sealed_mail_copies_update_plain;
DROP TRIGGER sealed_mail_copies_update_misplaced;
PRAGMA user_version = 30;
COMMIT;
