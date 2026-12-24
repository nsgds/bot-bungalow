-- Project Mode drops its shared instructions and the Bungalow preamble: a
-- project chat's system message is its own prompt, as in Simple Mode, so
-- nothing about it changes between replies. The versioned instructions,
-- the stored preambles and the stamps each reply carried of them go.
DROP TABLE project_instructions;
DROP TABLE system_prefixes;
ALTER TABLE projects DROP COLUMN instructions_version;
ALTER TABLE messages DROP COLUMN instructions_version;
ALTER TABLE messages DROP COLUMN prefix_hash;
