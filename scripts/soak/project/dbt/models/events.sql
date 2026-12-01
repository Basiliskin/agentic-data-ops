select id, customer_id, kind, updated_at
from {{ source('raw_shop', 'events') }}
