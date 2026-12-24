-- Back to schema 31: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 032_plain_project_names.sql
-- Never applied by the app (the runner reads migrations/ only).
-- Refused while any encrypted project has a plain name: without its key the
-- name cannot be sealed again.
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_032 (v INTEGER CHECK (v = 32));
INSERT INTO _not_schema_032 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_032;
CREATE TEMP TABLE _refuse_032 (n INTEGER CHECK (n = 0));
INSERT INTO _refuse_032 SELECT count(*) FROM projects
  WHERE encrypted = 1 AND typeof(name) = 'text' AND name <> '';
DROP TABLE _refuse_032;
CREATE TRIGGER sealed_projects_insert_plain BEFORE INSERT ON projects
WHEN (NEW.encrypted = 1) AND ((typeof(NEW.name) = 'text' AND NEW.name <> ''))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;

CREATE TRIGGER sealed_projects_update_plain BEFORE UPDATE OF name, id, encrypted ON projects
WHEN (NEW.encrypted = 1) AND ((typeof(NEW.name) = 'text' AND NEW.name <> ''))
BEGIN SELECT RAISE(ABORT, 'plaintext_in_encrypted_project'); END;
PRAGMA user_version = 31;
COMMIT;
