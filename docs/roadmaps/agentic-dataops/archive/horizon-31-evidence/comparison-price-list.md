# comparison-price-list — evidence (2026-12-04)

## Pricing pages read on 2026-12-04 (all HTTP 200)

| Vendor | Page | Published figures used |
|---|---|---|
| Fivetran | https://www.fivetran.com/pricing | Free: 500,000 MAR for connections, 5,000 monthly model runs; Standard/Enterprise/Business Critical: no plan price, no per-MAR rate; model runs $0.00 up to 5,000, $0.01 from 5,001 to 30,000 |
| Fivetran | https://fivetran.com/docs/usage-based-pricing (redirects to /docs/core-concepts/usage-based-pricing) | $5 base charge per connection with 1 to 1M MAR (not on Free) |
| Fivetran | https://www.fivetran.com/legal/service-consumption-table | Rendered as an empty shell; no per-MAR rate, so paid plans are "Quote only" |
| dbt Cloud | https://www.getdbt.com/pricing | Developer free (1 seat, 3,000 models); Starter $100 per user/month (15,000 models); Enterprise custom |
| Dagster+ | https://dagster.io/pricing | Solo $10/month + $0.040/credit + $0.010/min serverless; Starter $100/month + $0.035/credit; Pro contact sales |
| Hightouch | https://hightouch.com/pricing | No public number on any tier; Basic Reverse ETL: up to 2 active syncs |
| Monte Carlo | https://montecarlo.ai/pricing (301 from montecarlodata.com/pricing; by the re-check it landed on montecarlo.ai/request-for-pricing, same content) | "Request pricing"; Start up to 10 users, 24-hour support SLA |
| Airbyte | https://airbyte.com/pricing | Core free to self-host (ELv2); Standard starts at $20/month (5 credits, about 1 GB); Plus starts at $189/month (40 credits) |
| Apache Airflow | https://airflow.apache.org/docs/apache-airflow/stable/license.html | Apache License, Version 2.0 |
| Astronomer | https://www.astronomer.io/pricing/ | Developer deployments from $0.35/hr; Team from $0.42/hr; Business and up: get a quote |

## Checks

- `uv run python scripts/build_site.py` exit 0: 29 Docs Pages, self-test ok, 0 broken links.
- `uv run ruff check scripts/build_site.py` exit 0.
- `grep -c 'as of' _site/llms.txt` = 1.
- Nav: `_site/index.html` has `href="index.html#compare"`, `_site/docs/index.html` has `href="../index.html#compare"`; `id="compare"` exists.
- 375 px (page in a 375 px iframe, headless Chrome): document scrollWidth 375 = viewport 375; the three tables scroll inside their wrappers (907>325, 704>325, 704>325); after scrolling the first wrapper by 400 px the first column sits 1 px from its left edge (sticky).
