-- How a reply's answer row ended when that was not a normal stop: 'length'
-- (cut off at the output cap) or 'content_filter'. NULL: it ended 'stop' or
-- 'tool_calls', or was written before this column. Not turn_end, which its
-- readers take to mean "ended with no answer".
ALTER TABLE messages ADD COLUMN finish_reason TEXT;
