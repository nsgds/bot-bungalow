-- When the owner last saw this chat (the open, visible chat reports it). Never
-- touches updated_at: opening a chat is not interaction.
ALTER TABLE conversations ADD COLUMN seen_at TEXT;
UPDATE conversations SET seen_at = updated_at;   -- nothing reads as unread at the deploy

-- 'auto' on the start row of a turn the scheduler started; NULL = the user's.
ALTER TABLE messages ADD COLUMN origin TEXT;
ALTER TABLE mail_chains ADD COLUMN budget INTEGER NOT NULL DEFAULT 10;   -- set from the limit at creation
ALTER TABLE mail_chains ADD COLUMN used INTEGER NOT NULL DEFAULT 0;      -- automatic turns landed
ALTER TABLE mail_chains ADD COLUMN requests INTEGER NOT NULL DEFAULT 0;  -- model requests (banner cost)
ALTER TABLE mail_chains ADD COLUMN changes INTEGER NOT NULL DEFAULT 0;   -- file changes by its automatic turns
ALTER TABLE mail_chains ADD COLUMN changes_allowed INTEGER NOT NULL DEFAULT 32;  -- the shared allowance; Allow adds
ALTER TABLE mail_chains ADD COLUMN seconds INTEGER NOT NULL DEFAULT 0;   -- model time of its automatic turns (banner)
ALTER TABLE mail_chains ADD COLUMN paused TEXT;          -- NULL | budget | changes | stopped | restart | mode_off
ALTER TABLE mail_chains ADD COLUMN banner_hidden_at TEXT; -- "Leave paused" (cross-device)
ALTER TABLE projects ADD COLUMN auto_paused TEXT;         -- NULL | stopped (the project-wide Stop, stored)
