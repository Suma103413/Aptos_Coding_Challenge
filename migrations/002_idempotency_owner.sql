-- Fencing token: which request currently OWNS an in-progress idempotency key.
-- A takeover changes the owner; the old owner's final write then matches 0 rows and its whole
-- transaction (including any stock it held) rolls back. See D-017.
ALTER TABLE idempotency_keys ADD COLUMN owner TEXT NOT NULL DEFAULT '';
