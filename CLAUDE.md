# CLAUDE.md

Guidance for AI agents (and new contributors) working in this repo.

## What this is

Membership / speakers / publications / author-list database for the US Muon
Collider Collaboration (Fence-inspired, self-hosted). Design doc: `docs/PLAN.md`;
roles and permissions: `docs/ROLES.md`; every email the system sends:
`docs/NOTIFICATIONS.md` — update both when the rules or the mail change.

- **backend/** — FastAPI + SQLAlchemy 2 + Alembic, PostgreSQL. Routers in
  `app/routers/`, models in `app/models/`, Pydantic schemas in `app/schemas/`,
  CSV/XLSX import + demo-data CLI in `app/cli.py`.
- **frontend/** — React + TypeScript + Mantine 7 + Vite, in `frontend/src/`.
- **docker/**, **scripts/**, `docker-compose.yml` — 5-container deployment
  (db, backend, frontend, caddy, backup).

## Build & test commands

CI (`.github/workflows/ci.yml`) runs two checks on every push; run both before
pushing:

**Backend tests** — need a real PostgreSQL via `TEST_DATABASE_URL`; they skip
silently without it (a "passing" run with everything skipped proves nothing).
**The suite drops all tables in the database it is pointed at — NEVER set
`TEST_DATABASE_URL=$DATABASE_URL`** (the fixture refuses migrated databases,
but don't rely on it). With the compose stack up, use a dedicated test
database on the same server:

```sh
docker compose exec db psql -U usmccdb -c "CREATE DATABASE usmccdb_test"  # once; errors if it exists — fine
docker compose exec backend sh -c 'TEST_DATABASE_URL=$(echo $DATABASE_URL | sed "s|/[^/]*$|/usmccdb_test|") pytest -q'
```

**Frontend typecheck + build** (no separate lint or unit tests):

```sh
cd frontend && npm install --no-audit --no-fund && npm run build
```

### Backend tests without Docker (cloud/sandbox sessions)

In environments with no Docker daemon (e.g. Claude Code on the web), install
deps and boot a throwaway Postgres directly — Postgres 16 server binaries are
preinstalled at `/usr/lib/postgresql/16/bin` but no cluster is running:

```sh
cd backend
pip install -r requirements.txt --ignore-installed PyJWT  # debian PyJWT can't be uninstalled
pip install --force-reinstall cffi                        # system cffi is broken for bcrypt

su postgres -c '/usr/lib/postgresql/16/bin/initdb -D /var/lib/postgresql/testdata -A trust'
su postgres -c '/usr/lib/postgresql/16/bin/pg_ctl -D /var/lib/postgresql/testdata \
  -l /var/lib/postgresql/pg.log -o "-k /var/lib/postgresql -p 5433" start'
su postgres -c '/usr/lib/postgresql/16/bin/createdb -h /var/lib/postgresql -p 5433 testdb'

TEST_DATABASE_URL="postgresql+psycopg://postgres@localhost:5433/testdb" python -m pytest -q
```

Notes: run the server as the `postgres` user with a data dir under
`/var/lib/postgresql` (other paths aren't traversable by that user); the test
fixture creates the `btree_gist` extension and drops/recreates all tables
itself, so the database just has to exist.

## Migrations

- Alembic revisions in `backend/alembic/versions/`, sequential ids (`0001`,
  `0002`, …). Written as raw SQL with `IF [NOT] EXISTS` guards because fresh
  installs get the schema from `metadata.create_all` — a migration must
  tolerate the column/table already existing.
- Every schema change needs **both** the model change and a migration.
- Verify new migrations both ways on a scratch database:
  `DATABASE_URL=... SECRET_KEY=x python -m alembic upgrade head` (and
  `downgrade <prev>`).
- Sequential ids collide when branches are developed in parallel (two PRs
  each adding the same "next" number). **Just before pushing a migration,
  fetch `origin/main` and renumber yours to follow the newest revision on
  main** (file name, `revision`, `Revision ID`, and `down_revision`/`Revises`
  all move together). `tests/test_migrations.py` enforces a single linear
  chain and runs without a database, so a collision fails CI on the PR's
  merge preview instead of breaking deployments.

## Conventions & invariants

- `frontend/src/constants.ts` mirrors backend enums and permission rules
  (career stages, statuses, research areas, voting eligibility). When one side
  changes, update the other.
- Date ranges (affiliations, author periods) are **inclusive on both ends** —
  author-list generation depends on this. An institution move closes the old
  affiliation *on* the move date (the person carries both affiliations on the
  transition day); a same-day move deletes the superseded row (see
  `_close_primary` in `app/routers/people.py`).
- At most one open primary affiliation per person (partial unique index);
  author periods must not overlap (EXCLUDE constraint, needs `btree_gist`).
- Roles: `admin` / `office` / `leadership` / `speakers_committee` / `member`, each
  holding every permission of the ones below it (`ROLE_RANK` in
  `app/models/auth.py`; `has_role` / `can_manage_talks` /
  `can_manage_working_groups` in `app/security.py`). `speakers_committee` (speakers
  committee) edits any talk, event or nomination; `leadership` (Leadership
  Council representatives and deputies) additionally manages working groups,
  their members and coordinator roles, and any publication and author list
  (`can_manage_publications`). Roles are assigned explicitly by an admin
  — a person's leadership positions (`collab_roles`) never grant them; the
  admin alerts panel only *suggests* a change (`_role_suggestions` in
  `app/routers/alerts.py`, issue #167). Every alert's life — first seen,
  resolved when, by whom, how — is kept in `alert_log`
  (`app/services/alert_log.py`, issue #215): endpoints that change a person,
  institution or account `touch` the open alerts about it, and the ones that
  resolve an alert outright `resolve` it. Members may edit only the
  `SELF_EDITABLE` fields on their own profile and set only `SELF_SETTABLE_STATUSES`;
  moderation states (`pending`/`rejected`) are decided by the office — or, for
  pending registrations, by an active `admin_contact` of the person's
  institution. A member-role login whose person is `pending`/`rejected` — or that has no
  person at all — gets **no API access** (`membership_block_reason` in
  `app/security.py`) — ORCID self-registration must not grant member-level
  access before approval; a registration submission emails everyone who can
  approve it. An ORCID sign-in that matches nothing **creates no records**:
  the iD rides in a signed cookie (`read_orcid_registration` in
  `app/security.py`) and `/people/register` creates the person and login
  together, so an abandoned form leaves nothing behind. From that form an
  existing member can instead claim their record: `/auth/orcid/claim` emails
  the record's address a verification link whose token binds the iD to that
  one record (`orcid_claim_verify`). A match the sign-in must not link by
  itself (the record's login carries another iD or a role above member) is
  parked as a person-less login and reported to the office
  (`_park_conflicting_signin`). Because the gate is there, an admin may
  unlink or remove a login's unapproved person whatever its role. A duplicate
  registration is fixed from Admin → Accounts: link the login to the real
  record with `replace_person`, or merge the two logins — the duplicate is
  deleted and the record takes the login's authenticated ORCID iD
  (`_link_person`, `_carry_orcid`, `merge_users` in `app/routers/auth.py`). A person holding
  an active `admin_contact` collab role (Administrative Institutional Contact,
  institution-scoped) may also edit the `ADMIN_CONTACT_EDITABLE` fields of
  people currently at their institution. Voting membership
  requires an active, non-student member currently at a US institution
  (`institutions.is_us`) — enforced server-side everywhere the involved
  fields change. An admin may **view as** any other account
  (`POST /auth/view-as/{id}`, `docs/ROLES.md`): `get_current_user` then
  returns the viewed account, so permission checks see what that holder
  sees, while `actor_of` / `actor_id` (`app/security.py`) give the admin
  behind the session — use them wherever an action is attributed
  (`actor_user_id`, `created_by_user_id`, …), never `user.id`.
- Status and membership changes are recorded append-only in
  `membership_events`; don't mutate history.
- Notification mail is composed in-request by `app/services/notifications.py`
  (audience helpers → `Message`) and queued with `notifications.queue`; every
  send is recorded in `email_log` (Admin → Email). Each kind is catalogued in
  `docs/NOTIFICATIONS.md`. Every UI action that triggers one confirms first
  via `useEmailConfirm` (`frontend/src/emailWarnings.ts`, recipients mirrored
  from the catalogue) — a new notification needs a prompt at its trigger. `ADMIN_EMAIL` is the database-admin listserv;
  `CONTACT_EMAIL` is the address members see.
- API tests live in `backend/tests/test_api.py` and exercise the real HTTP
  API via `TestClient` (module-scoped, tables dropped/recreated per run).
- Commit messages: single imperative summary line, optional body.

## Workflow

- Work on a feature branch, never directly on `main`.
- When a change is complete and both CI checks pass locally, commit, push,
  and **open a PR against `main` automatically** — no need to ask first.
  Reference the issue it addresses (e.g. `Closes #15`) and summarize what
  changed and how it was tested.
