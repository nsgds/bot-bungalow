-- An endpoint removed while chats still use it: the row stays so they
-- keep resolving (read-only), with no address or key. NULL = live.
ALTER TABLE endpoints ADD COLUMN removed_at TEXT;

-- 1: the admin left max_output_tokens blank, so it is the computed
-- default for the row's context length, recomputed on every save.
-- No existing row is marked.
ALTER TABLE model_settings ADD COLUMN max_output_is_default INTEGER NOT NULL DEFAULT 0;
