#!/usr/bin/env bash
# One tick of the soak Source writer: inserts new rows into shop.orders and shop.events and
# moves updated_at forward on some existing ids, so incremental Syncs merge by primary key.
# Orders change for customers 1-4 only: shop_sync's Reverse Sync fails its max_change Check when
# more than half of customer_stats would change in one run.
# Always exits 0: a Source that is down (the source-stop Fault) is logged, not fatal to the timer.
set -uo pipefail

SERVER_DIR="${SOAK_SERVER_DIR:-$HOME/soak/server}"
LOG="${SOAK_STATE_DIR:-/var/lib/adops-soak}/writer.log"

SQL=$(cat <<'EOF'
BEGIN;
INSERT INTO orders (id, customer_id, amount, updated_at)
SELECT next_id + n, n % 4 + 1, round((random() * 500 + 5)::numeric, 2), now()
FROM (SELECT coalesce(max(id), 0) AS next_id FROM orders) AS last, generate_series(1, 5) AS n;
UPDATE orders SET amount = amount + 1, updated_at = now()
WHERE id IN (SELECT id FROM orders WHERE customer_id <= 4 ORDER BY random() LIMIT 3);
INSERT INTO events (id, customer_id, kind, updated_at)
SELECT next_id + n, (next_id + n) % 20 + 1, (ARRAY['view', 'cart', 'checkout'])[n % 3 + 1], now()
FROM (SELECT coalesce(max(id), 0) AS next_id FROM events) AS last, generate_series(1, 5) AS n;
UPDATE events SET kind = 'returned', updated_at = now()
WHERE id IN (SELECT id FROM events ORDER BY random() LIMIT 2);
COMMIT;
EOF
)

stamp() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

if output=$(cd "$SERVER_DIR" && docker compose exec -T shop \
    psql -v ON_ERROR_STOP=1 -q -U shop -d shop <<<"$SQL" 2>&1); then
  echo "$(stamp) ok" >>"$LOG"
else
  echo "$(stamp) failed: $(tr '\n' ' ' <<<"$output" | cut -c1-200)" >>"$LOG"
fi
exit 0
