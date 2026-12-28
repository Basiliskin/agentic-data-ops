# Next-horizon brief — after horizon 62 (count Source rows only when needed)

Written 2026-12-28 by horizon 62's PLAN run. Nothing was cut from horizon 62. A scope hint, not a phase list.

- A short release horizon can follow horizon 62. It replaces the "not published yet" wording in README.md ("Upgrading from 0.17.0") and docs/playbooks/upgrade-a-server.md, and "the release after 0.17.0" in ADR-0018 and GLOSSARY.md.
- The upgrade note must keep the backfill change: a small backfill on a big unapproved table can newly stop outside stage and prod.
