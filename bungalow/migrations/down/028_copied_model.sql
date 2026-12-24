-- Back to schema 27: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 028_copied_model.sql
-- Never applied by the app (the runner reads migrations/ only).
-- Copied replies lose the label naming the model that wrote them.
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_028 (v INTEGER CHECK (v = 28));
INSERT INTO _not_schema_028 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_028;
ALTER TABLE messages DROP COLUMN copied_model;
PRAGMA user_version = 27;
COMMIT;
