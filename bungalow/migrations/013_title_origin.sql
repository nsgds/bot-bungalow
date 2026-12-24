-- Whether a title was typed (at creation or by a rename) or set from the
-- first message. Only an automatic title is replaced by the first send and
-- reset when Undo empties the conversation.
ALTER TABLE conversations ADD COLUMN title_origin TEXT NOT NULL DEFAULT 'auto'
    CHECK (title_origin IN ('auto', 'user'));

-- Existing rows: a title that is neither the placeholder nor what the first
-- send produced was renamed. The first send titled from the message text, or
-- for an attachment-only message from its first attachment's filename (one
-- whose attachment rows are gone cannot be compared and stays automatic).
UPDATE conversations SET title_origin = 'user'
WHERE title <> 'New conversation'
  AND COALESCE(
        (SELECT CASE WHEN m.content <> '' THEN substr(m.content, 1, 60)
                     ELSE COALESCE(
                            (SELECT substr(a.filename, 1, 60) FROM attachments a
                              WHERE a.message_id = m.id AND a.source_id IS NULL
                              ORDER BY a.created_at, a.rowid LIMIT 1),
                            conversations.title) END
           FROM messages m
          WHERE m.conversation_id = conversations.id AND m.role = 'user'
          ORDER BY m.created_at, m.rowid
          LIMIT 1),
        '') <> conversations.title;
