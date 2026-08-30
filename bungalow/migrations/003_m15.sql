-- M1.5: per-conversation composer prefs. ALTER only — the DB is user data.

-- JSON {reasoning, streaming, long_response}, saved alongside the draft via
-- the same debounced PUT and restored on open. NULL = never saved (the
-- new-chat composer seeds from the client's localStorage instead).
ALTER TABLE conversations ADD COLUMN composer_prefs TEXT;
