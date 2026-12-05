# Evidence: pages-deploy-live (horizon 31, phase 4)

- Pages enabled 2026-12-04 with `gh api -X POST repos/basiliskin/agentic-data-ops/pages -f build_type=workflow` (user confirmed).
- `gh api repos/basiliskin/agentic-data-ops/pages`: `build_type: workflow`, `html_url: https://basiliskin.github.io/agentic-data-ops/`.
- First Pages run on main, commit 95f64a9: https://github.com/Basiliskin/agentic-data-ops/actions/runs/47331534395 (build + deploy green).
- Live check: `uv run python scripts/check_live_site.py https://basiliskin.github.io/agentic-data-ops/ --expect-dir _site`, with raw output in `pages-deploy-live.live-check.txt`: 30 sitemap pages + 11 other files, all 200, exit code 0.
- Local negative check: the same script against a local copy served under `/agentic-data-ops/` with `styles.css` removed reported `404 … styles.css` and exited 1.
- Repo homepage: `gh repo view --json homepageUrl` gives `https://basiliskin.github.io/agentic-data-ops/`.
- GoatCounter: the live Site was opened in the user's browser on 2026-12-04; the user confirmed the visit appears in the adops GoatCounter dashboard (counts are private, so the API can't read them).
- `drift-demo.json` is not published: since phase 2 the replay transcript is built into `index.html`, so the live check has no such file to fetch.
