-- Encrypted projects, names in plain text (E4). An encrypted project's name
-- is stored plain so it can show while the project is locked. The
-- *_misplaced triggers stay: a sealed name, still found in a project made
-- before this, must belong to its own project. No row changes; such a name
-- is rewritten plain at the project's next unlock.

DROP TRIGGER sealed_projects_insert_plain;
DROP TRIGGER sealed_projects_update_plain;
