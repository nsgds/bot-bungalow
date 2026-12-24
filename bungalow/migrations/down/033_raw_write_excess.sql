-- Back to schema 32: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 033_raw_write_excess.sql
-- Never applied by the app (the runner reads migrations/ only).
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_033 (v INTEGER CHECK (v = 33));
INSERT INTO _not_schema_033 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_033;
ALTER TABLE messages DROP COLUMN raw_write_excess;
PRAGMA user_version = 32;
COMMIT;
