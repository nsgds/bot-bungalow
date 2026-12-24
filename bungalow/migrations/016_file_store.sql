-- The project file store (M9.2a): per-user content blobs, a folder tree of
-- files and folders per project, and immutable file versions. Attachments
-- gain a version reference and may own no bytes of their own (unused until
-- chats read project files). Keyed on uid with no ON DELETE toward users,
-- like every user table.

-- Composite-FK target: children carry their project's owner, and the DB checks it.
CREATE UNIQUE INDEX idx_projects_id_owner ON projects(id, owner_uid);

-- One row per distinct content per user; the id is also the file name on
-- disk. Dedup never crosses users.
CREATE TABLE file_blobs (
    id TEXT PRIMARY KEY,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    created_at TEXT NOT NULL,
    UNIQUE (owner_uid, sha256),
    UNIQUE (owner_uid, id)
);

-- Files and folders share one namespace per folder; parent_id NULL is the
-- project root. name_key is computed in Python (bungalow.filestore.name_key).
CREATE TABLE project_entries (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    parent_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('folder', 'file')),
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, id),
    FOREIGN KEY (project_id, owner_uid) REFERENCES projects(id, owner_uid) ON DELETE CASCADE,
    FOREIGN KEY (project_id, parent_id) REFERENCES project_entries(project_id, id) ON DELETE CASCADE
);
-- NULLs are distinct in UNIQUE, so the root needs the COALESCE.
CREATE UNIQUE INDEX idx_entries_name
    ON project_entries(project_id, COALESCE(parent_id, ''), name_key);
CREATE INDEX idx_entries_parent ON project_entries(project_id, parent_id);
CREATE INDEX idx_entries_owner ON project_entries(owner_uid);

-- Immutable bytes plus derived reader metadata. reader and action are
-- validated in code: widening a CHECK would mean rebuilding a table that
-- attachments reference. entry_id is single-column SET NULL on purpose: a
-- composite SET NULL would null project_id and owner_uid too. hidden_at marks
-- a version the user deleted that an attachment still references.
CREATE TABLE project_file_versions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    entry_id TEXT REFERENCES project_entries(id) ON DELETE SET NULL,
    number INTEGER NOT NULL CHECK (number >= 1),
    blob_id TEXT NOT NULL,
    size INTEGER NOT NULL,
    action TEXT NOT NULL,
    restored_from INTEGER,
    hidden_at TEXT,
    reader TEXT NOT NULL,
    reader_note TEXT,
    reader_rev INTEGER NOT NULL DEFAULT 1,
    format TEXT,
    text_encoding TEXT,
    text_chars INTEGER,
    pdf_pages INTEGER,
    image_width INTEGER,
    image_height INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (owner_uid, id),
    FOREIGN KEY (project_id, owner_uid) REFERENCES projects(id, owner_uid) ON DELETE CASCADE,
    FOREIGN KEY (owner_uid, blob_id) REFERENCES file_blobs(owner_uid, id)
);
CREATE UNIQUE INDEX idx_versions_number ON project_file_versions(entry_id, number);
CREATE INDEX idx_versions_blob ON project_file_versions(owner_uid, blob_id);
CREATE INDEX idx_versions_project ON project_file_versions(project_id, owner_uid);

-- attachments: stored_path becomes nullable and a row owns bytes XOR
-- references a version. Rebuilt as in 011; nothing else references it.
CREATE TABLE attachments_new (
    id TEXT PRIMARY KEY,
    message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    user_uid TEXT NOT NULL REFERENCES users(uid),
    kind TEXT NOT NULL CHECK (kind IN ('image', 'text', 'document')),
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    stored_path TEXT,
    token_estimate INTEGER,
    created_at TEXT NOT NULL,
    source_id TEXT REFERENCES attachments_new(id) ON DELETE SET NULL,
    page INTEGER,
    version_id TEXT,
    CHECK ((stored_path IS NULL) <> (version_id IS NULL)),
    FOREIGN KEY (user_uid, version_id) REFERENCES project_file_versions(owner_uid, id)
);
INSERT INTO attachments_new (id, message_id, user_uid, kind, filename, mime, size,
    stored_path, token_estimate, created_at, source_id, page)
  SELECT id, message_id, user_uid, kind, filename, mime, size, stored_path,
    token_estimate, created_at, source_id, page FROM attachments;
DROP TABLE attachments;
ALTER TABLE attachments_new RENAME TO attachments;
CREATE INDEX idx_attachments_message ON attachments(message_id);
CREATE INDEX idx_attachments_source ON attachments(source_id);
CREATE INDEX idx_attachments_version ON attachments(version_id);
