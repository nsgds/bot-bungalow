-- Pictures in tool results: whether the model reads a picture a tool returned
-- (observed by the wizard, never assumed — every row starts without) and what
-- one picture at the page copy size costs it in prompt tokens (NULL until
-- measured; counted as the fixed estimate, never below it).
ALTER TABLE model_settings ADD COLUMN tool_pictures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE model_settings ADD COLUMN picture_tokens INTEGER;

-- Who made an attachment row: NULL for the person's own, 'tool' for a picture
-- a tool showed the model. No CHECK: code validates, as a later widening
-- would mean a rebuild.
ALTER TABLE attachments ADD COLUMN origin TEXT;
