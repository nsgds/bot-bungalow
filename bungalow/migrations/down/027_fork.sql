-- Back to schema 26: run with the app stopped, e.g.
--   sqlite3 bungalow.db < 027_fork.sql
-- Never applied by the app (the runner reads migrations/ only).
-- Forks stay as ordinary chats with their copied rows, but lose the words
-- their copied turns carried from other chats (mail_copies) and with them
-- the rule that keeps their writes as proposals. Delete forks first
-- (SELECT id FROM conversations WHERE forked_from IS NOT NULL) to avoid that.
.bail on
BEGIN IMMEDIATE;
CREATE TEMP TABLE _not_schema_027 (v INTEGER CHECK (v = 27));
INSERT INTO _not_schema_027 SELECT user_version FROM pragma_user_version;
DROP TABLE _not_schema_027;
DROP INDEX idx_mail_copies_message;
DROP TABLE mail_copies;
ALTER TABLE messages DROP COLUMN copied_from;
ALTER TABLE conversations DROP COLUMN fork_note_received;
ALTER TABLE conversations DROP COLUMN fork_note_sent;
ALTER TABLE conversations DROP COLUMN forked_at;
ALTER TABLE conversations DROP COLUMN forked_from_title;
ALTER TABLE conversations DROP COLUMN forked_from_number;
ALTER TABLE conversations DROP COLUMN forked_from;
PRAGMA user_version = 26;
COMMIT;
