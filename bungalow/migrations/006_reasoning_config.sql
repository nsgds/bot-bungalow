-- Per-model reasoning config, the wizard's side table, and the earlier
-- fragment pair retired. Existing rows are MAPPED from their effective M1
-- pair, never reset, and stay enabled. Plain statements only: the runner
-- splits on statement boundaries and executes each inside one transaction.

-- The struct. ADD COLUMN needs a default for NOT NULL, so the defaults are
-- the "Always on" preset — what a bare insert and an omitted struct mean.
ALTER TABLE model_settings ADD COLUMN reasoning_shape TEXT NOT NULL DEFAULT 'none';
ALTER TABLE model_settings ADD COLUMN reasoning_levels TEXT NOT NULL DEFAULT '["on"]';
ALTER TABLE model_settings ADD COLUMN reasoning_default TEXT NOT NULL DEFAULT 'on';
ALTER TABLE model_settings ADD COLUMN reasoning_fragments TEXT NOT NULL DEFAULT '{"on":{}}';
ALTER TABLE model_settings ADD COLUMN resend_reasoning INTEGER NOT NULL DEFAULT 0;

-- The wizard's last run per (endpoint, model) — row-less models included, so
-- no FK to model_settings. proposed NULL = no proposal (a migrated row, or a
-- run that stopped early); the verified badge is derived from it at read
-- time and stored nowhere. Cascades with the endpoint: a run must never
-- block its deletion.
CREATE TABLE wizard_runs (
    endpoint_id TEXT NOT NULL REFERENCES endpoints(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    ran_at TEXT,
    report TEXT NOT NULL,
    proposed TEXT,
    unmeasured TEXT NOT NULL DEFAULT '[]',
    UNIQUE(endpoint_id, model)
);

-- The mapping, computed once per settings row. The effective pair is what
-- resolve_fragments sent: per column the row's own value when not NULL (a
-- '{}' override included), else the endpoint's; anything that is not a JSON
-- object was sent as '{}' and is read as '{}' here — json_valid guards every
-- JSON call, or one bad fragment would abort the migration and block boot.
-- Classification is ordered, first match wins: an enable_thinking key in
-- either fragment (top-level or under chat_template_kwargs) is the Switch
-- preset starting off; else a reasoning_effort key in either is the Dial
-- preset, its default the ON fragment's level when that is one of the
-- preset's, else medium; else Always on.
CREATE TEMP TABLE m35_map AS
WITH raw AS (
    SELECT ms.id AS id, ms.endpoint_id AS endpoint_id, ms.model AS model,
        COALESCE(ms.reasoning_on_json, e.reasoning_on_json) AS on_raw,
        COALESCE(ms.reasoning_off_json, e.reasoning_off_json) AS off_raw,
        CASE WHEN ms.reasoning_on_json IS NULL THEN 'endpoint' ELSE 'model_settings' END
            AS on_source,
        CASE WHEN ms.reasoning_off_json IS NULL THEN 'endpoint' ELSE 'model_settings' END
            AS off_source
    FROM model_settings ms JOIN endpoints e ON e.id = ms.endpoint_id
),
pair AS (
    SELECT id, endpoint_id, model, on_source, off_source,
        CASE WHEN json_valid(on_raw) AND json_type(on_raw) = 'object' THEN on_raw ELSE '{}' END
            AS on_json,
        CASE WHEN json_valid(off_raw) AND json_type(off_raw) = 'object' THEN off_raw ELSE '{}' END
            AS off_json
    FROM raw
),
shaped AS (
    SELECT id, endpoint_id, model, on_source, off_source, on_json, off_json,
        CASE
            WHEN json_type(on_json, '$.chat_template_kwargs.enable_thinking') IS NOT NULL
                OR json_type(on_json, '$.enable_thinking') IS NOT NULL
                OR json_type(off_json, '$.chat_template_kwargs.enable_thinking') IS NOT NULL
                OR json_type(off_json, '$.enable_thinking') IS NOT NULL
            THEN 'switch'
            WHEN json_type(on_json, '$.chat_template_kwargs.reasoning_effort') IS NOT NULL
                OR json_type(on_json, '$.reasoning_effort') IS NOT NULL
                OR json_type(off_json, '$.chat_template_kwargs.reasoning_effort') IS NOT NULL
                OR json_type(off_json, '$.reasoning_effort') IS NOT NULL
            THEN 'dial'
            ELSE 'none'
        END AS shape,
        COALESCE(json_extract(on_json, '$.reasoning_effort'),
                 json_extract(on_json, '$.chat_template_kwargs.reasoning_effort')) AS on_level
    FROM pair
)
SELECT id, endpoint_id, model, on_source, off_source, on_json, off_json, shape,
    CASE shape
        WHEN 'switch' THEN 'switch_enable_thinking'
        WHEN 'dial' THEN 'dial_reasoning_effort'
        ELSE 'always_on'
    END AS preset,
    CASE shape
        WHEN 'switch' THEN '["off", "on"]'
        WHEN 'dial' THEN '["low", "medium", "high"]'
        ELSE '["on"]'
    END AS levels,
    CASE shape
        WHEN 'switch' THEN 'off'
        WHEN 'dial' THEN
            CASE WHEN on_level IN ('low', 'medium', 'high') THEN on_level ELSE 'medium' END
        ELSE 'on'
    END AS dflt,
    CASE shape
        WHEN 'switch' THEN
            '{"off": {"chat_template_kwargs": {"enable_thinking": false}},'
            || ' "on": {"chat_template_kwargs": {"enable_thinking": true}}}'
        WHEN 'dial' THEN
            '{"high": {"reasoning_effort": "high"}, "low": {"reasoning_effort": "low"},'
            || ' "medium": {"reasoning_effort": "medium"}}'
        ELSE '{"on": {}}'
    END AS fragments
