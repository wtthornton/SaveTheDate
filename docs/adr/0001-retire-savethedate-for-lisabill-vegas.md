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

- **2026-09-17.** The old stack went live on `tapphouse.co`.
- **2026-12-01.** TAP-7733 (deploy to the home lab) was canceled as superseded.
- **2026-12-13.** The parent epic TAP-14342 was canceled.
- **2026-12-15.** TAP-14354 was canceled as superseded.
- **2026-12-15.** Bill: "Make sure the old server setup is completely cleaned up and we
  have all documentation based on the correct standard approach."

## Decision

1. Retire SaveTheDate. Do not deploy it, build for it or run its production commands again.
2. Use WebsiteDup's `sites/savethedate-enhanced` for the wedding site, at `https://lisabill.vegas`.
3. Follow WebsiteDup's ADR-TAP-13766, Decision 5. The old `*.tapphouse.co` names
   will 301 to the production host. WebsiteDup never touches SaveTheDate's tunnel.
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
- The backup dumps in `~/srv/savethedate/.backups/`.
- A full capture of the old site (both hosts, 390, 768 and 1440 pixels, DOM, HAR and
  assets). It is in WebsiteDup's backups, capture hash `ce2b65ef`.

**Changed:**

- The README, `docs/RUNBOOK.md` and `.claude/CLAUDE.md` say the project is retired.
  Their old sections are kept and marked historical.

**Shutdown, not done yet:**

- Two standing WebsiteDup steps do the work (TAP-16079). Nothing in this repository runs
  them, and no operator does. Nothing has run yet.
- The redirect (`redirect-tapphouse-wedding`) is a Cloudflare rule only. It deletes no DNS record.
- WebsiteDup's step `retire-tapphouse-stack` stops the old stack on it13. It runs only after
  the four names read live as 301s to `https://lisabill.vegas`, and it checks its
  preconditions before any write, including 0 guests in the old database. Its stages run in
  this order:
  1. SaveTheDate's own `savethedate-backup.service`, then `savethedate-restore-drill.service`;
  2. a copy of the newest dump and its manifest to `~/srv/savethedate-retired/` (mode 700);
  3. the deploy timer disabled, first, since it could otherwise bring the stack back up;
  4. `docker compose -p savethedate-prod stop`, run from `/`, never `down` and never `-v`;
  5. the backup and restore-drill timers disabled;
  6. `cloudflared-tapphouse` disabled last.
- If the step stops before the stack is stopped, the stack is still running and a new request
  is sent. If it stops at the stack stage or later, or its outcome is lost, the rest is
  finished by hand per "Finish by hand" in ADR-TAP-16079 in WebsiteDup.
- The details are in `docs/RUNBOOK.md`, under "Retiring the old stack on it13".

**Rollback:**

- Enable `cloudflared-tapphouse`, start the stack (`docker compose -p savethedate-prod start`
  from `/`, or `scripts/prod.sh up`), then enable the three timers. The new backup and its
  copy stay.
- Delete the four rules in Cloudflare's redirect rules for the `tapphouse.co` zone. The
  CNAMEs were never removed.
- The full steps are in `docs/RUNBOOK.md`.
