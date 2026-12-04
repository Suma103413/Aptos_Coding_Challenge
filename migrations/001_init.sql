-- 001_init.sql: full schema. The invariants from the assignment are enforced HERE, by the database,
-- so even a bug in application code cannot oversell or leak stock.

CREATE TABLE nodes (
    node_id   TEXT PRIMARY KEY,
    node_type TEXT NOT NULL CHECK (node_type IN ('warehouse', 'store')),
    lat       DOUBLE PRECISION NOT NULL,
    lng       DOUBLE PRECISION NOT NULL
);

-- One row per (sku, node). This row is the unit of locking: two carts touching different
-- (sku,node) rows never block each other, which is why we need no global lock.
CREATE TABLE inventory (
    sku_id       TEXT NOT NULL,
    node_id      TEXT NOT NULL REFERENCES nodes (node_id),
    initial      INT  NOT NULL CHECK (initial >= 0),
    available    INT  NOT NULL,
    reserved     INT  NOT NULL DEFAULT 0,
    sold         INT  NOT NULL DEFAULT 0,
    safety_stock INT  NOT NULL DEFAULT 0 CHECK (safety_stock >= 0),
    PRIMARY KEY (sku_id, node_id),
    -- Conservation: units are never created or destroyed, only moved between the 3 buckets.
    CONSTRAINT inv_conserved       CHECK (available + reserved + sold = initial),
    CONSTRAINT inv_reserved_nonneg CHECK (reserved >= 0),
    CONSTRAINT inv_sold_nonneg     CHECK (sold >= 0),
    -- Safety floor: online reservation can never push 'available' below safety stock.
    -- LEAST(...) handles a node that starts with less stock than its safety level
    -- (then nothing is sellable online, and available simply stays at initial).
    CONSTRAINT inv_safety_floor    CHECK (available >= LEAST(safety_stock, initial))
);

CREATE TABLE reservations (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    cart_id      TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('ACTIVE', 'CONFIRMED', 'CONSUMED', 'RELEASED', 'EXPIRED')),
    expires_at   TIMESTAMPTZ NOT NULL,
    customer_lat DOUBLE PRECISION,
    customer_lng DOUBLE PRECISION,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- The expiry sweeper only ever looks at ACTIVE holds ordered by expiry.
CREATE INDEX reservations_active_expiry ON reservations (expires_at) WHERE status = 'ACTIVE';

CREATE TABLE reservation_lines (
    reservation_id UUID NOT NULL REFERENCES reservations (id),
    sku_id         TEXT NOT NULL,
    node_id        TEXT NOT NULL,
    qty            INT  NOT NULL CHECK (qty > 0),
    PRIMARY KEY (reservation_id, sku_id, node_id),
    FOREIGN KEY (sku_id, node_id) REFERENCES inventory (sku_id, node_id)
);

CREATE TABLE orders (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    reservation_id  UUID NOT NULL UNIQUE REFERENCES reservations (id),
    status          TEXT NOT NULL CHECK (status IN
                      ('PROCESSING', 'CONFIRMED', 'PAYMENT_DECLINED', 'PAYMENT_UNKNOWN', 'FAILED')),
    payment_key     TEXT NOT NULL UNIQUE,   -- deterministic, so a retried charge can never double charge
    allocation_mode TEXT,                   -- 'exact' or 'greedy_fallback'
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE shipments (
    id          BIGSERIAL PRIMARY KEY,
    order_id    UUID NOT NULL REFERENCES orders (id),
    node_id     TEXT NOT NULL REFERENCES nodes (node_id),
    distance_km DOUBLE PRECISION NOT NULL
);

CREATE TABLE shipment_lines (
    shipment_id BIGINT NOT NULL REFERENCES shipments (id),
    sku_id      TEXT   NOT NULL,
    qty         INT    NOT NULL CHECK (qty > 0),
    PRIMARY KEY (shipment_id, sku_id)
);

-- The checkout saga, persisted. This is what a surviving replica reads after a kill -9.
CREATE TABLE sagas (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    order_id    UUID NOT NULL UNIQUE REFERENCES orders (id),
    state       TEXT NOT NULL CHECK (state IN
                  ('STARTED', 'RESERVATION_CONFIRMED', 'PAYMENT_PENDING', 'PAYMENT_UNKNOWN', 'PAID',
                   'ALLOCATING', 'COMPLETED', 'PAYMENT_DECLINED', 'RELEASING', 'FAILED')),
    lease_owner TEXT,
    lease_until TIMESTAMPTZ,
    attempts    INT NOT NULL DEFAULT 0,
    payload     JSONB NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Recovery worker scans only unfinished sagas.
CREATE INDEX sagas_unfinished ON sagas (lease_until)
    WHERE state NOT IN ('COMPLETED', 'PAYMENT_DECLINED', 'FAILED');

CREATE TABLE payments (
    payment_key  TEXT PRIMARY KEY,
    order_id     UUID NOT NULL REFERENCES orders (id),
    status       TEXT NOT NULL CHECK (status IN ('PENDING', 'CHARGED', 'DECLINED', 'UNKNOWN')),
    provider_ref TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE idempotency_keys (
    key           TEXT PRIMARY KEY,
    endpoint      TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('IN_PROGRESS', 'DONE')),
    response_code INT,
    response_body JSONB,
    lease_until   TIMESTAMPTZ NOT NULL,   -- if the owner crashes, others may take over after this
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Append-only audit trail of every stock change. Each movement must conserve units.
CREATE TABLE stock_movements (
    id             BIGSERIAL PRIMARY KEY,
    sku_id         TEXT NOT NULL,
    node_id        TEXT NOT NULL,
    delta_available INT NOT NULL,
    delta_reserved  INT NOT NULL,
    delta_sold      INT NOT NULL,
    reason         TEXT NOT NULL,
    ref_id         TEXT,
    at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT movement_conserves CHECK (delta_available + delta_reserved + delta_sold = 0)
);
CREATE INDEX stock_movements_sku_node ON stock_movements (sku_id, node_id);
