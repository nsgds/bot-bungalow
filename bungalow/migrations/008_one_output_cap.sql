-- ONE output cap. The extended cap only ever set the reply ceiling
-- while the standard cap also set every reservation (send gate, compaction
-- gate, attachment budget); with one value the two agree and the output
-- clamp goes inert for every admitted send. The standard cap was the
-- admin's RESERVATION choice and stays as chosen; the extended cap was
-- ceiling-only, "best-effort", so its 16384 default on a 32k window was
-- never a reservation decision — it joins bounded to a quarter of the
-- window. The result is bounded to half the window (the new PUT rule) and
-- floored at 1 (a hand-edited absurd window). Clamp, never reject: the DB
-- is user data and a migration that refuses to run is worse than a row an
-- admin can re-edit. No 1024 floor here: that is the default for NEW rows,
-- not a reason to raise a small cap an admin set on purpose.
UPDATE model_settings
SET max_output_tokens = MAX(1, MIN(context_length / 2,
                                   MAX(max_output_tokens,
                                       MIN(extended_max_output_tokens, context_length / 4))));
ALTER TABLE model_settings DROP COLUMN extended_max_output_tokens;

-- The "Longer responses" default goes with the toggle. messages.long_response
-- stays: history, still rendered on the messages that carried it, never
-- written again.
ALTER TABLE user_settings DROP COLUMN default_long_response;
