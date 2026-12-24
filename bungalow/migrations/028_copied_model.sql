-- A fork's copied rows remember the model that wrote them (shown beside a
-- copied reply when it differs from the chat's model). NULL on a person's
-- row and on every row that was not copied.
ALTER TABLE messages ADD COLUMN copied_model TEXT;

-- Forks made before 028: copied_from names the origin row through any chain
-- of forks, and a chat's model never changes in place, so the origin chat's
-- model wrote it. Stays NULL where the origin is gone.
UPDATE messages
SET copied_model = (
    SELECT c.model FROM messages s JOIN conversations c ON c.id = s.conversation_id
    WHERE s.id = messages.copied_from
)
WHERE copied_from IS NOT NULL AND role <> 'user';
