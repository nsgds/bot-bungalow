-- M0 schema. Later milestones extend via new numbered migrations only.

CREATE TABLE users (
    uid TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    is_seen_admin INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT NOT NULL
);

CREATE TABLE endpoints (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    api_key TEXT,
    output_cap_param TEXT NOT NULL DEFAULT 'max_tokens',
    send_include_usage INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE model_settings (
    id TEXT PRIMARY KEY,
    endpoint_id TEXT NOT NULL REFERENCES endpoints(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    context_length INTEGER NOT NULL,
    vision INTEGER NOT NULL DEFAULT 0,
    max_output_tokens INTEGER NOT NULL DEFAULT 4096,
    extended_max_output_tokens INTEGER NOT NULL DEFAULT 16384,
    display_name TEXT,
    UNIQUE(endpoint_id, model)
);

CREATE TABLE conversations (
    id TEXT PRIMARY KEY,
    user_uid TEXT NOT NULL REFERENCES users(uid),
    endpoint_id TEXT NOT NULL REFERENCES endpoints(id),
    model TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_conversations_user ON conversations(user_uid, updated_at);
CREATE INDEX idx_messages_conversation ON messages(conversation_id, created_at);
