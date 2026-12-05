-- Checkout: link an order to the idempotency key that created it (so a takeover RESUMES instead of duplicating),
-- store the amount as integer minor units, and record why an order failed.
ALTER TABLE orders ADD COLUMN idempotency_key TEXT UNIQUE;
ALTER TABLE orders ADD COLUMN amount_minor BIGINT NOT NULL DEFAULT 0 CHECK (amount_minor >= 0);
ALTER TABLE orders ADD COLUMN failure_reason TEXT;
