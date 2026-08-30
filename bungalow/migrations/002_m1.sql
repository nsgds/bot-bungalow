-- M1: streaming, reasoning, extra-long, drafts. ALTERs only — the DB is user
-- data. NO prompt_tokens (M4), no prompts/user_settings/attachments tables.

-- Server-synced composer draft (NULL = none). The new-chat composer has no
-- conversation row yet and keeps its draft in localStorage instead.
ALTER TABLE conversations ADD COLUMN draft TEXT;

-- Reasoning is stored separately, NEVER concatenated into content, and is
-- stripped when history is resent upstream. The three toggle snapshots record
-- what produced each message; they are display state, not defaults.
ALTER TABLE messages ADD COLUMN reasoning TEXT;
ALTER TABLE messages ADD COLUMN reasoning_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN streamed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN long_response INTEGER NOT NULL DEFAULT 0;

-- Request-body fragments merged in when the Reasoning toggle is ON/OFF.
-- Shipped default '{}' keeps the toggle inert until an admin configures it
-- (strict endpoints reject unrecognized arguments).
ALTER TABLE endpoints ADD COLUMN reasoning_on_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE endpoints ADD COLUMN reasoning_off_json TEXT NOT NULL DEFAULT '{}';

-- Per-model overrides; NULL = inherit the endpoint default.
ALTER TABLE model_settings ADD COLUMN reasoning_on_json TEXT;
ALTER TABLE model_settings ADD COLUMN reasoning_off_json TEXT;
