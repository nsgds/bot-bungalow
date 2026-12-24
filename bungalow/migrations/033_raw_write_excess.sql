-- M15: what the request that produced an assistant row carried of its
-- reply's ok writes as sent, beyond their stand-ins (estimated tokens).
-- The meter and the send gate take it off that row's prompt_tokens once
-- the reply has ended, since the next request replays those writes as
-- stand-ins. NULL: none, or a row from before this.

ALTER TABLE messages ADD COLUMN raw_write_excess INTEGER;
