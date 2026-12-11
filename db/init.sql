CREATE TABLE IF NOT EXISTS inventory (
    sku TEXT PRIMARY KEY,
    stock INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL,
    total_items INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS payments (
    payment_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_payments_order_id ON payments(order_id);

INSERT INTO inventory (sku, stock) VALUES
    ('SKU-1', 1000000),
    ('SKU-2', 1000000),
    ('SKU-3', 1000000),
    ('SKU-4', 1000000),
    ('SKU-5', 1000000)
ON CONFLICT (sku) DO NOTHING;
