# DZ07-R1 — evidence for correction plan steps 1–6

Date: 2026-11-29

## Step 1 — deployment readiness and rollback

- Worker writes a heartbeat to the project SQLite database every five seconds on a separate thread, including during long ASR/LLM work.
- Deployment records the heartbeat before restarting the new worker and requires a strictly newer value, no older than 15 seconds.
- Nginx has a loopback-only HTTPS `/__deploy_ready` route through the app. The release check confirms that route returns 200 and the public UI still presents the configured Basic Auth challenge.
- Release rollback still restores the prior app symlink, service state and Nginx configuration. `bash -n` passed for `remote-deploy.sh`.
- Not run: actual VPS deploy, TLS probe, rollback exercise or first-install simulation. No production files were changed.

## Step 2 — Media API compatibility

- The deploy gate checks Media readiness and uses unauthenticated, side-effect-free method probes. It requires POST job creation, GET status, GET segments, DELETE by job ID, and DELETE by idempotency key; an old Media service missing the by-key route is rejected before app services stop.
- Live preview check passed against `dz07-minutes-media-service-1`. The probes received expected method/auth responses and created no Media jobs.
- Unit coverage also confirms an incompatible legacy route set fails the gate.

## Step 3 — backup retention and restore

- Backup pruning removes only correctly named timestamped backups older than seven days and runs after a successful backup. There is no periodic timer; retention is enforced on deployment/restore runs.
- Restore takes the same nonblocking deploy lock and requires both app units to report exactly `inactive`. It snapshots current DB and DOCX first.
- Restore retains current paid authorization and attempt rows, unresolved charges, Yandex dedupe ledger, scanner configuration, and cloud imports paired with their recording/job rows. It reapplies deletion tombstones and cleanup outbox entries.
- Restore excludes media from backup, retains current upload/range fragments only for restored IDs, marks interrupted local/media-dependent jobs failed, and removes current-only recording directories.
- SQLite/DOCX/recording data is staged before activation. Runtime ownership/modes are preserved. A DB-swap failure restores prior directories; a second failure preserves the recovery tree and reports its path.
- Unit tests cover expired-backup pruning, tombstone preservation, current budget/cloud ledgers, both cloud-import timelines, incomplete local uploads, service-user access, clean rollback, and double-failure recovery.

## Step 4 — local acceptance regression

- Docker regression suite: **76 passed** (`scripts/test.ps1`), including the symlink-safety case in Linux.
- Ruff safety checks passed for `src`, `tests`, and deployment helpers. Python AST checks and Bash syntax checks passed.
- App/media images built. Current preview returned app `/readyz` 200, UI `/` 200, Media `/ready` 200; worker heartbeat was fresh. No UI/business/API behavior was changed by this plan.

## Step 5 — real integrations

- Current preview Media API contract was tested with no credentials and no side effects.
- Earlier R1 evidence remains the basis for the paid KodikRouter/ASR and read-only Yandex checks; no paid requests were made during this correction cycle.
- Not run: public-link import, a new full production-sized media pipeline, GitHub CI/CD, or VPS external-service checks.

## Step 6 — review and release candidate

- Independent Reviewer and Quality Manager reviewed the changed paths and follow-up fixes. Both reported no remaining blockers in their final review.
- Final local commit and its exact-SHA package verification are recorded in `DZ07-R1_TASK_STATE.md` after the package is built.
- Not run: GitHub publication/CI, production deployment, live rollback or post-deployment verification. These remain OWNER-authorized follow-on actions for the exact candidate SHA.
