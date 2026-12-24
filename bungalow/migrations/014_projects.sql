-- Project Mode, part one: projects, their versioned instructions, chats in a
-- project, and the stamps each reply carries of the system prefix it ran
-- under. New tables and ALTERs only.

-- One owner, keyed on uid with no ON DELETE like every user table.
-- next_chat_number hands out each chat's number (bumped in the chat insert's
-- transaction, never reused); instructions_version is the current version
-- (0 = never saved, which reads as no instructions).
CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    name TEXT NOT NULL,
    next_chat_number INTEGER NOT NULL DEFAULT 1,
    instructions_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_projects_owner ON projects(owner_uid, updated_at);

-- Every saved version, append-only: replies are stamped with the version
-- they ran under. restored_from names the version a Restore copied.
CREATE TABLE project_instructions (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    restored_from INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, version)
);

-- A project chat: fixed at creation, deleted with its project (its messages
-- cascade on). NULL for a Simple chat.
ALTER TABLE conversations ADD COLUMN project_id TEXT REFERENCES projects(id) ON DELETE CASCADE;
ALTER TABLE conversations ADD COLUMN project_number INTEGER;
CREATE UNIQUE INDEX idx_conversations_project_number
    ON conversations(project_id, project_number);
CREATE INDEX idx_conversations_project ON conversations(project_id, updated_at);

-- Each distinct rendering of the fixed part of a project chat's system
-- message (the preamble and the layer headings), stored once so a reply's
-- stamp can show what it was told.
CREATE TABLE system_prefixes (
    hash TEXT PRIMARY KEY,
    preamble_version INTEGER NOT NULL,
    preamble TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- The stamps of a project chat's reply: the instructions version and the
-- prefix hash it was sent with. NULL on user rows and Simple chats.
ALTER TABLE messages ADD COLUMN instructions_version INTEGER;
ALTER TABLE messages ADD COLUMN prefix_hash TEXT;
