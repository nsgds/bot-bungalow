-- The context probe's result persists, like the wizard's report — a
-- run outlives the page that started it, so its result must be readable
-- after navigation. Its own table rather than columns on wizard_runs, whose
-- report is NOT NULL and whose row need not exist for a model that was only
-- probed. One row per (endpoint, model); a re-run replaces it; deleting the
-- endpoint cascades. Nothing here touches model_settings: the admin still
-- applies the measured number by hand.
CREATE TABLE context_probes (
    endpoint_id TEXT NOT NULL REFERENCES endpoints(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    ran_at TEXT NOT NULL,
    result TEXT NOT NULL,
    UNIQUE(endpoint_id, model)
);
