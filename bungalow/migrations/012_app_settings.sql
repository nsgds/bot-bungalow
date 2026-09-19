-- Deployment knobs an admin may change without a redeploy (M8.7): a
-- key/value table. A row overrides the environment's default for that key;
-- no row means the default. Values are stored as text and parsed by
-- bungalow.limits, which also owns the set of keys and their bounds.
CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