FROM shaped;

-- The pre-migration pair survives in SQL (the runner executes .sql only), as
-- a run with no proposal: the badge stays unverified until the wizard runs.
INSERT INTO wizard_runs (endpoint_id, model, ran_at, report, proposed, unmeasured)
SELECT endpoint_id, model, NULL,
    json_object('migrated_from', json_object(
        'on', json(on_json),
        'off', json(off_json),
        'source', json_object('on', on_source, 'off', off_source),
        'mapped_to', preset)),
    NULL, '[]'
FROM m35_map;

UPDATE model_settings
SET reasoning_shape = m.shape,
    reasoning_levels = m.levels,
    reasoning_default = m.dflt,
    reasoning_fragments = m.fragments,
    resend_reasoning = 0
FROM m35_map AS m
WHERE m.id = model_settings.id;

-- composer_prefs, per mapped shape. Anything but a JSON object is unreadable
-- already (the reader yields NULL for it) and goes first, so no JSON call
-- below meets malformed text. A switch row's boolean becomes the level id;
-- every other row — dial, none, and conversations whose settings row is gone
-- — loses the key and resumes at the row's default.
UPDATE conversations SET composer_prefs = NULL
WHERE composer_prefs IS NOT NULL
    AND NOT (json_valid(composer_prefs) AND json_type(composer_prefs) = 'object');

UPDATE conversations SET composer_prefs = json_remove(
    CASE json_type(composer_prefs, '$.reasoning')
        WHEN 'true' THEN json_set(composer_prefs, '$.reasoning_level', 'on')
        WHEN 'false' THEN json_set(composer_prefs, '$.reasoning_level', 'off')
        ELSE composer_prefs
    END, '$.reasoning')
WHERE composer_prefs IS NOT NULL
    AND EXISTS (
        SELECT 1 FROM m35_map m
        WHERE m.endpoint_id = conversations.endpoint_id
            AND m.model = conversations.model
            AND m.shape = 'switch'
    );

UPDATE conversations SET composer_prefs = json_remove(composer_prefs, '$.reasoning')
WHERE composer_prefs IS NOT NULL;

DROP TABLE m35_map;

-- Now the M1 pair goes, both tables, and the user-level reasoning default: a
-- default cannot mean the same thing across shapes.
ALTER TABLE model_settings DROP COLUMN reasoning_on_json;
ALTER TABLE model_settings DROP COLUMN reasoning_off_json;
ALTER TABLE endpoints DROP COLUMN reasoning_on_json;
ALTER TABLE endpoints DROP COLUMN reasoning_off_json;
ALTER TABLE user_settings DROP COLUMN default_reasoning;

-- The resolved level id each message was sent at (every shape); NULL means a
-- pre-M3.5 row, which the client renders from the M1 boolean instead.
ALTER TABLE messages ADD COLUMN reasoning_level TEXT;
