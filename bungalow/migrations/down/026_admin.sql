-- Back to schema 25 without losing rows: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 026_admin.sql
-- Never applied by the app (the runner reads migrations/ only).
-- A removed endpoint no chat uses is deleted; one still used stays, with
-- an empty address, so its chats fail at connect instead of being refused.
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_026 (v INTEGER CHECK (v = 26));
INSERT INTO _not_schema_026 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_026;
DELETE FROM endpoints
 WHERE removed_at IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.endpoint_id = endpoints.id);
ALTER TABLE model_settings DROP COLUMN max_output_is_default;
ALTER TABLE endpoints DROP COLUMN removed_at;
PRAGMA user_version = 25;
COMMIT;
