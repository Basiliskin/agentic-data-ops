-- Soak-only Source table. Safe to run again on a database that already has it.
CREATE TABLE IF NOT EXISTS events (
    id integer PRIMARY KEY,
    customer_id integer NOT NULL,
    kind text NOT NULL,
    updated_at timestamptz NOT NULL
);

INSERT INTO events (id, customer_id, kind, updated_at)
SELECT n,
       (n - 1) % 20 + 1,
       (ARRAY['view', 'cart', 'checkout'])[n % 3 + 1],
       TIMESTAMPTZ '2026-03-01 00:00:00+00' + n * INTERVAL '5 minutes'
FROM generate_series(1, 50) AS n
ON CONFLICT (id) DO NOTHING;
