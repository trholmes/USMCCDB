# USMCC Collaboration Database

[![CI](https://github.com/trholmes/USMCCDB/actions/workflows/ci.yml/badge.svg)](https://github.com/trholmes/USMCCDB/actions/workflows/ci.yml)

The membership, speakers, and publications database of the
[US Muon Collider Collaboration](https://muoncollider.us) — inspired by the
[Glance/Fence](https://readthedocs.web.cern.ch/display/FP/Fence+Project) systems
used by the LHC experiments, built as a self-hosted open-source stack:
**FastAPI + PostgreSQL + React (Mantine)**, deployed with a single
`docker compose` (Podman works too), HTTPS via Caddy, nightly backups, and
ORCID sign-in.

| | |
|---|---|
| ![Login](docs/screenshots/login.png) | ![Directory](docs/screenshots/directory.png) |
| ![Talks](docs/screenshots/talks.png) | ![Stats](docs/screenshots/stats.png) |
| ![Institution](docs/screenshots/institution.png) | ![Publication with author list](docs/screenshots/publication.png) |

*(Screenshots show the bundled fictional demo dataset — `seed-demo`.)*

## What it does

- **Membership** — people, institutions, dated affiliations, voting-member flag,
  career stage, working groups, leadership roles, member photos, and an
  register → approve workflow with a full audit trail. The directory exports
  its (filtered) email addresses (admins only) as a single string, listserv ADD
  lines, or CSV.
- **Speakers bureau** — conferences, talk records (plenary/parallel/poster/
  seminar/outreach, invited vs. contributed) with links to the talk page,
  slides, and recording, member nominations, office assignment, and
  fair-share statistics per person and institution. A public talks page
  (`/public/talks`, no sign-in) lists assigned and given talks by conference,
  naming speakers only with their public-listing consent.
- **Publications** — paper/proceedings/note/white-paper registry any member
  can add to (the creator becomes the paper's contact), with a status workflow
  (in progress → collaboration review → submitted → published). Contacts
  attach the people involved from the directory — singly or as whole
  institutions/working groups — each with a note on their contribution
  (written by the person, editable by the contacts), request collaboration
  review when ready (with suggested acknowledgment text crediting USMCC and
  the assigned reviewers), plus arXiv/DOI metadata and auto-assigned
  `USMCC-XXXX-YYYY-NNN` codes.
- **Author lists** — one click builds the alphabetical (accent-aware) author
  list for any cutoff date, either collaboration-wide from members' authorship
  periods and affiliations or from just the people involved in a publication,
  frozen as a snapshot and exportable as **plain text**, **LaTeX (`authblk`)**,
  and **INSPIRE/arXiv `authors.xml`**.
- **Sign-in** — ORCID OAuth for members (free public ORCID API) plus local
  username/password accounts; admins can create as many local accounts as
  needed. Roles: `admin`, `office`, `leadership` (Leadership Council
  representatives and deputies: working groups, publications, talks), `speakers_committee`
  (speakers committee: talks and events), `member` (+ working-group coordinators
  and administrative institutional contacts with scoped rights). Roles are
  assigned by an admin; the alerts panel suggests one when a person's
  leadership position and their account disagree.
- **Interconnected, Glance-style** — every page cross-links: directory rows →
  institution pages (with their member lists) → profiles → the person's talks
  and back; speaker and stats entries click through to people. Every listing
  table sorts by any column (click cycles ascending → descending → default).
  Institutions also plot on a member-count-weighted **map**.
- **Self-administering** — a web admin panel covers user accounts (roles,
  merging, password resets), a site announcement banner, sign-in auditing,
  system health, and backups: nightly dumps to host disk plus one-click
  **backup and restore** with automatic pre-restore safety snapshots.

## Quick start

Requirements: any Linux box with Docker (compose v2) **or Podman** (with a
compose provider — see [Running under Podman](#running-under-podman)).

```bash
git clone https://github.com/trholmes/USMCCDB.git
cd USMCCDB
./scripts/start.sh
```

First run creates `.env` with random secrets and prints the **bootstrap admin
password** — log in at <http://localhost:8080>, then change it (Admin → user
accounts). The stack is 5 containers: PostgreSQL, the FastAPI backend, nginx
serving the web UI, Caddy (HTTPS, only when a domain is set), and a nightly
backup sidecar.

That is a complete working instance. To take it from "running" to "fully set
up", work through the sections below in order:

1. **[Domain + HTTPS](#going-live-at-dbmuoncolliderus)** — behind the host's existing web server, or `SITE_DOMAIN` turns on the bundled Caddy TLS container.
2. **[ORCID sign-in](#orcid-sign-in)** — so members sign in with their ORCID iD instead of local accounts.
3. **[Email notifications](#email-notifications)** — registration and publication-workflow mail.
4. **[Import existing data](#initializing-a-new-instance-from-the-existing-spreadsheets)** and **[member photos](#member-photos)**.
5. **[Institution map](#institution-map)** — add coordinates so the map view fills in.
6. **[Admin panel](#the-admin-panel)** — banner/login message, accounts, backups & restore.

Each step is optional and independent — skip what you don't need.

### Going live at db.muoncollider.us

Either way, first set in `.env`:

```
SITE_URL=https://db.muoncollider.us
CONTACT_EMAIL=you@example.edu
```

then pick **one** of the two HTTPS setups below and re-run
`./scripts/start.sh`.

**Option A — behind the host's existing web server (the production setup).**
The production server keeps running Apache (it also handles the Let's
Encrypt certificate), configured to reverse-proxy
`https://db.muoncollider.us` to `localhost:5000`. Match that in `.env`:

```
HTTP_PORT=5000    # the localhost port the host's proxy forwards to
SITE_DOMAIN=      # leave EMPTY — no caddy container
```

nginx stays bound to `127.0.0.1:5000` (plain HTTP, never exposed to the
network) and Apache terminates TLS in front of it. The proxy vhost must:

- forward `/` to `http://127.0.0.1:5000/` (`ProxyPass` + `ProxyPassReverse`,
  ideally with `ProxyPreserveHost On`);
- send `X-Forwarded-Proto: https` (with mod_headers:
  `RequestHeader set X-Forwarded-Proto "https"`) so the session cookie gets
  its `Secure` flag — if the proxy config can't be changed, set
  `COOKIE_SECURE=true` in `.env` instead;
- allow large request bodies and slow responses for the admin restore flow,
  which uploads `.dump` files (Apache ≥ 2.4.54 caps `LimitRequestBody` at
  1 GiB by default; set `ProxyTimeout 120` or higher).

**Option B — bundled Caddy (nothing else listening on ports 80/443).**

1. Point the domain's DNS **A record** at your server; open ports **80 + 443**.
2. In `.env`, set `SITE_DOMAIN=db.muoncollider.us`.
3. `./scripts/start.sh` again. Caddy starts in its own container, obtains a
   Let's Encrypt certificate automatically, and renews it forever.

### ORCID sign-in

1. Register a (free) public API client at
   <https://orcid.org/developer-tools>, with redirect URI
   `https://db.muoncollider.us/api/v1/auth/orcid/callback`.
2. Put `ORCID_CLIENT_ID` and `ORCID_CLIENT_SECRET` in `.env`, re-run
   `./scripts/start.sh`.

Members whose ORCID iD is already in the database are linked automatically on
first sign-in; an unknown ORCID iD lands on the registration form, where a
newcomer registers (a pending membership for the office to approve) and an
existing member instead links the iD to their record through a verification
link sent to the email on that record. Set `ORCID_HOST=sandbox.orcid.org` to test against the ORCID sandbox.

### Email notifications

Everything email-related is already built in — the only setup is pointing the
backend at an SMTP server. When configured, the instance sends:

- **Membership** — everyone who can approve a new registration (the database
  admins plus the Administrative Institutional Contacts of the person's
  institution) is emailed when one arrives; the registrant hears back when
  approved or rejected, and when the office changes their status later.
  Suspected duplicate registrations and ORCID sign-in conflicts go to the
  admins.
- **Speakers bureau** — the speakers committee is told of new nominations and
  assigned speakers are told of their talk.
- **Working groups** — the leadership and the person are told when a
  coordinator is named or their term ends.
- **Publication workflow** — the admins and the leadership are notified when
  someone requests collaboration review, reviewers are notified when they are
  assigned, and a paper's contacts are notified of status changes.

Set `ADMIN_EMAIL` to a listserv for the people running the database; it
falls back to `CONTACT_EMAIL`, which stays the address members see. The full
catalogue — every message, its trigger and audience — is
[`docs/NOTIFICATIONS.md`](docs/NOTIFICATIONS.md), and **Admin → Email** logs
every send with its outcome and has a "send me a test email" button.

Configuration in `.env` (then re-run `./scripts/start.sh`):

```
SMTP_HOST=smtp.example.edu     # leave empty to disable email entirely
SMTP_PORT=587
SMTP_USERNAME=usmccdb-mailer   # if the server requires auth
SMTP_PASSWORD=...
SMTP_TLS=starttls              # starttls (587) | ssl (465) | none (trusted relay)
EMAIL_FROM=noreply@example.edu # falls back to CONTACT_EMAIL when empty
```

**Where to get SMTP:** nobody needs to run a mail server for this. The two
realistic options are (a) the **authenticated SMTP relay of the university or
lab hosting the instance** — most institutions provide one for services, with
the best deliverability at zero cost — or (b) a **hosted transactional-email
provider** (AWS SES, Mailgun, …), a few dollars a month at this volume. Either
way, ask whoever owns the `EMAIL_FROM` domain to have **SPF/DKIM** cover the
sending server, or the mail lands in spam.

**Testing it:** submit a test registration (or request collaboration review on
a test paper) and watch `./scripts/logs.sh backend` — every send (or send
failure) is logged. With `SMTP_HOST` empty, email is a logged no-op and every
workflow still functions; nothing else in the app depends on it.

### Initializing a new instance from the existing spreadsheets

A fresh database contains nothing but the bootstrap admin account. Working
groups are created and managed in the UI (Working Groups page, office/admin;
admins can also delete a group there). To go from there to a fully populated
instance:

1. **Import the membership spreadsheet.** Drop the exports in `data/`
   (gitignored — never commit member data), preview with `--dry-run`, then
   run for real:

   ```bash
   docker compose exec backend python -m app.cli import-members-xlsx /data/USMCC_Membership.xlsx --dry-run
   docker compose exec backend python -m app.cli import-members-xlsx /data/USMCC_Membership.xlsx
   ```

   The importer understands the USMCC registration form export (names,
   affiliations, ORCID, position, voting status, expertise) and opens an
   authorship period for each voting member (`--no-authors-from-voting` to
   disable). A position the form doesn't map to a career stage ("FNAL
   emeritus") is kept as the member's professional title, which the public
   People page shows in place of "Other"; re-running the import fills in
   titles for members who have none yet without touching anyone's own
   edits. Institutions are created from the free-text "Primary
   Affiliation" answers as minimal rows **held inactive for office review** —
   they have a name but no short name, ROR id, author-list address, or
   coordinates yet. The next two steps fill those in.

2. **Fill missing institution details from [ROR](https://ror.org)** —
   coordinates (without which the map view starts empty), short names
   ("Cornell" for universities, the ROR acronym for labs), draft
   author-list addresses, and the non-US tag (import-created rows default
   to US; when ROR places one abroad it is marked non-US and the voting
   flags of anyone there are cleared, since voting requires a US
   institution — the fill never flips non-US back to US):

   ```bash
   docker compose exec backend python -m app.cli seed-coordinates --dry-run
   docker compose exec backend python -m app.cli seed-coordinates
   ```

   Institutions with a ROR id are filled from their ROR record; the rest
   (including everything just created by the member import) are matched by
   their author-list address or name via ROR's affiliation matcher, which
   also fills in the missing ROR id when the match is unambiguous. Anything
   unresolved is listed at the end for the next step. Already-set values
   are never touched, so re-running it later (e.g. after more
   registrations) is safe. The office can run the same fill from the
   browser instead: **"Fill from ROR"** on the Institutions page does the
   identical lookups and, for the ambiguous cases, shows ROR's candidates
   to pick from (see step 3).

3. **Review the imported institutions** on the Institutions page: the
   **"Fill from ROR"** button re-checks everything still missing a short
   name, author-list address, or coordinates, applies the unambiguous
   matches, and lists the rest with ROR's candidate matches so you can pick
   the right one (or drop into the edit form) — auto-filled addresses are
   drafts (ROR has no street/zip), so refine them where papers need more.
   Then fix names, check the Region column (the ROR fill tags non-US
   institutions automatically; the flag gates voting eligibility), merge
   any duplicates the free-text
   affiliations produced, and activate each row (the **Active** checkbox in
   the edit form — import-created institutions start inactive and carry an
   "inactive" badge until then). Institutions can also be edited from their
   own detail page, and the edit form's ROR buttons fill blank fields for
   one-off fixes.

4. **Import the talks spreadsheet:**

   ```bash
   docker compose exec backend python -m app.cli import-talks-xlsx /data/Conferences_and_Speakers.xlsx
   ```

   Also accepts `--dry-run`. It creates conferences, matches speakers by
   name, and keeps unmatched names in the talk notes.

5. **Import member photos** — see [Member photos](#member-photos) below.

6. **Enable ORCID sign-in** (see above) — members whose ORCID iD came in
   with the spreadsheet are linked to their record automatically on first
   sign-in.

There are also `import-members` (plain CSV), `create-admin`,
`purge-incomplete-registrations` (bulk removal of the stubs an earlier version
left behind when an ORCID sign-in never finished the form — the Alerts panel
lists and discards them one at a time), and `seed-demo`
(fictional demo data) commands — see `python -m app.cli --help`.

#### Bulk public-listing consent

Members who agreed elsewhere to appear on muoncollider.us/people (before the
database asked at registration) can be opted in all at once; the few who
declined are set to opted out so an earlier answer cannot leave them listed:

```bash
docker compose exec backend python -m app.cli set-public-listing \
    --exclude a.person@example.edu --exclude b.person@example.edu --dry-run
docker compose exec backend python -m app.cli set-public-listing \
    --exclude a.person@example.edu --exclude b.person@example.edu
```

`--exclude-file /data/opt-out.txt` takes one email per line instead. An
excluded email that matches nobody aborts the run before writing anything,
since a typo there would publish someone who asked not to be. Members can
still change their own answer afterwards on their profile.

The `import-members-xlsx` command also honors the spreadsheet's own `Public`
column when one is present ('Opt out' hides, any other explicit answer lists,
a blank cell keeps the stored choice), so imported accounts follow the
selection they made on the old system.

#### Public website feed

`GET /api/v1/people/public` (no sign-in) lists the active members who
consented to public listing — name, career stage, professional title (shown
by the page where the career stage is "other"), research areas, current
institution, ORCID iD — and `GET /api/v1/people/public/{id}/photo` serves
their photo under the same consent, as a copy capped at 800 px (the
website's own ceiling for card photos; made on first request, cached in `photos/public/`
and dropped with the original). `GET /api/v1/people/public/stats`
returns anonymous aggregate counts over **all** active members (career
stages, research areas), since the consent covers names and photos, not the
headcount. The website's `scripts/getPeople.py` (in the muoncollider.us
repository) rebuilds the public People page from these feeds, so opt-outs
are enforced at the source while the page's charts still reflect the whole
collaboration.

`GET /api/v1/people/public/leadership` (no sign-in) lists the current
leadership positions for the website's org chart: the printed title
("Accelerator Representative"), the raw role and qualifier, the working
group or institution the position is scoped to, its dates, and the holder's
name, current institution and whether the public photo endpoint serves
their photo. Holding a collaboration office is public record, so every
active member in a current position is listed; the photo still follows the
member's public-listing consent. Administrative Institutional Contacts are
not listed. Positions are ordered chair first, then by role, qualifier and
holder's name.

Photos under 600 px on the longest side look blurry on the People page: an
upload that small gets a warning, and
`docker compose exec backend python -m app.cli list-low-res-photos` lists
the active members whose stored photo is under that size, with their
email, so the office can ask for a better one.

The website repository rebuilds that page nightly on its own (its
`update-people` GitHub Actions workflow). For same-day updates — a new
member approved, a profile, photo or leadership position changed — set `WEBSITE_REPO`
(e.g. `lawrenceleejr/usmccwebsite`) and `WEBSITE_DISPATCH_TOKEN` in `.env`:
the backend then pokes that repository (a GitHub `repository_dispatch`
event, type `membership-updated`) whenever listed data changes, and the
page regenerates within minutes. The token is a fine-grained GitHub PAT
with **Contents read/write** on the website repository only, created by
someone with write access to it. Delivery is best-effort (failures are
logged, members never see them); the nightly run catches anything missed.

#### The whole sequence at a glance

Input files go in `data/` (mounted read-only in the backend container at
`/data`). To start over first, `./scripts/reset.sh` wipes the database
(keeping `.env`, backups, TLS certs, and photos) — but re-importing in place
is also safe: the importers upsert rather than duplicate.

```bash
docker compose exec backend python -m app.cli import-members-xlsx /data/USMCC_Membership.xlsx
docker compose exec backend python -m app.cli seed-coordinates
docker compose exec backend python -m app.cli import-talks-xlsx /data/Conferences_and_Speakers.xlsx
docker compose exec backend python -m app.cli import-photos-xlsx /data/USMCC_Membership.xlsx
docker compose exec backend python -m app.cli import-photos-dir /data/photos
```

(The importers take `--dry-run` to preview; the photo steps are Drive links
from the spreadsheet, then a bulk-downloaded `data/photos/` folder for links
that weren't shared publicly — see "Member photos" below.) Then finish in
the UI: Institutions page → **"Fill from ROR"** to resolve the lookups
`seed-coordinates` couldn't, then review, de-duplicate, and activate the
import-created institutions (step 3 above).

### Member photos

Photos live in a dedicated `photos` volume, are served (to signed-in members
only) at `/api/v1/people/{id}/photo`, appear as avatars in the directory and
profiles, and are included in the nightly backups. Members and the office can
also upload/replace a photo by clicking the avatar on a profile page. A picked
photo (on the profile page and on the registration form) first opens a crop
dialog: drag and zoom it into a square, with a circle showing the avatar
here and a dashed band showing the strip the muoncollider.us People page
cards display, which only ever show the middle of the square. "Adjust crop"
under a profile avatar re-crops the photo already on file. Every
photo is normalized on the way in — re-encoded to WebP with the longest edge
capped at 1024 px and all metadata (including EXIF GPS) stripped — so files
stay small and uniform whatever people upload
(`python -m app.cli optimize-photos` re-encodes photos stored before this
feature existed). To import the photos linked in the registration spreadsheet:

```bash
docker compose exec backend python -m app.cli import-photos-xlsx /data/USMCC_Membership.xlsx
```

Google-Form uploads are usually **restricted to the form owner**, so many
links will fail with a "not shared publicly" message. For those, select the
form's upload folder in your Google Drive, download it as a zip, unpack it
into `data/photos/`, and run:

```bash
docker compose exec backend python -m app.cli import-photos-dir /data/photos
```

It matches people by the name embedded in the file names (form uploads are
named like `IMG_1234 - Jane Doe.jpg`) and lists anything it couldn't match.
Both commands skip people who already have a photo unless you pass
`--overwrite`.

### Institution map

The Institutions page has a **List/Map toggle**; the map shows every
institution with coordinates as a circle sized by its current member count.
Nothing needs configuring — but institutions only appear once they have
coordinates. The `seed-coordinates` CLI command fills them all at once from
[ROR](https://ror.org) (step 2 of the
[initialization walkthrough](#initializing-a-new-instance-from-the-existing-spreadsheets));
the office fills in stragglers in each institution's edit form, either by
hand or with the **"Fetch from ROR"** button (uses the institution's ROR id;
the lookup happens in the admin's browser, so the
server needs no internet access). The basemap tiles come from CARTO's
OSM-based tile service — the one external runtime dependency of the app; only
tile requests leave the site, never member data. CARTO now requires a (free)
API key for unwatermarked tiles: get one at
[carto.com/basemaps/apikey](https://carto.com/basemaps/apikey/), restrict it
to your site's domain in the CARTO dashboard (it is visible in the tile URLs
by design), and paste it in **Admin → Site settings → Map tiles (CARTO)** —
no rebuild needed.

### The admin panel

Everything else is configured while the instance runs, in **Admin** (visible
to admin accounts):

- **User accounts** — create local username/password accounts, set roles
  (`admin` / `office` / `leadership` / `speakers_committee` / `member`), link logins to
  directory records, merge a
  member's local + ORCID accounts, **reset a locked-out local account's
  password** (shows a one-time temporary password), search, and delete logins.
  An ORCID sign-in that matches a record it must not open by itself (the
  record's login carries another iD, or a role above member) is parked here
  as a login with no person for you to link or merge; the office is emailed.
- **Site settings** — an **announcement banner** (info/warning/critical, shown
  on the login page and above every page), a **login-page message**, and the
  **CARTO API key** for the institution map's basemap tiles; all apply
  immediately, no restart.
- **System** — database size, record counts, whether the database schema
  matches the code's migrations, and an audit of recent sign-ins (successes
  and failures, with IP).
- **Backups** — see below.

## Day-to-day operation

| Command | What it does |
|---|---|
| `./scripts/start.sh` | Start/update the whole stack (creates `.env` on first run) |
| `./scripts/stop.sh` | Stop everything (data is kept) |
| `./scripts/backup.sh` | Take a database dump right now |
| `./scripts/list-backups.sh` | List all dumps (daily/weekly/monthly rotation) |
| `./scripts/restore.sh daily/usmccdb-2026-07-19.dump` | Restore a dump and its photo snapshot (stops the backend during restore) |
| `./scripts/reset.sh` | **Wipe the database** and start fresh (offers a final backup first) |
| `./scripts/logs.sh [service]` | Tail logs |

Backups run automatically every night at `BACKUP_HOUR` (UTC) into a host
directory (`BACKUP_DIR` in `.env`, default `./backups` next to
`docker-compose.yml`), rotated as 14 daily / 8 weekly / 12 monthly dumps;
member photos are snapshotted alongside as `photos-<date>.tar.gz`. Restoring
a dump also restores the photo snapshot from the same day when one exists
(weekly and monthly dumps have no snapshot of their own — pass a daily
`photos-*.tar.gz` as a second argument to `restore.sh` to restore photos
with them). Because the dumps live directly on the host disk, off-site
copies are a plain `rsync`/`cp` of that directory.

> **Upgrading from a version that kept backups in a docker volume:** copy the
> old dumps into the new directory once before restarting the stack:
> `docker run --rm -v usmccdb_backups:/from -v "$PWD/backups":/to alpine cp -a /from/. /to/`
> (adjust the `usmccdb_` prefix to your compose project name).

Admins also get a **Backups** tab in the web admin panel showing every
snapshot (with size and age), a "Run backup now" button, and per-snapshot
downloads for manual offsite copies. Restores work from there too: pick a
snapshot (or upload a `.dump`), type RESTORE to confirm, and the backup
container takes a fresh *pre-restore* safety dump before overwriting
anything — so a mistaken restore can itself be undone. `scripts/restore.sh`
still works from a host shell.

All ports/hosts are configurable in `.env` (`HTTP_PORT`, `BIND_HOST`,
`HTTPS_PORT`, `HTTP_REDIRECT_PORT`, database credentials, token lifetime,
backup retention — see `.env.example` for the full annotated list).

### Running under Podman

The `scripts/` all go through a single engine switch, `CONTAINER_ENGINE` in
`.env` (`docker` | `podman` | `auto`). The default `auto` uses Docker when it
is installed and falls back to Podman otherwise, so on a Podman-only server
nothing needs configuring — `./scripts/start.sh` just works. On a machine
that has both, pin the choice either in `.env` or once at first start (it is
then persisted into the generated `.env`):

```bash
CONTAINER_ENGINE=podman ./scripts/start.sh
```

Requirements and caveats:

- **Podman ≥ 4.1 plus a compose provider.** The scripts call `podman
  compose`, which delegates to `podman-compose` or `docker-compose` —
  install one of them (`pip install podman-compose`, or the distro package).
  A recent provider is needed for the `tls` profile and the
  `depends_on: service_healthy` conditions in `docker-compose.yml`
  (podman-compose ≥ 1.0.6, or any docker-compose v2 against the Podman
  socket).
- **Rootless + HTTPS:** without `SITE_DOMAIN` the stack only publishes
  `HTTP_PORT` (default 8080) and runs rootless out of the box. With
  `SITE_DOMAIN` set, the Caddy container binds ports 80/443, which rootless
  Podman may not publish by default — either allow it with
  `sysctl net.ipv4.ip_unprivileged_port_start=80`, run under root Podman, or
  move `HTTPS_PORT`/`HTTP_REDIRECT_PORT` above 1024 behind an external proxy.
- **Restart on reboot:** Docker's daemon honors `restart: unless-stopped`
  across reboots; daemonless Podman needs `systemctl enable --now
  podman-restart` (or Quadlet/systemd units) for the same behavior.

Everything else — the compose file, volumes, backups, `.env` settings — is
identical under both engines. Where this README shows one-off
`docker compose exec …` commands (data imports, tests), substitute
`podman compose exec …`.

### Running a second (test) instance

Containers, volumes, and networks are namespaced by the Docker Compose
**project name**, which defaults to the checkout *directory's* name. Two
checkouts in same-named directories are therefore the *same* project: the
second `start.sh` would silently reuse the first instance's database volume
with freshly generated credentials that don't match it — the backend
crash-loops and the site answers 502. `start.sh` detects this (an existing
`<project>_pgdata` volume but no `.env`) and refuses with instructions
instead.

To run an isolated test instance next to a real one, give it its own project
name and port on its first start:

```bash
git clone https://github.com/trholmes/USMCCDB.git USMCCDB-test
cd USMCCDB-test
COMPOSE_PROJECT_NAME=usmccdb-test HTTP_PORT=8081 ./scripts/start.sh
```

Both values are persisted into the generated `.env`, so later `start.sh` /
`reset.sh` runs need no special invocation. The test instance gets its own
database and photo volumes and its own `./backups` directory, and
`./scripts/reset.sh` in a checkout only ever wipes that checkout's own
database volume. When you're done with it:
`docker compose --profile tls down -v` in the test checkout removes its
containers *and* volumes.

### Upgrading

```bash
git pull && ./scripts/start.sh
```

That rebuilds the images and restarts the stack; the backend applies any new
database migrations automatically on startup (`alembic upgrade head` runs
before the server). Admin → System shows whether the running database schema
matches the code, in case something was missed. Nightly backups mean the
night before any upgrade is already snapshotted — take an extra
`./scripts/backup.sh` (or "Run backup now") first if you want a fresh one.

## Prebuilt images

CI publishes images to GitHub Container Registry for every branch, tagged with
the branch name (`main` is also `latest`):
`ghcr.io/trholmes/usmccdb-backend`, `…-frontend`, `…-backup`. To run without
building locally:

```bash
IMAGE_TAG=main docker compose -f docker-compose.yml -f docker-compose.release.yml up -d --no-build --pull always
```

## Architecture

```
                    ┌──────────────┐
   https://…:443 ──▶│ caddy — or an│   TLS termination (bundled caddy does
                    │ external     │   Let's Encrypt itself; in production
                    │ proxy on the │   the host's Apache terminates TLS and
                    │ host (apache)│   proxies to nginx on localhost:5000)
                    └──────┬───────┘
                           ▼ :80
                    ┌──────────────┐     ┌──────────────┐
                    │ frontend     │ ──▶ │ backend      │  FastAPI + SQLAlchemy
                    │ nginx + React│ /api│ (uvicorn)    │  + Alembic migrations
                    └──────────────┘     └──────┬───────┘
                                                ▼ :5432
                    ┌──────────────┐     ┌──────────────┐
                    │ backup       │ ──▶ │ db           │  PostgreSQL 16
                    │ nightly dump │     │              │  (pgdata volume)
                    └──────────────┘     └──────────────┘
```

- REST API under `/api/v1` with interactive docs at `/api/v1/docs`.
- JWT session in an httpOnly cookie; `Secure` flag follows
  `X-Forwarded-Proto` (`COOKIE_SECURE=auto`).
- Author lists are stored as frozen JSON snapshots, so a list generated for a
  paper never changes when membership data is edited later.
- Design notes and the original implementation plan live in
  [`docs/PLAN.md`](docs/PLAN.md). Why not literally CERN's Fence? The framework
  and its applications are CERN-internal (Kerberos-gated repos, CERN SSO,
  Oracle/Glance, e-groups); this project reimplements the useful ideas —
  config-light search interfaces, workflows, author-list generation — on an
  open self-hostable stack.

## Development

```bash
# Backend unit tests (no DB needed for the pure ones)
cd backend && pip install -r requirements.txt && pytest tests/test_exports.py

# Full API tests need PostgreSQL, e.g. against the compose db:
docker compose exec db psql -U usmccdb -c "CREATE DATABASE usmccdb_test"
docker compose exec backend sh -c 'TEST_DATABASE_URL=$(echo $DATABASE_URL | sed "s|/usmccdb$|/usmccdb_test|") pytest -v'

# Frontend dev server with hot reload (proxies /api to localhost:8000)
cd frontend && npm install && npm run dev
```

CI (GitHub Actions) runs the backend test suite against PostgreSQL 16 and the
frontend typecheck/build on every push, then builds and pushes the three
images to GHCR.

## License / contact

Built by and for the US Muon Collider Collaboration. Questions → the USMCC
web/database team (see `CONTACT_EMAIL` on your instance's login page). Bug
reports and suggestions →
[GitHub issues](https://github.com/trholmes/USMCCDB/issues), also linked in
the footer of every page.
