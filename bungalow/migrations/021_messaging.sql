-- Mail between the chats of one project (M12). Kinds, states and holds are
-- validated in code (no CHECK: a new value must not need a rebuild). Sender
-- and recipient are SET NULL so a piece survives either side's delete with its
-- number and title snapshots (labels render from the snapshots, never a join,
-- so a rename never changes bytes already sent). sender_turn_id and
-- sender_message_id are plain ids: the rollback reads them while the turn's
-- rows are deleted.
CREATE TABLE mail (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    number INTEGER NOT NULL,            -- per project, never reused (requests show as R<number>)
    kind TEXT NOT NULL,                 -- note | request | answer | notice
    state TEXT NOT NULL,                -- pending | queued | delivered | read | answered | dismissed | withdrawn
    hold TEXT,                          -- NULL, 'returned' or 'failed:<code>': why no automatic start
    reason TEXT,                        -- last outcome code (withdrawn/failed/asker_deleted …), metadata only
    sender_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,     -- NULL: the app (notices)
    sender_number INTEGER,
    sender_title TEXT,                  -- sanitized snapshot, <= 60 chars
    recipient_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    recipient_number INTEGER NOT NULL,
    recipient_title TEXT NOT NULL,      -- sanitized snapshot
    sender_turn_id TEXT,                -- plain id: the turn whose landing released it (withdrawal key)
    sender_message_id TEXT,             -- plain id: the step row whose call sent it
    call_id TEXT,                       -- that call's id (the fold chip's link)
    request_id TEXT REFERENCES mail(id) ON DELETE SET NULL,   -- answer/notice: the request it closes
    request_number INTEGER,             -- snapshot of that request's number (label bytes never join)
    text TEXT NOT NULL,                 -- <= 64,000 characters (Python len)
    asked INTEGER,                      -- 1: sent with wants_reply=true before answers existed (shown, never answerable)
    delivered_in_message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,           -- the call's time (pending)
    queued_at TEXT,                     -- became deliverable (the sender's landing)
    delivered_at TEXT,                  -- claimed into a turn (display only; no rule compares times)
    read_at TEXT,                       -- the carrying turn landed
    closed_at TEXT,                     -- answered / dismissed / withdrawn
    UNIQUE (project_id, number),
    FOREIGN KEY (project_id, owner_uid) REFERENCES projects(id, owner_uid) ON DELETE CASCADE
);
CREATE INDEX idx_mail_recipient ON mail(recipient_id, state) WHERE recipient_id IS NOT NULL;
CREATE INDEX idx_mail_sender ON mail(sender_id, state) WHERE sender_id IS NOT NULL;
CREATE INDEX idx_mail_sender_turn ON mail(owner_uid, sender_turn_id) WHERE sender_turn_id IS NOT NULL;
CREATE INDEX idx_mail_delivered_in ON mail(delivered_in_message_id)
    WHERE delivered_in_message_id IS NOT NULL;
CREATE INDEX idx_mail_request ON mail(request_id) WHERE request_id IS NOT NULL;
CREATE INDEX idx_mail_project ON mail(project_id, state, queued_at);
CREATE INDEX idx_mail_owner ON mail(owner_uid);

-- Mail numbers, handed out in the insert's transaction like chat numbers.
ALTER TABLE projects ADD COLUMN next_mail_number INTEGER NOT NULL DEFAULT 1;
