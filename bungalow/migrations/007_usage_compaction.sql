-- Usage capture and compaction. ADD COLUMN only, no data rewrite — the DB
-- is user data. Every column is NULL on existing rows.

-- The engine's own count of the prompt that produced this reply
-- (usage.prompt_tokens). NULL on every pre-M4 row and whenever usage never
-- arrived; the detail's context.source tells the meter which.
ALTER TABLE messages ADD COLUMN prompt_tokens INTEGER;

-- Compaction: the summary text, the last message it covers (the payload sent
-- upstream omits everything up to and including it), and when it was written.
-- SET NULL, not CASCADE: a summary whose seam message is gone can no longer be
-- placed, so it stops applying — the conversation row itself must survive.
ALTER TABLE conversations ADD COLUMN summary TEXT;
ALTER TABLE conversations ADD COLUMN summary_upto_message_id TEXT
    REFERENCES messages(id) ON DELETE SET NULL;
ALTER TABLE conversations ADD COLUMN summary_created_at TEXT;
