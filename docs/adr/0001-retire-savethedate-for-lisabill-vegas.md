# ADR 0001: Retire SaveTheDate. The wedding site is lisabill.vegas

- **Status:** Accepted, 2026-12-15
- **Ticket:** TAP-16080

## Context

SaveTheDate was the wedding site for Lisa & Bill. It ran as a FastAPI and PostgreSQL
app on the home lab machine `it13`, behind its own Cloudflare Tunnel, on
`wedding.tapphouse.co` and `savethedate.tapphouse.co`.

The wedding site is now WebsiteDup's `sites/savethedate-enhanced`. It is live at
`https://lisabill.vegas`. Its `www` host redirects there. RSVP data is in WebsiteDup's
nightly backup.

Two sets of records now describe the same site. This ADR ends the old one.

## Timeline

- **2026-09-17.** The old stack went live on `tapphouse.co`. Its production database was
  emptied on purpose the same day.
- **2026-12-01.** TAP-7733 (deploy to the home lab) was canceled as superseded.
- **2026-12-13.** The parent epic TAP-14342 was canceled.
- **2026-12-15.** TAP-14354 was canceled as superseded.
- **2026-12-15.** Bill: "Make sure the old server setup is completely cleaned up and we
  have all documentation based on the correct standard approach."

## Decision

1. Retire SaveTheDate. Do not deploy it, build for it or run its production commands again.
2. Use WebsiteDup's `sites/savethedate-enhanced` for the wedding site, at `https://lisabill.vegas`.
3. Follow WebsiteDup's ADR-TAP-13766, Decision 5. The old `*.tapphouse.co` names
   301 to the production host. WebsiteDup never touches SaveTheDate's tunnel.
4. The four old names are handed to WebsiteDup's redirect step (TAP-16079):
   `wedding.tapphouse.co`, `savethedate.tapphouse.co`, `dev-wedding.tapphouse.co` and
   `dev-savethedate.tapphouse.co`. They will 301 to `https://lisabill.vegas`.
5. `home.tapphouse.co` is not ours. It is untouched.

## Consequences

**Kept:**

- This repository.
- The Docker images.
- The database volume for the `savethedate-prod` project.
- `~/srv/savethedate`, including `.backups/`.
- The off-machine backup dumps.
- A full capture of the old site (both hosts, 390, 768 and 1440 pixels, DOM, HAR and
  assets). It is in WebsiteDup's backups, capture hash `ce2b65ef`.

**Changed:**

- The README, `docs/RUNBOOK.md` and `.claude/CLAUDE.md` say the project is retired.
  Their old sections are kept and marked historical.

**Operator step, not done yet:**

- Stop the old stack on it13 and disable its timers and tunnel. The commands are in
  `docs/RUNBOOK.md`, under "Retiring the old stack on it13". The operator runs them on
  it13. Nothing in this repository runs them.

**Rollback:**

- Enable the same timers and tunnel, then run `scripts/prod.sh up`.
- In WebsiteDup, delete the four redirect rules and the placeholder records. Then recreate
  the CNAME records.
- The full steps are in `docs/RUNBOOK.md`.
