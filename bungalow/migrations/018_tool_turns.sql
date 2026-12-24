-- Tool turns: a turn is the row that starts it (turn_id = its own id) plus
-- every row the generation writes for it — step rows (assistant rows with
-- tool_calls), their tool rows (role 'tool') and the final answer — all
-- carrying the starting row's id, so deleting that row takes the whole turn.
-- No CHECK on role or the new columns: code validates, as a later widening
-- would mean a rebuild. tools_hash/tools_est stamp the tools array an
-- assistant row's request carried (NULL when none was sent).
ALTER TABLE messages ADD COLUMN turn_id TEXT REFERENCES messages(id) ON DELETE CASCADE;
ALTER TABLE messages ADD COLUMN tool_calls TEXT;
ALTER TABLE messages ADD COLUMN tool_call_id TEXT;
ALTER TABLE messages ADD COLUMN tool_name TEXT;
ALTER TABLE messages ADD COLUMN tool_status TEXT;
ALTER TABLE messages ADD COLUMN tool_summary TEXT;
ALTER TABLE messages ADD COLUMN tools_hash TEXT;
ALTER TABLE messages ADD COLUMN tools_est INTEGER;

-- Observed per model by the wizard, never assumed: every row starts without.
ALTER TABLE model_settings ADD COLUMN tools INTEGER NOT NULL DEFAULT 0;

-- Every message delete checks the self-reference.
CREATE INDEX idx_messages_turn ON messages(turn_id);

-- Legacy rows join the turn of the latest user row at or before them (a user
-- row its own); rows before any user row keep NULL. The created_at <= term
-- keeps the lookup a range search on idx_messages_conversation.
UPDATE messages SET turn_id = (
    SELECT u.id FROM messages u
    WHERE u.conversation_id = messages.conversation_id AND u.role = 'user'
      AND u.created_at <= messages.created_at
      AND (u.created_at < messages.created_at
           OR (u.created_at = messages.created_at AND u.rowid <= messages.rowid))
    ORDER BY u.created_at DESC, u.rowid DESC LIMIT 1);
