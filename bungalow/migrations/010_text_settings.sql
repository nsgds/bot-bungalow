-- The user's body face and text size join the colour scheme on the
-- settings row: ids the client maps onto its own lists (the server keeps
-- the same shape rule as color_scheme; an unknown id falls back
-- client-side). Defaults name the system face and the medium size, so
-- existing rows read as unchanged.
ALTER TABLE user_settings ADD COLUMN font TEXT NOT NULL DEFAULT 'system';
ALTER TABLE user_settings ADD COLUMN text_size TEXT NOT NULL DEFAULT 'm';
