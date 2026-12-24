-- Attachments made from project files: a row that references a version
-- records the size (max_image_dim) its picture copy was made at, so a copy
-- remade after a restore is the picture the chat was sent. NULL on every
-- other row; validated in code, since widening a CHECK would mean a rebuild.
ALTER TABLE attachments ADD COLUMN copy_dim INTEGER;

-- Deleting messages (a cleanup of many chats) checks every summary seam.
CREATE INDEX idx_conversations_summary_upto ON conversations(summary_upto_message_id);
