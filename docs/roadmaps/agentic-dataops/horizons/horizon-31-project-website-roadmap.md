# Horizon 31 — Project website (adops)

## 🎯 What are we trying to achieve?

Put adops's public website live at https://basiliskin.github.io/agentic-data-ops/: a hand-written landing page with a replay of the real demo stopping bad data, docs pages built from the repo's playbooks, glossary and ADRs, an honest, sourced cost comparison against SaaS tools, and files that AI tools and search engines read. GitHub Actions deploys it on every push, and the round ends by releasing adops 0.8.1 so PyPI links to it. Goal: more `uv tool install adops` installs and more AI/Google recommendations.

## 🧠 Why does this change need to happen?

Today adops has no website. Its only public face is the GitHub README, which still says 'early (0.3)', and PyPI's Homepage link points back at the repo. Search engines and AI assistants have nothing structured to read: no llms.txt, sitemap or structured data. And nothing tells a visitor what adops costs to run compared with Fivetran, dbt Cloud or a DIY stack.

## At a glance

- **Phases:** 5
- **Complexity:** Medium. Mostly new static files, but two steps act on the outside world: switching on GitHub Pages and a PyPI release.
- **Main risk:** vendor prices that are usage-based or quote-only. Every price must link to the vendor's own pricing page with an 'as of' date, never be guessed.
- **Target:** every live page and asset returns 200; zero broken internal links; JSON-LD validates; PyPI 0.8.1 shows the site links.
- **Testing focus:** the build's link and anchor check, leak scanning of site files, honest and sourced claims, live HTTP checks from recorded output.

## Order of work
```
Phase 1 — Add Site Build that renders Docs Pages
        ↓  (the landing page is built by the site build and uses its styles)
Phase 2 — Add Landing Page with Terminal Replay
        ↓  (the comparison is a section of the landing page)
Phase 3 — Add Comparison section with sourced Price List
        ↓  (only a complete site goes public)
Phase 4 — Add Pages Deploy workflow and prove the live Site
        ↓  (PyPI links must point at a live site)
Phase 5 — Release adops 0.8.1 with Site links
```
```mermaid
graph TD
  P0["Add Site Build that renders Docs Pages (site-build-docs-pages)"]
  P1["Add Landing Page with Terminal Replay (landing-page-terminal-replay)"]
  P2["Add Comparison section with sourced Price List (comparison-price-list)"]
  P3["Add Pages Deploy workflow and prove the live Site (pages-deploy-live)"]
  P4["Release adops 0.8.1 with Site links (release-0-8-1-site-links)"]
  P0 --> P1
  P1 --> P2
  P2 --> P3
  P3 --> P4
```

### Phase 1 — Add Site Build that renders Docs Pages

Technical ID: `site-build-docs-pages` · Site Build · infrastructure · medium

