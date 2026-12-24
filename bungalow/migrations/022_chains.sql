-- Everything that follows from one action of the user's: a send that asked or
-- answered, or an inbox Answer. first_words is a sanitized snapshot of that
-- action's text (<= 60 chars), kept if the message is later undone.
CREATE TABLE mail_chains (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL REFERENCES users(uid),
    started_in TEXT,                    -- plain id: the start row of the user's turn
    first_words TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id, owner_uid) REFERENCES projects(id, owner_uid) ON DELETE CASCADE
);
CREATE INDEX idx_chains_owner ON mail_chains(owner_uid);
ALTER TABLE mail ADD COLUMN chain_id TEXT REFERENCES mail_chains(id) ON DELETE SET NULL;
ALTER TABLE messages ADD COLUMN chain_id TEXT;   -- plain id, on start rows of turns in a chain
CREATE INDEX idx_mail_chain ON mail(chain_id) WHERE chain_id IS NOT NULL;

-- Which requests a request was sent while answering: one row per target of
-- the sending turn, written in the step commit that inserts the sub-request.
-- Both sides cascade with the mail rows (a project delete).
CREATE TABLE mail_waits (
    request_id TEXT NOT NULL REFERENCES mail(id) ON DELETE CASCADE,   -- the waiting request (R)
    sub_id TEXT NOT NULL REFERENCES mail(id) ON DELETE CASCADE,       -- a request sent while answering it (S)
    PRIMARY KEY (request_id, sub_id)
);
CREATE INDEX idx_mail_waits_sub ON mail_waits(sub_id);
