# Evidence — Landing Page with Terminal Replay (horizon 31)

Checked 2026-12-04 against `_site/` built by `uv run python scripts/build_site.py`.

## Recording

- Recorded on macOS with adops 0.8.0 from this repo (`uv run --project <repo> adops`) and Docker
  29.8.2, following README Quickstart step 4: `adops init --demo shop-demo`, `cp .env.example .env`,
  `docker compose up --wait`, `adops run --all`, add then drop `customers.phone`, `adops run shop_sync`
  (exit 1), `adops accept-schema shop_sync customers`, `adops run shop_sync` (exit 0).
- The raw session (per-command stdout, stderr, exit code, duration) was kept outside the repo.
  The failing run writes its Breaking Change line and the final "Pipeline ... failed" line to
  stderr; a second run under a pseudo-terminal confirmed the order a user sees, which is the order in
  `site/replay/drift-demo.json`.
- Trimmed to 28 events ending at 18.5 s. Every line is real output except the elision line `  ...`,
  which stands for omitted `check ...: pass` lines (the README uses the same convention). The add
  column step and its passing run are left out.

## Browser checks (headless Chrome)

| Check | Result |
|---|---|
| Replay at 3 s / 11 s / 30 s of virtual time | 10 / 19 / 28 lines; Pause disabled at the end |
| Pause at 3 s, wait 5 s | still 10 lines; label and aria-label switch to Resume |
| Resume, then Replay at 35 s | continues to 28 lines; Replay restarts from line 1 |
| `--force-prefers-reduced-motion` | all 28 lines at once, controls stay hidden |
| Page with its scripts removed (what a no-JS browser gets) | full transcript in the `<pre>`; controls and Copy button invisible but keep their space |
| Replay screen height | fixed 384 px (24rem); content scrolls inside it |
| Light and dark (`preferredColorScheme`) | colours follow theme.css in both |

## Structured data

The JSON-LD block from `_site/index.html` was posted to `https://validator.schema.org/validate`:

```text
validator.schema.org: objects 1 errors 0 warnings 0
```

The first run warned that `codeRepository` is not a SoftwareApplication field. It is now in `sameAs`.

## Guards

- `uv run python scripts/identifier_guard.py --staged`, run against a throwaway index with `site/`
  staged: exit 0 on all 12 site files.
- No local path, user name or host name of the recording machine in `site/` or `_site/`.