**Goal** — Add scripts/build_site.py: one command (`uv run python scripts/build_site.py`) that turns an explicit list of published markdown (the 7 docs/playbooks, GLOSSARY.md, the 20 docs/adr ADRs under 'Why it's built this way') into HTML Docs Pages in the git-ignored _site/ folder, copies site/ static files, writes llms.txt, llms-full.txt, sitemap.xml and robots.txt, and fails if any internal link or anchor in _site/ is broken. The Identifier Guard is widened in the same phase to scan site/ text files.

**Why** — The project already has its documentation as markdown, so the Site should render those files rather than copy them by hand. A single build script with a built-in link check is the foundation the Landing Page, Comparison and Pages Deploy all rely on, and it keeps unpublished files (spec, roadmaps, raw soak evidence) out by construction. The Identifier Guard (pre-commit hook + CI step blocking public IPs, AWS hostnames, 12-digit account ids and .env values) today only scans *.md and docs/**/*.json, so it is widened to site/ before any Site file is committed.

**Changes**
- Change identifier_guard.py in_scope() so it also returns True for paths under site/ with suffix .html, .css, .js, .json, .txt, .xml, .svg (text only; not .png/.ico; not _site/); keep the *.md and docs/**/*.json rules unchanged; add unit tests (site/index.html and site/replay/*.json in scope, site/*.png and _site/ not, a staged site file with a public IPv4 is reported).
- Add markdown-it-py (already in uv.lock through rich) to [dependency-groups].dev with a bounded range and re-lock with `uv lock` in the same commit; never a runtime dependency.
- Add _site/ to .gitignore (build output is never committed and never goes to dist/).
- Write scripts/build_site.py with one SITE_URL constant (https://basiliskin.github.io/agentic-data-ops/) used for canonical links, sitemap and llms.txt, so a custom domain later is a one-line change; all links between pages are relative.
- Read an explicit input list (docs/playbooks/*.md, docs/adr/*.md, GLOSSARY.md), never a glob of docs/; render with markdown-it-py with GFM tables enabled; give headings GitHub-style slug ids (' — ' becomes '--') so existing #anchors keep working.
- Rewrite links: a relative link to a published .md becomes the matching .html keeping its #anchor; a relative link to any unpublished repo file becomes its https://github.com/basiliskin/agentic-data-ops/blob/main/... URL; inline-code paths (e.g. soak-evidence/) stay plain text.
- Wrap each page in site/templates/doc.html (text wordmark 'adops', nav to Home / Docs / Why it's built this way, favicon, GoatCounter script tag) using string.Template.
- Keep a short hand-written site/llms-summary.md (what adops is, who it is for, install command, landing and comparison highlights) and put it at the top of llms.txt and llms-full.txt so AI tools see the landing page and comparison, not only the docs; it is a *.md file, so the Identifier Guard scans it.
- Write _site/docs/index.html listing playbooks, glossary and ADRs; write llms.txt (summary + links), llms-full.txt (concatenated published markdown only), sitemap.xml (every page in _site/) and robots.txt (allow all, sitemap URL).
- Run a link check at the end of every build: every href/src inside _site/ resolves to a file and, for #anchors, to an element id; exit non-zero on any miss.
- Split styles per concern into small source files under site/styles/ (base.css, theme.css with colour variables — dark by default, a prefers-color-scheme: light override — and docs.css with docs-only rules: wide tables scroll horizontally, code blocks). No source file uses @import and none exceeds ~400 lines.
- Add a simple text-wordmark favicon as site/favicon.svg.
- Run `uv run ruff check`, `uv sync --locked`, the identifier guard and the unit tests.
- Concatenate the style files listed in one STYLE_ORDER list in scripts/build_site.py (base.css, theme.css, docs.css) into a single _site/styles.css with no @import; later phases append their own file to that list.
- Read the GoatCounter site code from one constant in the build and put the GoatCounter script tag on every page.
- Add a build self-test (run with --self-test, and in every build) that renders a synthetic markdown string linking to src/adops/__init__.py, docs/roadmaps/x.md and a published playbook with an anchor, and asserts the first two become github.com/Basiliskin/agentic-data-ops/blob/main/ URLs and the third becomes the matching .html#anchor; today's docs contain no links to unpublished files, so this fixture is what proves the rewrite.

**Files / areas**
- `scripts/identifier_guard.py`
- `tests/unit/test_identifier_guard.py`
- `scripts/build_site.py`
- `site/templates/doc.html`
- site/styles/ (base.css, theme.css, docs.css; concatenated by the build)
- `site/favicon.svg`
- `pyproject.toml`
- `uv.lock`
- `.gitignore`
- `site/llms-summary.md`

**How to verify**
- **Only the published markdown reaches _site/** — After `uv run python scripts/build_site.py`, `find _site -name '*.html' | wc -l` equals 7 playbooks + 20 ADRs + 1 glossary + docs/index.html (+ index.html once the landing page exists) and each source file has exactly one HTML page
- **Links and #anchors survive the move to HTML** — The build's own link check prints zero misses and the command exits 0
- **Identifier Guard covers site/ text files** — tests/unit/test_identifier_guard.py has cases: site/index.html and site/replay/x.json in scope; site/assets/x.png and _site/index.html out of scope; docs/x.json and README.md still in scope
- **Build is repeatable and writes valid generated files** — Running the build twice and `diff -r` of the two _site/ copies is empty (no timestamps that change per run except a deliberate build date, if any)

**Done when** — `uv run python scripts/build_site.py` produces _site/ with one HTML Docs Page per playbook, ADR and the glossary plus llms.txt, llms-full.txt, sitemap.xml and robots.txt, and its link check reports zero broken internal links or anchors. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: in_scope() is widened (scope added, nothing disabled or skipped) so site/ text files are checked at pre-commit; this is how the Site complies with the guard. site/llms-summary.md is a *.md file and already in scope.
- g2: the same widened scope runs in CI's Identifier Guard step.
- g3: scripts/build_site.py and the edited guard pass ruff (E,F,W,I,B,UP, line 100).
- g4: scripts/ is outside the coverage source; the guard's unit tests in tests/unit must pass and coverage of adops stays 100%.
- g5: markdown-it-py is added to the dev group and uv.lock regenerated in the same commit so uv sync --locked passes.
- g6: no template under src/adops/templates is touched.
- g10: _site/ is added to .gitignore; soak-evidence/ content is never read by the build.

<details><summary>Reference — full rubric</summary>

**published-set-only** (minScore 8) — The Site Build renders exactly the explicit published set (7 playbooks, 20 ADRs, GLOSSARY.md) and nothing unpublished (spec, roadmaps, soak-evidence, other docs/) appears in _site/ or llms-full.txt. 10 = an automated check proves both directions; 8 = correct set, checked by hand; minScore is acceptable, not perfect.

Pass:
- After `uv run python scripts/build_site.py`, `find _site -name '*.html' | wc -l` equals 7 playbooks + 20 ADRs + 1 glossary + docs/index.html (+ index.html once the landing page exists) and each source file has exactly one HTML page
- `grep -rIl -e 'docs/roadmaps' -e 'soak-evidence' -e 'docs/spec' _site/` finds no rendered content from those files (a GitHub URL or plain inline-code path mentioning them is allowed; their text is not)
- llms-full.txt contains site/llms-summary.md at the top followed only by the published markdown; `grep -c` of a unique sentence from a roadmap file in llms-full.txt is 0
- scripts/build_site.py lists its inputs explicitly (named folders/files), with no recursive glob over docs/
- For a 10: a test or build assertion fails the build if an input outside the allow-list is rendered

Fails if:
- The build globs docs/**/*.md, so docs/roadmaps/agentic-dataops/discoveries.md is published as a Docs Page
- llms-full.txt is built by concatenating every .md under docs/, leaking the spec even though no HTML page is made for it
- A playbook links to soak-evidence/ and the build follows it and copies the raw file into _site/

**link-rewrite-and-anchors** (minScore 8) — Every relative link in the published markdown resolves on the Site: published .md links become .html with their #anchor intact, unpublished targets become github.com/basiliskin/agentic-data-ops/blob/main/... URLs, and heading ids use GitHub-style slugs. 10 = zero broken links with a test covering em-dash headings and unpublished targets; 8 = zero broken links on today's docs.

Pass:
- The build's own link check prints zero misses and the command exits 0
- A heading containing ' — ' (e.g. in an ADR title) gets an id with '--', and an existing in-repo link to that anchor resolves in _site/
- The build self-test with a synthetic link to src/adops/__init__.py and to docs/roadmaps/x.md shows both rewritten to https://github.com/Basiliskin/agentic-data-ops/blob/main/... URLs (self-test output recorded)
- No href in _site/ ends in '.md' (`grep -rEo 'href="[^"]*\.md(#[^"]*)?"' _site/` is empty), except absolute github.com URLs
- Deliberately breaking one link (rename an anchor) makes the build exit non-zero naming the page and target

Fails if:
- Slugs are generated with a plain lower-and-hyphen rule, so '0015 — Breaking changes' becomes '0015-breaking-changes' and README-style links to '#0015--breaking-changes' break silently
- The link check only verifies file existence and ignores #fragments
- Relative links between ADRs (../adr/0004-....md) are rewritten correctly but links from GLOSSARY.md at the repo root resolve to the wrong folder

**guard-widened-to-site** (minScore 8) — scripts/identifier_guard.py in_scope() keeps its existing rules (any *.md, and docs/**/*.json — today lines 54-56) and additionally accepts site/ text files (.html .css .js .json .txt .xml .svg) while excluding binaries and _site/. 10 = unit tests cover each new suffix plus the exclusions plus a staged leak; 8 = the required tests named in the phase pass.

Pass:
- tests/unit/test_identifier_guard.py has cases: site/index.html and site/replay/x.json in scope; site/assets/x.png and _site/index.html out of scope; docs/x.json and README.md still in scope
- A test stages (or scans) a site/ file holding a public IPv4 and the guard reports it with a non-zero exit
- `uv run python scripts/identifier_guard.py` passes over the whole repo after the change (no new hit in existing site/ files)
- The pre-commit hook passes for the phase commit with no --no-verify

Fails if:
- in_scope() checks parts[0] == 'site' but _site/ paths in a local scan are also matched because the test uses startswith('site') on the string
- Adding the site/ branch accidentally returns early and drops the docs/**/*.json rule
- .svg is left out, so the favicon or a future inline diagram is never scanned

**repeatable-build-and-generated-files** (minScore 7) — Running the build twice from a clean or dirty _site/ gives the same output, and sitemap.xml, robots.txt, llms.txt and the single _site/styles.css are well-formed and use SITE_URL. 10 = byte-identical reruns and stale files removed; 8 = correct files, reruns equal apart from ordering-free content.

Pass:
- Running the build twice and `diff -r` of the two _site/ copies is empty (no timestamps that change per run except a deliberate build date, if any)
- A page deleted from the input list no longer exists in _site/ after the next build (the build clears or prunes _site/)
- sitemap.xml parses with `python -c 'import xml.etree.ElementTree as E; E.parse("_site/sitemap.xml")'` and lists every HTML page under https://basiliskin.github.io/agentic-data-ops/
- robots.txt contains 'Sitemap: https://basiliskin.github.io/agentic-data-ops/sitemap.xml'; SITE_URL appears once as a constant in scripts/build_site.py
- _site/styles.css exists, contains no '@import', and HTML pages link only that stylesheet; every page carries the GoatCounter script tag taken from one constant
- `git status --porcelain` shows nothing under _site/ after a build (.gitignore covers it); markdown-it-py is only in [dependency-groups].dev and `uv sync --locked` passes

Fails if:
- The build writes into an existing _site/ without clearing it, so a renamed playbook leaves its old page in the sitemap
- sitemap.xml uses relative URLs or hard-codes a different host than the canonical links
- styles are concatenated but site.css still contains @import lines, so the browser requests base.css and gets a 404

Healer hint: If the link check fails on anchors, the slug function is the culprit: match GitHub's rule (lowercase, drop punctuation except '-', spaces to '-', so ' — ' becomes '--') and rerun before touching individual links.
</details>

### Phase 2 — Add Landing Page with Terminal Replay

Technical ID: `landing-page-terminal-replay` · Landing Page · interface · medium

**Goal** — Write the hand-made site/index.html Landing Page: hero ('the whole data pipeline in one install, self-hosted, with checks that stop bad data'), a copy button for `uv tool install adops`, a ~20 s built-in Terminal Replay of the real demo flow (schema drift caught, run stops, `adops accept-schema` accepts it), 'How it works' with the existing overview diagram, a solo-data-engineer headline section, one card for the team lead and one for the AI-assistant user, and JSON-LD SoftwareApplication data.

**Why** — The landing page is what turns a visitor into an install, and a replay of the real product stopping bad data shows the main claim faster than prose. Recording it once from the real demo keeps the claim honest, and a small built-in player avoids GIFs, external players and third-party CDNs.

**Changes**
- Record the demo once by hand on the user's Mac (free disk checked: 141 GB) following README Quickstart step 4: adops init --demo shop-demo; cp .env.example .env; docker compose up --wait; adops run --all; drop the customers.phone column with docker compose exec shop psql; adops run shop_sync (fails with 'Breaking Change in customers: phone dropped'); adops accept-schema shop_sync customers; adops run shop_sync.
- Store the session as timed text in site/replay/drift-demo.json (list of [seconds, text] events, trimmed to ~20 s), replacing local paths, user names and host names with neutral ones; the widened Identifier Guard scans it on commit.
- Write site/scripts/replay.js (no dependencies): types the recorded events into a <pre> as real selectable text, with replay and pause controls; with prefers-reduced-motion or no JavaScript the <pre> shows the final transcript statically; fixed height so there is no layout shift.
- Add site/styles/replay.css (terminal colours from theme.css variables so it follows light/dark) and site/styles/landing.css (hero, copy button, reader cards); append both to STYLE_ORDER in scripts/build_site.py so they are concatenated into _site/styles.css.
- Write hero, reader-card and 'How it works' copy from README sections ('Why adops', 'Is it a fit?', 'Install', 'Now try it with your assistant', 'How it works') so the Site and README agree; the AI-assistant card claims only what ships: MCP over stdio, .mcp.json for Claude Code, six Skills, Assistant limited to dev and Branch Environments.
- Copy assets/agentic-dataops-platform-overview.png into the site output for 'How it works'; no new diagram.
- Add a <script type="application/ld+json"> SoftwareApplication block (name, description, applicationCategory DeveloperApplication, operatingSystem, offers price 0, license Apache-2.0, url from SITE_URL, softwareVersion) and the GoatCounter script tag; include index.html in sitemap.xml and llms.txt.
- Run the Site Build and its link check; validate the JSON-LD with a structured-data validator and note the result in the phase record.
- Have the Site Build fill softwareVersion in the JSON-LD from src/adops/__init__.py __version__ at build time, so it never goes stale after a release.

**Files / areas**
- `site/index.html`
- `site/replay/drift-demo.json`
- `site/scripts/replay.js`
- `site/styles/landing.css`
- `site/styles/replay.css`
- `site/assets/agentic-dataops-platform-overview.png`
- scripts/build_site.py (append landing.css and replay.css to STYLE_ORDER, fill JSON-LD softwareVersion from __version__, copy the overview PNG, add index.html to sitemap.xml and llms.txt)

**How to verify**
- **Terminal Replay is real text, works without JS and with reduced motion** — `grep -Eo '<(img|video|canvas)[^>]*' _site/index.html` finds no replay media; no <script src> or <link> points to a host other than the Site and GoatCounter
- **Recorded transcript is the real demo flow, redacted** — drift-demo.json parses as a JSON array whose items are [number, string] with non-decreasing times and a last time between 15 and 30 seconds
- **Landing copy claims only what ships** — The AI-assistant card mentions `.mcp.json`, 'six Skills', MCP over stdio, and dev/Branch only; it does not claim prod access, a hosted service, other assistants as tested, or an analytics agent
- **SoftwareApplication JSON-LD is valid and accurate** — Extracting the script block and running `python -m json.tool` on it succeeds; @type is SoftwareApplication, applicationCategory DeveloperApplication, offers.price 0

**Done when** — _site/index.html renders the hero with copyable install command, a working ~20 s Terminal Replay from site/replay/drift-demo.json that follows light/dark and degrades to static text without JavaScript, 'How it works', the solo-engineer section and both reader cards, with JSON-LD that passes a structured-data validator. Every check under *How to verify* passes its bar.

**Depends on** — Add Site Build that renders Docs Pages

**Guards**
- g1: site/index.html, replay.js and the redacted drift-demo.json are scanned by the widened guard at commit; a leaked host name, IP or .env value blocks the commit.
- g2: the same files are scanned in CI.
- g7: the demo is run by hand only for recording; tests/e2e is not changed and the transcript is never regenerated in CI.

<details><summary>Reference — full rubric</summary>

**replay-real-text-no-js** (minScore 8) — The replay renders into a <pre> as selectable text with no GIF, video, canvas or third-party CDN; the HTML served without JavaScript already contains the full final transcript; prefers-reduced-motion shows it statically; the box has a fixed height so nothing shifts. 10 = all four observed in a browser and documented with the exact checks; 8 = all four true on inspection.

Pass:
- `grep -Eo '<(img|video|canvas)[^>]*' _site/index.html` finds no replay media; no <script src> or <link> points to a host other than the Site and GoatCounter
- The static HTML of _site/index.html contains the transcript text 'Breaking Change in customers: phone dropped' and 'adops accept-schema shop_sync customers' inside the replay <pre> (visible with JS disabled)
- site/scripts/replay.js checks matchMedia('(prefers-reduced-motion: reduce)') and in that case leaves the final transcript without animating
- The replay container has a fixed height/min-height in replay.css, and pause and replay controls are <button> elements with accessible labels
- Replay colours come from theme.css variables (no hard-coded hex in replay.css), so it follows light and dark

Fails if:
- replay.js builds the <pre> contents from scratch, so the page with JS off shows an empty black box
- Reduced motion is honoured only by a CSS animation rule, while the JS typing loop still runs
- The pre grows while typing and pushes 'How it works' down (layout shift)

**transcript-faithful-and-redacted** (minScore 8) — site/replay/drift-demo.json is a list of [seconds, text] events from the real demo session that matches README Quickstart step 4 messages, about 20 s long, with local paths, user and host names replaced. 10 = text matches the README output lines exactly and the guard plus a grep for the recorder's username/hostname are clean; 8 = real flow, redacted, ~20 s.

Pass:
- drift-demo.json parses as a JSON array whose items are [number, string] with non-decreasing times and a last time between 15 and 30 seconds
- The event text contains the failing line 'Step sync_shop: Breaking Change in customers: phone dropped' as README.md shows it (README line 172) and the commands `adops run shop_sync` and `adops accept-schema shop_sync customers`
- `grep -E '/Users/|/home/|\.local|@' site/replay/drift-demo.json` finds no local path, user name or host name; `uv run python scripts/identifier_guard.py` passes
- No text in the transcript is invented: every adops output line appears in a real run (the recording notes or captured raw log are kept outside the repo, not in site/)

Fails if:
- The transcript is hand-typed from the README and shows output wording that the current CLI no longer prints
- The shell prompt 'dimitry@MacBook-Pro shop-demo %' is left in every event
- Docker pull progress is kept, making the replay 90 s long

**claims-match-shipped-product** (minScore 8) — Hero, reader cards and 'How it works' state only facts backed by README: the AI-assistant card names MCP over stdio, .mcp.json for Claude Code, six Skills and that the Assistant acts only in dev and Branch Environments (README lines 208-209). 10 = every claim traceable to a README sentence; 8 = no false or future claim.

Pass:
- The AI-assistant card mentions `.mcp.json`, 'six Skills', MCP over stdio, and dev/Branch only; it does not claim prod access, a hosted service, other assistants as tested, or an analytics agent
- The install command shown and copied is exactly `uv tool install adops` and the copy button writes that string (check the button's data attribute or JS)
- No claim of features not in README (e.g. 'hundreds of connectors', 'managed cloud', 'SOC 2') appears in _site/index.html
- The 'How it works' image is assets/agentic-dataops-platform-overview.png served from the Site with meaningful alt text

Fails if:
- The card says 'works with any AI assistant' when only Claude Code's .mcp.json ships
- The hero says 'connect any source' though only the listed Sources exist
- Copy says the Assistant can 'deploy to production'

**json-ld-valid** (minScore 7) — index.html carries one application/ld+json SoftwareApplication block whose fields are true: license Apache-2.0, price 0, url equals SITE_URL, softwareVersion equals src/adops/__init__.py __version__ at build time. 10 = version is filled by the build from __version__ and a validator result is recorded; 8 = valid and accurate by hand.

Pass:
- Extracting the script block and running `python -m json.tool` on it succeeds; @type is SoftwareApplication, applicationCategory DeveloperApplication, offers.price 0
- softwareVersion equals the value in src/adops/__init__.py (currently "0.8.0") and url is https://basiliskin.github.io/agentic-data-ops/
- A structured-data validator run (e.g. validator.schema.org) shows no errors, with its output saved as phase evidence
- index.html appears in sitemap.xml and in llms.txt after the build, and the build link check still exits 0

Fails if:
- softwareVersion is typed by hand as 0.8.0 and goes stale after the 0.8.1 release
- The JSON-LD has a trailing comma and is silently ignored by search engines
- The block claims an aggregateRating that does not exist

Healer hint: If the no-JS check fails, put the full final transcript into the <pre> in the HTML at build time and let replay.js clear and retype it only when motion is allowed.
</details>

### Phase 3 — Add Comparison section with sourced Price List

Technical ID: `comparison-price-list` · Comparison · interface · medium

**Goal** — Add a Comparison section to the Landing Page that sets adops against Fivetran, dbt Cloud, Dagster+, Hightouch, Monte Carlo and a DIY Airbyte + Airflow column, with honest pros and cons (including rows where adops loses), a Price List taken from each vendor's public pricing page with link and 'as of' date ('quote only' where no public number exists), and a worked monthly cost for a small startup that counts the owner's time as stated assumptions.

**Why** — People choosing a data stack compare costs first, and a comparison that hides adops's weaknesses or guesses prices would not be trusted by readers or by AI assistants that quote it. Sourcing every number from a dated public page keeps the section checkable and easy to refresh.

**Changes**
- On execution day, open each vendor's public pricing page by web search/fetch (Fivetran, dbt Cloud, Dagster+, Hightouch, Monte Carlo, Airbyte Cloud/OSS, Astronomer or self-hosted Airflow) and record the plan names and numbers exactly as published; usage-based prices are written as their published unit rate; any price with no public number is written 'quote only'. Never estimate a figure.
- Add a Comparison section to site/index.html: one column per option, rows for what it covers (ingest, transform, orchestration, reverse sync, data checks), hosting, connector count, UI, support and team features, with explicit rows where adops loses (managed hosting and support, connector count, mature observability, polished UI, team-scale features).
- Add a Price List table: every price cell links to the vendor pricing page and the table carries one 'Prices as of YYYY-MM-DD' line.
- Add a worked monthly cost for a small startup: list the stated assumptions (data volume, number of connectors, owner's hourly rate and hours per month) visibly as assumptions, show each option's subscription cost from the Price List plus owner's time, and mark options whose cost is 'quote only'.
- Put comparison-only rules in site/styles/compare.css (sticky first column, horizontal scroll on small screens), appended to STYLE_ORDER in scripts/build_site.py; no other style file grows.
- Add a 'Compare' link in the landing nav and add the comparison's headline findings and price list summary to site/llms-summary.md so llms.txt/llms-full.txt carry it; rerun the build and its link check.

**Files / areas**
- `site/index.html`
- `site/styles/compare.css`
- `site/llms-summary.md`
- scripts/build_site.py (append compare.css to STYLE_ORDER)

**How to verify**
- **Every price is sourced, dated, or 'quote only'** — Every price cell in the Price List contains an <a href> to an https URL on the vendor's own domain (fivetran.com, getdbt.com, dagster.io, hightouch.com, montecarlodata.com, airbyte.com, astronomer.io or similar)
- **Comparison shows where adops loses** — The table has 7 option columns with the names above
- **Worked startup cost states its assumptions** — An 'Assumptions' list on the page gives each input with a number
- **Comparison is usable on small screens and reaches llms.txt** — At a 375 px viewport the table scrolls horizontally inside its wrapper and the page body does not scroll sideways; the first column stays visible

**Done when** — The Comparison section in _site/index.html shows six alternatives plus adops with pros/cons including rows where adops loses, a Price List where every number links to a vendor pricing page under one 'as of' date (or says 'quote only'), and a worked small-startup monthly cost with the owner's time shown as stated assumptions. Every check under *How to verify* passes its bar.

**Depends on** — Add Landing Page with Terminal Replay

**Guards**
- g1: site/index.html and site/llms-summary.md are scanned at commit; no identifiers are added.
- g2: same scan in CI.

<details><summary>Reference — full rubric</summary>

**prices-sourced-never-guessed** (minScore 9) — Every number in the Price List comes from the vendor's public pricing page and is linked to it, one 'Prices as of YYYY-MM-DD' line dates the table, usage-based prices are given as their published unit rate, and an option with no public number says 'quote only'. A guessed or rounded figure fails the dimension outright. 10 = each figure re-checkable against the linked page on the as-of date with the fetched pages noted; 8 = all sourced and linked.

Pass:
- Every price cell in the Price List contains an <a href> to an https URL on the vendor's own domain (fivetran.com, getdbt.com, dagster.io, hightouch.com, montecarlodata.com, airbyte.com, astronomer.io or similar)
- Exactly one 'Prices as of YYYY-MM-DD' line appears, with the execution date
- Opening each linked page shows the same plan name and figure as the cell (spot-check every vendor, not a sample)
- Monte Carlo and any other option with no public number show 'quote only', not an estimate or a range
- No cell uses '~', 'approx.' or 'from about' on a figure that the vendor page does not state that way

Fails if:
- Fivetran's MAR-based pricing is turned into a '$500/month' figure for the example volume and placed in the Price List as if published
- The dbt Cloud price is taken from memory and the link points to the dbt home page, not its pricing page
- A price is copied from a third-party blog comparison instead of the vendor page

**honest-losing-rows** (minScore 8) — The Comparison table has one column per option (adops, Fivetran, dbt Cloud, Dagster+, Hightouch, Monte Carlo, DIY Airbyte + Airflow) and explicit rows where adops is worse: managed hosting/support, connector count, mature observability, polished UI, team-scale features. 10 = each losing row states adops's real limit in concrete words; 8 = all five losing rows present and accurate.

Pass:
- The table has 7 option columns with the names above
- Rows for managed hosting and support, connector count, observability, UI and team features exist, and in each the adops cell states a limit (e.g. self-hosted only, community support, a small list of Sources) rather than a check mark
- adops's own connector count matches the Sources actually shipped (README / ADR-0012, ADR-0017, ADR-0020), not a dlt-wide number
- No cell claims a competitor lacks a feature that its public docs show it has (spot-check one cell per competitor)

Fails if:
- The losing rows exist but every adops cell says 'Yes (self-hosted)', hiding the gap
- adops is credited with 'hundreds of connectors' because dlt has many verified sources
- Monte Carlo is marked 'no data checks' though checks are its core product

**worked-cost-assumptions** (minScore 8) — The small-startup monthly cost lists its assumptions (data volume, connectors, owner hourly rate, hours per month) as visible assumptions, uses only Price List figures for subscriptions, adds the owner's time for every option including adops, and marks 'quote only' options without inventing a number. 10 = arithmetic reproducible from the page alone; 8 = assumptions shown and totals correct.

Pass:
- An 'Assumptions' list on the page gives each input with a number
- Recomputing each total from the stated assumptions and Price List figures gives the shown total (check every column)
- adops's total includes the owner's time and the host cost (e.g. one VM) as stated assumptions, not zero
- Options priced 'quote only' show 'quote only' (or subscription unknown) in the total, not a filler number

Fails if:
- adops is shown as $0/month because the software is free, ignoring the VM and the owner's hours
- The totals use a different Fivetran rate than the Price List row
- The assumptions are in an HTML comment, not visible to readers

**compare-readable-and-in-llms** (minScore 7) — compare.css alone holds the comparison rules (sticky first column, horizontal scroll), the nav has a working 'Compare' link, and site/llms-summary.md carries the headline findings and price summary so llms.txt and llms-full.txt include them. 10 = checked at 375 px width and the llms summary repeats the as-of date; 8 = all present.

Pass:
- At a 375 px viewport the table scrolls horizontally inside its wrapper and the page body does not scroll sideways; the first column stays visible
- The nav 'Compare' href points to an id that exists in _site/index.html and the build link check exits 0
- `grep -c 'as of' _site/llms.txt` is at least 1 and the llms summary names where adops loses, not only where it wins
- Only site/styles/compare.css is added among style files; `git diff --stat` shows no growth in other site/styles files beyond the nav link

Fails if:
- llms-summary.md says 'adops is cheaper than every option' with no as-of date or losing points, so AI tools quote a one-sided claim
- The table overflows the viewport and the whole page scrolls sideways on phones

Healer hint: When a vendor page shows no clear number or blocks fetching, write 'quote only' with the pricing-page link instead of estimating, and re-derive the worked cost from the Price List cells.
</details>

### Phase 4 — Add Pages Deploy workflow and prove the live Site

Technical ID: `pages-deploy-live` · Pages Deploy · cross-cutting · medium

**Goal** — Add .github/workflows/pages.yml that, on every push to main, runs the Site Build (including its link check) and publishes _site/ to GitHub Pages at https://basiliskin.github.io/agentic-data-ops/; enable Pages with source = GitHub Actions, set the GitHub repo homepage field, and prove every page and asset returns HTTP 200 on the live Site.

**Why** — GitHub Pages is not enabled for the repo and no Pages deploy has ever run, so nothing is public until this phase. Building fresh on every push keeps the Site in step with the docs, and checking every live URL proves the deploy works rather than assuming it. It runs after the Comparison only so a half-finished landing page never goes public.

**Changes**
- Write .github/workflows/pages.yml: trigger on push to main (and workflow_dispatch); top-level permissions contents: read; build job checks out, installs uv (same pinned SHAs and uv version as ci.yml), runs `uv sync --locked`, runs the Identifier Guard, runs `uv run python scripts/build_site.py` (fails on broken links), then actions/upload-pages-artifact with path _site; deploy job alone gets pages: write and id-token: write, environment github-pages, and runs actions/deploy-pages. Pin configure-pages, upload-pages-artifact and deploy-pages by full SHA with version comments, looked up at execution.
- Add scripts/check_live_site.py (ruff-clean, standard library only): reads the live sitemap.xml plus every asset referenced by the pages, requests each URL and exits non-zero unless all return 200.
- After confirming with the user (outward-facing, one-time repo setting), enable Pages with source = GitHub Actions via `gh api -X POST repos/basiliskin/agentic-data-ops/pages -f build_type=workflow`.
- Push to main, watch the Pages workflow to success, then run `uv run python scripts/check_live_site.py https://basiliskin.github.io/agentic-data-ops/` and keep its output as the phase evidence.
- Set the repo homepage field with `gh repo edit basiliskin/agentic-data-ops --homepage https://basiliskin.github.io/agentic-data-ops/`.
- Open the live Site once and confirm the visit appears in the GoatCounter dashboard; record it in the phase evidence.

**Files / areas**
- `.github/workflows/pages.yml`
- `scripts/check_live_site.py`

**How to verify**
- **Pages workflow is pinned, least-privilege and gated** — `grep -E 'uses: ' .github/workflows/pages.yml` shows only 40-hex SHAs followed by '# vX' comments
- **Every live page and asset returns HTTP 200, from recorded output** — scripts/check_live_site.py imports only the standard library (urllib, xml, html.parser) and passes `uv run ruff check`
- **Live deploy proven from a green run and reversible** — `gh run list --workflow pages.yml --branch main --limit 1` shows conclusion success for the commit that added the workflow or later

**Done when** — https://basiliskin.github.io/agentic-data-ops/ is live from a green Pages workflow run on main, and scripts/check_live_site.py reports HTTP 200 for every page in sitemap.xml and every asset they reference. A visit to the live Site is counted in GoatCounter. Every check under *How to verify* passes its bar.

**Depends on** — Add Comparison section with sourced Price List

**Guards**
- g1: no *.md touched; the guard's scope covers site/ sources committed before this phase.
- g2: the Pages workflow runs the Identifier Guard before building, so a leak in site/ sources blocks the deploy as well as CI.
- g3: scripts/check_live_site.py passes ruff.
- g5: the workflow installs with uv sync --locked like every CI job.
- g7: ci.yml is not changed; existing e2e jobs keep running on the same push.
- g8: connector jobs unchanged.

**Rollback** — Disable Pages with `gh api -X DELETE repos/basiliskin/agentic-data-ops/pages`, clear the repo homepage field with `gh repo edit --homepage ''`, and delete .github/workflows/pages.yml.

<details><summary>Reference — full rubric</summary>

**workflow-least-privilege-pinned** (minScore 8) — pages.yml runs on push to main and workflow_dispatch, has top-level permissions contents: read, gives pages: write and id-token: write only to the deploy job, pins every action by full commit SHA with a version comment (checkout and setup-uv with the same SHAs and uv version as ci.yml), and runs uv sync --locked, the Identifier Guard and the Site Build before upload. 10 = also a concurrency group so overlapping pushes do not race; 8 = all the rest.

Pass:
- `grep -E 'uses: ' .github/workflows/pages.yml` shows only 40-hex SHAs followed by '# vX' comments
- checkout and setup-uv SHAs and `version: "0.11.32"` match .github/workflows/ci.yml / release.yml
- Top-level `permissions: contents: read`; `pages: write` and `id-token: write` appear only under the deploy job, which uses `environment: github-pages`
- Build job steps in order: uv sync --locked, `uv run python scripts/identifier_guard.py`, `uv run python scripts/build_site.py`, upload-pages-artifact with path _site
- For a 10: a `concurrency:` group (e.g. pages, cancel-in-progress false) is set

Fails if:
- pages: write is set at the top level, so the build job that runs repo code can also deploy
- configure-pages is referenced as @v5 instead of a SHA
- The Identifier Guard step is skipped because it already runs in ci.yml, so a leak in site/ still deploys

**live-check-every-url** (minScore 8) — scripts/check_live_site.py (standard library only) reads the live sitemap.xml, collects every page plus every href/src asset those pages reference on the Site, requests each and exits non-zero on any non-200; its recorded output against the live URL shows all 200. 10 = the script also exits non-zero when the sitemap is empty or lists fewer pages than _site/; 8 = full coverage and green recorded run.

Pass:
- scripts/check_live_site.py imports only the standard library (urllib, xml, html.parser) and passes `uv run ruff check`
- The phase evidence is the raw output of `uv run python scripts/check_live_site.py https://basiliskin.github.io/agentic-data-ops/`, listing each URL with 200 and exit code 0
- The number of page URLs checked equals the number of <loc> entries in the live sitemap.xml and includes /, /docs/, every playbook, every ADR, the glossary, llms.txt, llms-full.txt, robots.txt, styles.css, favicon.svg, the overview PNG, replay.js and drift-demo.json
- Pointing the script at a URL with one missing asset (e.g. a local server with a file removed) makes it exit non-zero

Fails if:
- The script checks only sitemap pages, so a 404 on styles.css or the overview PNG on the project subpath is missed
- Assets referenced as /styles.css resolve to basiliskin.github.io/styles.css (wrong root) and the script follows the redirect and reports success
- The script treats a 301 to a 404 page as success because it does not check the final status

**deploy-proven-and-reversible** (minScore 8) — A green Pages workflow run on main produced the live Site; Pages source is GitHub Actions; the repo homepage field points at the Site; the compensation steps (DELETE pages, clear homepage, delete pages.yml) are valid commands. 10 = evidence includes the run URL, `gh api repos/basiliskin/agentic-data-ops/pages` output and a GoatCounter visit; 8 = run green and homepage set.

Pass:
- `gh run list --workflow pages.yml --branch main --limit 1` shows conclusion success for the commit that added the workflow or later
- `gh api repos/basiliskin/agentic-data-ops/pages --jq .build_type` prints `workflow` and `.html_url` is the Site URL
- `gh repo view basiliskin/agentic-data-ops --json homepageUrl` prints https://basiliskin.github.io/agentic-data-ops/
- A second push to main (any docs change) triggers a new Pages run that also succeeds, showing the deploy is repeatable
- The existing ci.yml jobs on the same push still run and pass (ci.yml unchanged in `git diff`)

Fails if:
- Pages is enabled with source = branch gh-pages, so the workflow's deploy step fails with 'Pages site not configured for Actions'
- The first deploy works but the second fails because the artifact name collides
- The homepage field is set to the GitHub repo URL instead of the Site

Healer hint: If assets 404 on the live Site but not locally, an absolute '/...' path ignores the /agentic-data-ops/ subpath: make every href/src relative in the build and templates, rebuild, push, and rerun check_live_site.py.
</details>

### Phase 5 — Release adops 0.8.1 with Site links

Technical ID: `release-0-8-1-site-links` · Release · cross-cutting · small

**Goal** — Point the package metadata and README at the live Site and release adops 0.8.1 so its PyPI page shows Homepage and Documentation links to the Site.

**Why** — PyPI only shows project links from released package metadata, so the Site stays invisible to people who find adops on PyPI until a new release ships. The README status lines are also out of date ('early (0.3)'), and the README is the PyPI description, so they are fixed in the same release.

**Changes**
- In pyproject.toml [project.urls], set Homepage to https://basiliskin.github.io/agentic-data-ops/ and add Documentation pointing at https://basiliskin.github.io/agentic-data-ops/docs/; keep Source and Issues; run `uv lock` if needed so `uv sync --locked` passes.
- In README.md replace 'Status: early (0.3).' and 'Starting your own Project from scratch is still thin' with a current status line for 0.8.x and a link to the Site; change nothing else in the README.
- Bump __version__ in src/adops/__init__.py to 0.8.1 and commit straight on main like earlier releases (commit message ends with the Co-Authored-By line).
- Wait for CI on main to be green (if only the known flaky Postgres e2e backfill-kill test fails, rerun it once and record it), then tag v0.8.1 and push the tag so release.yml checks tag == __version__ and publishes via trusted publishing.
- Confirm https://pypi.org/project/adops/0.8.1/ shows Homepage and Documentation links to the Site and that both links return 200.

**Files / areas**
- `pyproject.toml`
- `README.md`
- `src/adops/__init__.py`

**How to verify**
- **Package metadata points at the Site** — pyproject.toml line with `Homepage =` (today line 49, pointing at github.com) now holds the Site URL, and a `Documentation =` line holds the /docs/ URL
- **README status is current and links the Site** — `grep -n 'early (0.3)\|still thin' README.md` prints nothing
- **0.8.1 is on PyPI and its Site links return 200** — src/adops/__init__.py reads `__version__ = "0.8.1"` and `git tag --points-at` on that commit shows v0.8.1

**Done when** — adops 0.8.1 is published on PyPI and its project page shows Homepage and Documentation links that open the live Site. Every check under *How to verify* passes its bar.

**Depends on** — Add Pages Deploy workflow and prove the live Site

**Guards**
- g1: README.md is scanned at commit; the new status text adds no identifiers.
- g2: README.md is scanned in CI.
- g4: only __version__ changes in src/adops; existing unit tests stay at 100% coverage.
- g5: pyproject.toml and uv.lock stay in sync; uv sync --locked passes.
- g9: tag v0.8.1 equals __version__ 0.8.1, so release.yml publishes it.
- g7: the tag is pushed only after the full CI matrix on main is green.

**Rollback** — PyPI releases cannot be replaced: if 0.8.1 is broken, yank it on PyPI and ship 0.8.2; the README and pyproject edits are reverted by a normal commit.

<details><summary>Reference — full rubric</summary>

**metadata-urls-correct** (minScore 8) — pyproject.toml [project.urls] has Homepage = https://basiliskin.github.io/agentic-data-ops/ and Documentation = https://basiliskin.github.io/agentic-data-ops/docs/, keeps Source and Issues, and the built wheel's METADATA carries them. 10 = METADATA checked from `uv build` output; 8 = pyproject correct and uv sync --locked passes.

Pass:
- pyproject.toml line with `Homepage =` (today line 49, pointing at github.com) now holds the Site URL, and a `Documentation =` line holds the /docs/ URL
- Source and Issues lines are unchanged
- `uv build --wheel` then `unzip -p dist/adops-0.8.1-*.whl '*/METADATA' | grep Project-URL` shows Homepage, Documentation, Source and Issues
- `uv sync --locked` passes

Fails if:
- The Documentation URL is https://basiliskin.github.io/agentic-data-ops/docs (no trailing slash), which GitHub Pages redirects; acceptable only if the redirect lands on 200, otherwise it fails
- Homepage is changed but the old GitHub URL is dropped entirely, so PyPI loses the Source link

**readme-status-current** (minScore 8) — README.md's status block no longer says 'Status: early (0.3).' or 'Starting your own Project from scratch is still thin' (today lines 21 and 23); it gives a 0.8.x status and a link to the Site, and nothing else in README changes. 10 = the status sentence is accurate to what 0.8.x ships (plain scaffold and adops upgrade exist); 8 = stale lines gone, link present.

Pass:
- `grep -n 'early (0.3)\|still thin' README.md` prints nothing
- The status block links https://basiliskin.github.io/agentic-data-ops/
- `git diff README.md` for the release commit touches only the status block lines
- The PyPI 0.8.1 description shows the new status line

Fails if:
- The status line is updated but the anchor link '(see [below](#start-your-own-project))' is kept pointing at a sentence that now reads oddly
- Unrelated README sections are reworded in the same commit

**release-published-and-links-live** (minScore 8) — __version__ is "0.8.1", tag v0.8.1 is pushed only after CI on that commit is green, release.yml's tag check (it compares v$version with $GITHUB_REF_NAME) passes and publishes, and the PyPI page's Homepage and Documentation links return 200. 10 = recorded output of each step including the CI run, the release run and curl status codes; 8 = release live and links checked.

Pass:
- src/adops/__init__.py reads `__version__ = "0.8.1"` and `git tag --points-at` on that commit shows v0.8.1
- `gh run list --branch main --limit 3` shows the ci workflow green for the release commit before the tag's release run started (a single rerun of the known flaky Postgres backfill-kill test is recorded if used)
- `gh run list --workflow release.yml --limit 1` shows success
- Recorded output of `curl -s https://pypi.org/pypi/adops/0.8.1/json | python -c 'import json,sys;print(json.load(sys.stdin)["info"]["project_urls"])'` shows Homepage and Documentation with the Site URLs
- Recorded `curl -s -o /dev/null -w '%{http_code}' -L` on both URLs prints 200

Fails if:
- The tag is pushed while the e2e matrix is still running, and a later red job is found after 0.8.1 is already on PyPI
- PyPI shows the links but the Documentation URL 404s because the docs index is at /docs/index.html only and the trailing-slash form was not deployed
- The version is bumped in __init__.py but the tag is v0.8.1-rc, so release.yml's check fails

Healer hint: If release.yml fails the tag check, the tag and __version__ differ: fix the version in a new commit and push a new tag (never re-tag a version already on PyPI; yank and ship 0.8.2 if a bad 0.8.1 was published).
</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: markdown-to-HTML library | present but only indirectly: markdown-it-py 4.3.0 (+mdurl, pygments) is in uv.lock via rich; not declared in pyproject. | uv.lock | Add markdown-it-py to [dependency-groups].dev with a bounded range and re-lock in the same commit (g5); never a runtime dependency. |
| needs: dev dependency group | present: dev = pytest, pytest-cov, ruff (bounded ranges). | pyproject.toml | Build-only packages go here; re-lock. |
| conflict: links to unpublished files | No markdown link in playbooks/ADRs/GLOSSARY points at spec, roadmaps or soak-evidence; references are inline-code paths (ADR 0001 names the spec; promotion.md:509, back-up-and-restore-a-server.md:226, run-a-trial-server-on-aws.md x5 name soak-evidence/). No images. |  | Rewriter maps any relative link outside the published set to a github.com blob URL; inline-code paths stay text; soak-evidence cannot be linked. |
| needs: relative links between published files | present: playbooks link each other via relative .md links with #anchors (e.g. promotion.md#step-6--turn-on-prod-in-adopsyaml); external links to docs.github.com and one Actions run URL. | docs/playbooks/promotion.md | Build rewrites x.md -> x.html keeping anchors; heading ids use GitHub-style slugs (double hyphen for ' — '); link checker tests page and anchor. |
| guard g1/g2: identifier_guard scope | in_scope() matches only *.md and docs/**/*.json; a site/ folder of .html/.txt/.xml/.js/.json files is not scanned. | scripts/identifier_guard.py | Widen in_scope to site/** (small tested change, ruff passes) or run the guard over the built output in the deploy job; the recorded transcript must be scanned. |
| guard g3: ruff over scripts/ | ruff lints scripts/; coverage measures only the adops package. |  | scripts/build_site.py must pass ruff (E,F,W,I,B,UP, line 100); no coverage needed. |
| needs: action pinning style | present: ci.yml/release.yml pin full SHAs with version comments (checkout v7.0.1, setup-uv v10.3.3, uv 0.11.32); top-level permissions contents: read; release raises one job to id-token: write. | .github/workflows/ci.yml | Pages workflow pins configure-pages, upload-pages-artifact, deploy-pages by looked-up SHA; deploy job alone gets pages: write + id-token: write, environment github-pages. |
| needs: GitHub Pages enabled | missing: no gh-pages branch, no Pages config, no CNAME; workflows are only ci.yml and release.yml. |  | Enable Pages with source = GitHub Actions (gh api or user, outward-facing: confirm first). .nojekyll not needed with artifact deploy. |
| needs: release mechanics for 0.8.1 | present: version only in src/adops/__init__.py (0.8.0); release.yml on v* tag checks tag == __version__, uv build + uv publish trusted publishing; latest tag v0.8.0. | .github/workflows/release.yml | Bump __version__, commit on main, tag v0.8.1, push; nothing else carries the version. |
| conflict: no CHANGELOG | missing: no CHANGELOG file. |  | No changelog phase; tag message / GitHub release notes suffice. |
| needs: pyproject URLs | present, incomplete: Homepage = GitHub repo, Source, Issues; no Documentation. | pyproject.toml | Homepage -> site URL, add Documentation -> docs pages; keep Source/Issues; confirm uv sync --locked. |
| needs: running the demo drift flow for the recording | present, needs Docker: adops init --demo shop-demo; cp .env.example .env; docker compose up --wait; adops run --all; ALTER TABLE customers drop column via docker compose exec shop psql; adops run shop_sync fails 'Breaking Change in customers: phone dropped'; adops accept-schema shop_sync customers; adops run shop_sync. README Quickstart step 4 has the exact output. | README.md | Record once by hand on Docker/OrbStack (check free disk first) following README step 4; store transcript as static data, redacted and guard-scanned; never regenerated in CI. |
| needs: existing assets | present: assets/agentic-dataops-platform-overview.png only; no favicon/logo. | assets/agentic-dataops-platform-overview.png | Copy PNG into site for 'How it works'; favicon and wordmark are new. |
| needs: landing copy source | present: README H1 tagline, 'Why adops' (l25), 'Is it a fit?' (l56), 'Install' (l74), Quickstart step 4 (l152), 'Now try it with your assistant' (l206), 'Going further' (l295), 'How it works' (l304). | README.md | Pull hero, reader-card and 'How it works' text from these so site and README agree. |
| conflict: README status text | Lines 21-23: 'Status: early (0.3).' and 'Starting your own Project from scratch is still thin'; package is 0.8.0. | README.md | Rewrite the status block and add a site link; README is scanned by g1/g2. |
| needs: soak-tested playbooks keep their results | present: recorded-trial sections in back-up-and-restore-a-server.md (158, 202), promotion.md (491, a ~4 KB wide table row), run-stage-and-prod-on-a-mac.md:312, run-production-on-one-vm.md:160, try-the-assistant.md:175; commit SHAs and EC2 instance types, no IPs. | docs/playbooks/promotion.md | Renderer needs GFM tables; CSS lets wide tables scroll; render as-is. |
| needs: docs inputs | present: 7 playbooks, 20 ADRs (0001-0020), GLOSSARY.md; docs/ also holds the spec and roadmaps/. |  | Build takes an explicit input list (playbooks/*.md, adr/*.md, GLOSSARY.md), never a glob of docs/. |
| conflict: sdist/wheel contents | sdist includes only src/adops, tests, README, LICENSE, GLOSSARY, pyproject, uv.lock; wheel only src/adops. | pyproject.toml | site/ and scripts/build_site.py are not shipped; no packaging change. |
| conflict: stray dist/ folder | dist/ holds old wheels; ci.yml builds into dist/. |  | Site output goes to _site/ (git-ignored), not dist/. |

## Repo guards this plan works under

| Id | Enforces | When | Where | Phases |
|---|---|---|---|---|
| g1 | Blocks a commit whose staged *.md files or docs/**/*.json files contain a public IPv4, EC2/AWS private/compute hostname, a 12-digit number (AWS account id, except Canonical AMI owners) or any non-trivial (>=8 chars, non-numeric) value from a git-ignored .env file. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) -> scripts/identifier_guard.py | 1, 2, 3, 4, 5 |
| g2 | Fails CI when any tracked *.md or docs/**/*.json file contains a public IPv4, AWS hostname or 12-digit account-id-like number. | on pull request and push to main | .github/workflows/ci.yml (job unit, step Identifier Guard) | 1, 2, 3, 4, 5 |
| g3 | ruff check over the whole repo (incl. scripts/) with rules E,F,W,I,B,UP, line-length 100, target py312 must pass. | on pull request and push to main | .github/workflows/ci.yml (unit: Lint) + pyproject [tool.ruff] | 1, 4 |
| g4 | tests/unit must pass with 100% line+branch coverage of the adops package (source=adops; scripts/ not measured); needs a Postgres service via ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject [tool.coverage] | 1, 5 |
| g5 | uv.lock must be in sync with pyproject.toml (uv sync --locked fails otherwise). | on pull request and push to main | .github/workflows/ci.yml (every job: Install from lockfile) | 1, 4, 5 |
| g6 | The built wheel must contain every listed demo/plain/server/github template file. | on pull request and push to main | .github/workflows/ci.yml (unit: Project templates ship in the wheel) | 1 |
| g7 | Docker e2e of the demo Project (sync + Server on DuckDB; Server on Postgres) must pass within timeout-minutes 20 per job. | on pull request and push to main | .github/workflows/ci.yml (e2e matrix, 2 jobs) | 2, 4, 5 |
| g8 | Connector Test Suite must pass on MySQL 8.4, MariaDB 11.4 and SQL Server 2022 services (15 min timeout). | on pull request and push to main | .github/workflows/ci.yml (connector-mysql matrix, connector-mssql) | 4 |
| g9 | Tag must equal v<__version__ in src/adops/__init__.py>; then builds and publishes to PyPI via trusted publishing (environment pypi) — pyproject URL changes reach PyPI only through a release. | push of tag v* | .github/workflows/release.yml | 5 |
| g10 | soak-evidence/, .env, dist/, .coverage, htmlcov/ are never committed (comment: raw soak output may hold hostnames, IPs or .env values). | on git add | .gitignore | 1 |

## Out of Scope
- Custom domain and DNS.
- MkDocs or any docs framework (user rejected).
- Publishing roadmaps, spec, horizon files or raw soak-evidence/.
- Translations.
- Blog, changelog page, newsletter, forum.
- Auto-generated CLI or Python API reference.
- New product features, connectors, hosted adops.
- Fixing the flaky Postgres e2e backfill-kill blocker (unless it blocks the release run).
- Paid ads, launch posts, Product Hunt/HN.
- Rewriting playbooks, ADRs or glossary content (only README status lines and build-time link rewriting).
- A manual light/dark toggle button: the task asks only to follow the visitor's setting with dark as default (YAGNI gate 1).
- Running the Identifier Guard over built _site/ output as a separate check: all _site content comes from site/ sources and *.md files that the widened guard already scans (YAGNI gate 4).
- Regenerating the Terminal Replay transcript in CI: recorded once by hand and stored as static data.
- Checking external links (vendor pricing pages, docs.github.com) in CI: vendor sites change and block bots; the Price List 'as of' date carries freshness instead.
- A social-preview (Open Graph) image, site search, versioned docs and an auto-generated CLI/API reference: not asked for in this horizon.
- Scheduled refresh of the Price List: researched once with an 'as of' date.

## Required Materials

| Name | Kind | Why | How |
|---|---|---|---|
| GoatCounter site code | credential | Add Site Build that renders Docs Pages | user creates a free GoatCounter account |
| Docker/OrbStack session for the demo recording | tool | Add Landing Page with Terminal Replay | user's Mac; 141 GB free |
| Vendor public pricing pages | document | Add Comparison section with sourced Price List | web search/fetch on execution day |
| User confirmation to enable GitHub Pages and set repo homepage | knowledge | Add Pages Deploy workflow and prove the live Site | asked at execution |

## Success Criteria
- Done when ALL of these hold: (1) A push to main runs a GitHub Actions Pages workflow, with actions pinned by SHA like ci.yml. It builds the site from its own folder and publishes it at https://basiliskin.github.io/agentic-data-ops/. Every page and asset returns 200 and the built site has no broken internal links. (2) The landing page is hand-written HTML. It has a hero that says the whole data pipeline comes in one install, self-hosted, with checks that stop bad data, plus a copyable `uv tool install adops` command. The hero holds a built-in, roughly 20 s terminal replay recorded from the real demo: schema drift caught, run stops, accepted with one command. It replays as real, selectable text and uses no GIF, no third-party CDN and no external player. Below that: the overview diagram under 'How it works', a headline section for the solo data engineer, and one card each for the team lead and the AI-assistant user. (3) A comparison section covers Fivetran, dbt Cloud, Dagster+, Hightouch, Monte Carlo and a DIY open-source column (Airbyte + Airflow). It lists pros and cons for each, including rows where adops loses. It includes a worked monthly cost for a small startup that counts the owner's time. Every vendor price links to the vendor's public pricing page and carries an 'as of' date. Prices with no public number say 'quote only'. No figure is guessed. (4) A build script in scripts/ (outside coverage, passes ruff) turns the 7 docs/playbooks, GLOSSARY.md and the docs/adr ADRs into HTML pages. The ADRs go under 'Why it's built this way'. The three soak-tested playbooks keep their hand-checked results. Links to unpublished files (spec, roadmaps) would be rewritten to the file on GitHub (none exist today; a build self-test proves the rewrite); inline-code paths such as soak-evidence/ stay as text. No roadmap, spec or soak-evidence content is published. (5) The site ships llms.txt, llms-full.txt, sitemap.xml and robots.txt, plus JSON-LD SoftwareApplication data that passes a structured-data validator. (6) The site follows the visitor's light or dark setting, falls back to dark when none is set, and the terminal replay follows the theme too. It has a text wordmark and a favicon, is in English only, and counts visits with GoatCounter. (7) README no longer says 'early (0.3)' or 'starting your own Project is still thin'. pyproject [project.urls] has Homepage and Documentation pointing at the site. The GitHub repo homepage field is set to the site URL. (8) adops 0.8.1 is released: __version__ is 0.8.1, tag v0.8.1 is pushed, release.yml publishes it, and the PyPI page shows the Homepage and Documentation links. (9) All existing gates stay green: Identifier Guard, ruff, unit at 100% coverage, uv sync --locked, wheel templates, the e2e matrix and the connector jobs.
- Add Site Build that renders Docs Pages: `uv run python scripts/build_site.py` produces _site/ with one HTML Docs Page per playbook, ADR and the glossary plus llms.txt, llms-full.txt, sitemap.xml and robots.txt, and its link check reports zero broken internal links or anchors.
- Add Landing Page with Terminal Replay: _site/index.html renders the hero with copyable install command, a working ~20 s Terminal Replay from site/replay/drift-demo.json that follows light/dark and degrades to static text without JavaScript, 'How it works', the solo-engineer section and both reader cards, with JSON-LD that passes a structured-data validator.
- Add Comparison section with sourced Price List: The Comparison section in _site/index.html shows six alternatives plus adops with pros/cons including rows where adops loses, a Price List where every number links to a vendor pricing page under one 'as of' date (or says 'quote only'), and a worked small-startup monthly cost with the owner's time shown as stated assumptions.
- Add Pages Deploy workflow and prove the live Site: https://basiliskin.github.io/agentic-data-ops/ is live from a green Pages workflow run on main, and scripts/check_live_site.py reports HTTP 200 for every page in sitemap.xml and every asset they reference. A visit to the live Site is counted in GoatCounter.
- Release adops 0.8.1 with Site links: adops 0.8.1 is published on PyPI and its project page shows Homepage and Documentation links that open the live Site.

## Alignment Preview

Accepted on the first preview. Three concerns were raised and their fixes adopted: llms files include a hand-written site/llms-summary.md; the GoatCounter code comes from the user and the deploy step checks that a visit is counted; style source files are concatenated into one served stylesheet. Before decomposition, the leak-scanner widening was folded into the site build (6 → 5 phases).

## Quality Gate

Full path, one iteration. Critic: 0 blockers, 2 majors (phase-blast-radius 6: build_site.py missing from phases 2–3 filesAffected; testable-rubrics 6: @import contradiction and an unverifiable link-rewrite criterion) and 9 passing dimensions. The two majors were healed by applying the critic's fixProposals directly (a STYLE_ORDER list later phases extend, a build self-test fixture). This was done without a separate healer call. Minor fixes applied: duplicate deferred entries removed, a rationale added for the deploy-after-comparison ordering, a material re-kinded. No verification call. No accepted debt. Verdict: passed.

## Cost

Agent calls: 7 (memory brief, analysis, discovery, decomposition, preview concerns, rubrics, critic) against a stated budget of 9–11; no stage overran. Stage 3.5 was skipped (nothing was size-cut) and the healer call was replaced by direct application of the critic's fixes.

## Full analysis

**Domain shape:** technical — Static marketing/docs site, build script, Pages deploy workflow and release metadata — publishing machinery with no DataOps rules modeled.

| Term | Meaning |
|---|---|
| Site | The public static website at basiliskin.github.io/agentic-data-ops, built from its own folder in the repo. |
| Landing Page | The hand-written HTML home page with the hero, the Terminal Replay, 'How it works', the reader cards and the Comparison. |
| Docs Pages | HTML pages the Site Build generates from docs/playbooks, GLOSSARY.md and docs/adr ('Why it's built this way'). |
| Site Build | The small script in scripts/ that turns published markdown into Docs Pages, rewrites links to unpublished files to GitHub, and writes llms.txt, llms-full.txt, sitemap.xml and robots.txt. |
| Terminal Replay | The built-in ~20 s player that replays a recorded real demo session as selectable text following light or dark. |
| Comparison | The section setting adops against Fivetran, dbt Cloud, Dagster+, Hightouch, Monte Carlo and DIY Airbyte + Airflow, with pros/cons and a startup Cost Example. |
| Price List | Vendor prices from each vendor's public pricing page, each with a source link and 'as of' date; 'quote only' where no public number exists. |
| Pages Deploy | The GitHub Actions workflow that builds the Site and publishes it to GitHub Pages on every push to main. |

**Assumptions**
- confirmed: the three playbooks with hand-checked 24-hour soak results (promotion, back-up-and-restore-a-server, run-a-trial-server-on-aws) are published WITH those reviewed results; raw soak-evidence/ stays private (git-ignored).
- confirmed: this horizon ends by releasing adops 0.8.1 so PyPI shows the Homepage/Documentation links (release = tag v0.8.1 matching src/adops/__init__.py, publishes via .github/workflows/release.yml).
- confirmed: the hero terminal animation is a small built-in player that replays a recorded terminal session as real text (no GIF, no third-party service/CDN), following light/dark.
- The site source lives in its own top-level folder (e.g. site/). Generated output goes to a git-ignored build folder and is never committed. The Pages workflow builds it fresh on each push.
- The docs build script is plain Python in scripts/. It runs with the project's uv environment and uses a markdown library added as a dev-only dependency, or one already in uv.lock. It is not part of the adops package, so it is outside the 100% coverage gate, like scripts/soak and identifier_guard.py. It must still pass ruff.
- GitHub Pages for basiliskin/agentic-data-ops must be switched to 'GitHub Actions' as its source, and the repo homepage field must be set. Both are one-time repo settings, done with gh or by the user, and are not part of the code.
- The terminal recording is captured from a real run of the demo's drift scenario: the same flow tests/e2e/test_demo_sync.py scripts at line 156 (drift, stop, accept-schema). It is stored as a small timed-text file in the site folder. Local paths and user names are replaced with neutral ones.
- GoatCounter is the one third-party script on the site and is allowed. It is cookie-free, so no cookie banner is needed. The 'no third-party CDN' rule applies to the terminal player and the page's own assets.
- The owner's-time line in the cost example uses a stated hourly rate and stated hours per month, shown as the reader's own inputs or assumptions, not presented as fact.
- The release commit for 0.8.1 goes straight on main, as earlier releases did.
- assets/agentic-dataops-platform-overview.png is used as-is for 'How it works'. It is copied into the site output, with no new diagram drawn.
- confirmed: links in ADRs/playbooks to unpublished files (spec, roadmaps) are rewritten to the file on GitHub.
- confirmed: site source in site/, build output in git-ignored _site/.
- confirmed: build script in scripts/, outside the 100% coverage gate, ruff-clean.
- confirmed: the user creates a GoatCounter account and supplies the site code.
- confirmed: owner's time in the cost example is shown as stated inputs (hourly rate x hours).
- confirmed: the 0.8.1 release commit goes straight on main.
- confirmed: the existing overview PNG is reused; no new diagram.
- confirmed: llms files include a hand-written site/llms-summary.md; styles are split sources concatenated into one served stylesheet; deploy phase checks a GoatCounter visit.

**Risks**
- Vendor pricing pages are often usage-based (Fivetran MAR, Hightouch, Dagster+ credits), quote-only (Monte Carlo) or change often. If a number cannot be found on a public page, it must be marked 'quote only' or a usage-based range with its link and 'as of' date.
- The comparison could read as biased if adops's weaknesses are thin. It needs real rows where adops loses: managed hosting and support, connector count, mature observability, polished UI, team-scale features.
- Identifier Guard (g1/g2) scans *.md and docs/**/*.json only; site HTML and the terminal recording are not scanned, so they need their own clean check.
- ADRs 0001, 0014, 0015, 0019 and some playbooks link to the spec, horizons or soak-evidence; soak-evidence/ links cannot go to GitHub (git-ignored) and must be dropped or reworded.
- Hero and AI-assistant card must match what ships: MCP over stdio only, .mcp.json for Claude Code, six Skills, Assistant limited to dev and Branch Environments.
- The 0.8.1 release is blocked if CI on main is red; a flaky Postgres e2e backfill-kill test is an open blocker.
- PyPI shows project URLs only from released metadata; a tag not matching __version__ fails release.yml.
- GitHub Pages serves under /agentic-data-ops/; absolute links, sitemap, canonical and JSON-LD url must include that prefix and be easy to switch for a custom domain later.
- The terminal replay must work with prefers-reduced-motion and with no JavaScript, without layout shift.
- llms-full.txt can grow large; keep it to published content and generate it in the same build as the HTML pages.
