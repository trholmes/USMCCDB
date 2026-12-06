"""Management CLI.

    python -m app.cli create-admin --username chair
    python -m app.cli import-members members.csv [--dry-run]

CSV columns (header required):
    given_name, family_name, email, orcid, institution_short_name,
    career_stage, start_date (YYYY-MM-DD), is_author (true/false)
"""

import csv
import re
import unicodedata
from datetime import UTC, date, datetime
from pathlib import Path

import typer
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models.membership import RESEARCH_AREAS
from app.models import (
    Affiliation,
    AuthorPeriod,
    CareerStage,
    CollabRole,
    CollabRoleType,
    Institution,
    MembershipEvent,
    MemberStatus,
    Person,
    User,
    UserRole,
    WorkingGroup,
)
from app.security import hash_password
from app.services.photos import InvalidImageError

cli = typer.Typer(help="USMCC database management commands")


@cli.command()
def create_admin(
    username: str = typer.Option(..., prompt=True),
    password: str = typer.Option(..., prompt=True, hide_input=True, confirmation_prompt=True),
):
    """Create (or reset the password of) a local admin account."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
        if user is None:
            user = User(username=username, role=UserRole.admin)
            db.add(user)
            typer.echo(f"Creating admin '{username}'")
        else:
            user.role = UserRole.admin
            typer.echo(f"Updating existing user '{username}' (now admin, password reset)")
        user.password_hash = hash_password(password)
        user.is_active = True
        db.commit()
    typer.echo("Done.")


@cli.command()
def purge_incomplete_registrations(
    older_than_days: int = typer.Option(
        7, help="Only stubs whose sign-in is at least this many days old."
    ),
    dry_run: bool = typer.Option(False, help="List what would be removed and stop."),
):
    """Remove the stubs ORCID sign-ins used to leave behind when the
    registration form was never submitted (a person with a placeholder
    email plus its login). Nothing creates them any more; the admin alerts
    panel lists and discards them one by one, this does it in bulk."""
    from datetime import timedelta

    from app.services.notifications import PLACEHOLDER_DOMAIN

    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    with SessionLocal() as db:
        stubs = (
            db.execute(
                select(Person)
                .where(Person.email.like(f"%{PLACEHOLDER_DOMAIN}"), Person.created_at <= cutoff)
                .order_by(Person.created_at)
            )
            .scalars()
            .all()
        )
        for person in stubs:
            login = db.execute(
                select(User).where(User.person_id == person.id)
            ).scalar_one_or_none()
            typer.echo(
                f"{'Would remove' if dry_run else 'Removing'} {person.display_name} "
                f"(ORCID iD {person.orcid or '?'}, signed in {person.created_at:%Y-%m-%d})"
            )
            if dry_run:
                continue
            if login is not None and login.role == UserRole.member:
                db.delete(login)
            db.delete(person)
        if not dry_run:
            db.commit()
    typer.echo(f"{len(stubs)} incomplete registration(s) {'found' if dry_run else 'removed'}.")


def _ensure_activation_event(db, person: Person, effective: date) -> None:
    """Record the transition to active for an imported member, if no such
    event exists yet. Imports create people directly as active, bypassing the
    status-change endpoint that normally writes the audit trail — without this
    the "new members per month" statistics never see imported members."""
    if person.status != MemberStatus.active:
        return
    has_event = db.execute(
        select(MembershipEvent.id).where(
            MembershipEvent.person_id == person.id,
            MembershipEvent.to_status == MemberStatus.active.value,
        )
    ).first()
    if has_event is None:
        db.add(
            MembershipEvent(
                person_id=person.id,
                from_status=None,
                to_status=MemberStatus.active.value,
                effective_date=effective,
                note="Imported member record",
            )
        )


def _set_primary_affiliation(
    db, ref: str, person: Person, inst: Institution, stage: CareerStage, start: date
) -> None:
    """Ensure the person's open primary affiliation is at ``inst``, applying
    the same move semantics as the API (``_close_primary`` in
    app/routers/people.py): an open primary at another institution is closed
    ON ``start`` (date ranges are inclusive on both ends, so the person
    carries both affiliations on the transition day), and a same-day move
    deletes the superseded row instead."""
    open_primary = db.execute(
        select(Affiliation).where(
            Affiliation.person_id == person.id,
            Affiliation.is_primary.is_(True),
            Affiliation.end_date.is_(None),
        )
    ).scalar_one_or_none()
    if open_primary is not None:
        if open_primary.institution_id == inst.id:
            return
        if start < open_primary.start_date:
            typer.echo(
                f"{ref}: SKIP institution move (start {start.isoformat()} predates "
                f"current affiliation start {open_primary.start_date.isoformat()})"
            )
            return
        if start == open_primary.start_date:
            db.delete(open_primary)
            # Flush now: the unit of work runs INSERTs before DELETEs, so the
            # replacement row would otherwise trip uq_one_open_primary_affiliation
            # while this one still exists.
            db.flush()
        else:
            open_primary.end_date = start
    elif db.execute(
        select(Affiliation.id).where(
            Affiliation.person_id == person.id,
            Affiliation.institution_id == inst.id,
            Affiliation.end_date.is_(None),
        )
    ).first():
        # No open primary, but an open (non-primary) row already ties the
        # person to this institution — don't stack a second open row.
        return
    db.add(
        Affiliation(
            person_id=person.id,
            institution_id=inst.id,
            is_primary=True,
            career_stage=stage,
            start_date=start,
        )
    )


@cli.command()
def import_members(
    csv_path: Path = typer.Argument(..., exists=True, readable=True),
    dry_run: bool = typer.Option(False, help="Parse and report, write nothing"),
):
    """Import an initial member list from CSV (upsert on email)."""
    created = updated = skipped = 0
    created_institutions: list[str] = []
    with SessionLocal() as db, open(csv_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for i, row in enumerate(reader, start=2):  # header is line 1
            email = (row.get("email") or "").strip().lower()
            given = (row.get("given_name") or "").strip()
            family = (row.get("family_name") or "").strip()
            if not (email and given and family):
                typer.echo(f"line {i}: SKIP (missing given_name/family_name/email)")
                skipped += 1
                continue

            orcid = (row.get("orcid") or "").strip() or None
            stage_raw = (row.get("career_stage") or "other").strip().lower()
            try:
                stage = CareerStage(stage_raw)
            except ValueError:
                typer.echo(f"line {i}: unknown career_stage '{stage_raw}', using 'other'")
                stage = CareerStage.other
            raw_start = (row.get("start_date") or "").strip()
            try:
                start = date.fromisoformat(raw_start)
            except ValueError:
                start = date.today()
                if raw_start:
                    typer.echo(
                        f"line {i}: unparseable start_date '{raw_start}' (expected "
                        f"YYYY-MM-DD), using today ({start.isoformat()})"
                    )
            is_author = (row.get("is_author") or "").strip().lower() in ("true", "yes", "1")

            person = db.execute(select(Person).where(Person.email == email)).scalar_one_or_none()
            if person is None:
                person = Person(
                    given_name=given,
                    family_name=family,
                    email=email,
                    orcid=orcid,
                    career_stage=stage,
                    status=MemberStatus.active,
                )
                db.add(person)
                db.flush()
                created += 1
            else:
                person.given_name, person.family_name = given, family
                person.orcid = orcid or person.orcid
                person.career_stage = stage
                updated += 1
            _ensure_activation_event(db, person, start)

            short = (row.get("institution_short_name") or "").strip()
            if short:
                inst = db.execute(
                    select(Institution).where(func.lower(Institution.short_name) == short.lower())
                ).scalar_one_or_none()
                if inst is None:
                    # Held inactive for office review, like the XLSX importer
                    # and free-text registration (issue #108).
                    inst = Institution(name=short, short_name=short, is_active=False)
                    db.add(inst)
                    db.flush()
                    created_institutions.append(short)
                    typer.echo(f"line {i}: created institution '{short}' (fill in details later)")
                _set_primary_affiliation(db, f"line {i}", person, inst, stage, start)

            if is_author:
                has_period = db.execute(
                    select(AuthorPeriod).where(
                        AuthorPeriod.person_id == person.id,
                        AuthorPeriod.end_date.is_(None),
                    )
                ).scalar_one_or_none()
                if has_period is None:
                    db.add(AuthorPeriod(person_id=person.id, start_date=start))

            # The session is autoflush=False: flush so the dedup SELECTs above
            # see this row's pending inserts when the same person appears twice
            # in one file.
            db.flush()

        if created_institutions:
            typer.echo(
                f"Created {len(created_institutions)} institution(s), held inactive "
                "for office review (fill in details and activate them):"
            )
            for name in created_institutions:
                typer.echo(f"  - {name}")
        if dry_run:
            db.rollback()
            typer.echo(f"DRY RUN — would create {created}, update {updated}, skip {skipped}")
        else:
            db.commit()
            typer.echo(f"Imported: {created} created, {updated} updated, {skipped} skipped")


@cli.command()
def set_public_listing(
    exclude: list[str] = typer.Option(
        [],
        "--exclude",
        help="Email of a person who does NOT want to be listed (repeatable); "
        "they are set to opted out, everyone else to opted in",
    ),
    exclude_file: Path | None = typer.Option(
        None,
        exists=True,
        readable=True,
        help="File with one such email per line (blank lines and # comments ignored)",
    ),
    dry_run: bool = typer.Option(False, help="Report what would change, write nothing"),
):
    """One-time bulk update of the public-listing consent (name and photo on
    muoncollider.us/people) for members who opted in through another system
    before the database asked the question itself.

    Every person is set to opted in except the excluded emails, who are set
    to opted out. Nothing else on the record is touched. An excluded email
    that matches nobody aborts the whole run — a typo there would publish
    someone who asked not to be — so check the spelling and retry.
    """
    excluded = {e.strip().lower() for e in exclude if e.strip()}
    if exclude_file is not None:
        for line in exclude_file.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                excluded.add(line.lower())

    opted_in = opted_out = unchanged = 0
    with SessionLocal() as db:
        people = db.execute(select(Person).order_by(Person.id)).scalars().all()
        by_email = {p.email.lower() for p in people}
        missing = sorted(e for e in excluded if e not in by_email)
        if missing:
            typer.echo("Excluded email(s) match nobody in the database — nothing changed:")
            for e in missing:
                typer.echo(f"  - {e}")
            raise typer.Exit(1)

        for person in people:
            want = person.email.lower() not in excluded
            if person.public_listing_consent == want:
                unchanged += 1
                continue
            person.public_listing_consent = want
            if want:
                opted_in += 1
            else:
                opted_out += 1
            typer.echo(
                f"{person.display_name} <{person.email}>: "
                f"{'opted in' if want else 'OPTED OUT'}"
            )

        summary = (
            f"{opted_in} opted in, {opted_out} opted out, "
            f"{unchanged} already as requested"
        )
        if dry_run:
            db.rollback()
            typer.echo(f"DRY RUN — would set {summary}")
        else:
            db.commit()
            typer.echo(f"Set {summary}")


@cli.command()
def seed_coordinates(
    dry_run: bool = typer.Option(False, help="Report what would change, write nothing"),
    match_missing: bool = typer.Option(
        True,
        help="For institutions without a ROR id, look one up by author-list "
        "address (or name) and store it when the match is unambiguous",
    ),
):
    """Fill missing institution details from ror.org: coordinates (for the
    map view), short name ("Cornell" for universities, the acronym for labs),
    and a draft author-list address
    (ROR name + city — refine by hand where papers need more).

    Institutions with a ROR id are filled straight from their ROR record;
    the rest go through ROR's affiliation matcher, and only an unambiguous
    ("chosen") match is used. Everything unresolved is listed at the end for
    the office to fix on the Institutions page ("Fill from ROR" reviews the
    ambiguous candidates interactively). Already-set values are never
    touched.
    """
    import httpx

    from app.services import ror

    coords_filled = names_filled = addresses_filled = non_us_tagged = matched = unresolved = 0
    problems: list[str] = []
    with SessionLocal() as db, httpx.Client(
        timeout=30, headers={"User-Agent": ror.USER_AGENT}
    ) as client:
        institutions = (
            db.execute(
                select(Institution)
                .where(
                    Institution.latitude.is_(None)
                    | Institution.longitude.is_(None)
                    | Institution.short_name.is_(None)
                    | Institution.latex_address.is_(None)
                )
                .order_by(Institution.id)
            )
            .scalars()
            .all()
        )
        if not institutions:
            typer.echo(
                "All institutions already have coordinates, a short name, "
                "and an author-list address."
            )
            return
        taken_ror_ids = set(
            db.execute(
                select(Institution.ror_id).where(Institution.ror_id.is_not(None))
            ).scalars()
        )
        # short_name is unique — never fill one that another row already uses.
        taken_short_names = {
            s.lower()
            for s in db.execute(
                select(Institution.short_name).where(Institution.short_name.is_not(None))
            ).scalars()
        }
        for inst in institutions:
            label = inst.short_name or inst.name
            try:
                if inst.ror_id:
                    record = ror.fetch_record(client, inst.ror_id)
                    source = f"ROR {inst.ror_id}"
                    coords = ror.parse_coordinates(record)
                    short = ror.parse_short_name(record)
                    address = ror.parse_address(record)
                    country_code, country_name = ror.parse_country(record)
                elif match_missing:
                    match = ror.fetch_affiliation_match(client, inst.latex_address or inst.name)
                    if match is None:
                        problems.append(f"{label}: no unambiguous ROR match")
                        unresolved += 1
                        continue
                    if match.ror_id in taken_ror_ids:
                        # ror_id is unique — two of our rows matching the same
                        # ROR record means they are duplicates to merge by hand.
                        problems.append(
                            f"{label}: matched {match.name} ({match.ror_id}), but that "
                            "ROR id already belongs to another institution"
                        )
                        unresolved += 1
                        continue
                    inst.ror_id = match.ror_id
                    taken_ror_ids.add(match.ror_id)
                    matched += 1
                    source = f"matched '{match.name}', new ROR id {match.ror_id}"
                    coords = (
                        (match.latitude, match.longitude)
                        if match.latitude is not None and match.longitude is not None
                        else None
                    )
                    short, address = match.short_name, match.address
                    country_code, country_name = match.country_code, match.country_name
                else:
                    problems.append(f"{label}: no ROR id")
                    unresolved += 1
                    continue

                filled: list[str] = []
                if inst.latitude is None or inst.longitude is None:
                    if coords is not None:
                        inst.latitude, inst.longitude = coords
                        coords_filled += 1
                        filled.append(f"coordinates {coords[0]:.4f}, {coords[1]:.4f}")
                    else:
                        problems.append(f"{label}: ROR record has no coordinates ({source})")
                if inst.short_name is None and short:
                    if short.lower() in taken_short_names:
                        problems.append(
                            f"{label}: suggested short name '{short}' is already "
                            "another institution's short name"
                        )
                    else:
                        inst.short_name = short
                        taken_short_names.add(short.lower())
                        names_filled += 1
                        filled.append(f"short name '{short}'")
                if inst.latex_address is None and address:
                    inst.latex_address = address
                    addresses_filled += 1
                    filled.append(f"address '{address}'")
                # Import-created rows default to US; when ROR places the
                # institution abroad, mark it non-US and clear the voting
                # flags of everyone currently there (the same consequence
                # the PATCH endpoint applies) — voting membership requires
                # a US institution. Never flips non-US back to US: that
                # stays an office decision.
                if inst.is_us and country_code and country_code != "US":
                    inst.is_us = False
                    if country_name:
                        inst.country = country_name
                    cleared = (
                        db.execute(
                            select(Person)
                            .join(Affiliation, Affiliation.person_id == Person.id)
                            .where(
                                Affiliation.institution_id == inst.id,
                                Affiliation.is_primary.is_(True),
                                Affiliation.end_date.is_(None),
                                Person.is_voting.is_(True),
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for person in cleared:
                        person.is_voting = False
                    non_us_tagged += 1
                    filled.append(
                        f"marked non-US ({country_name or country_code})"
                        + (f", cleared {len(cleared)} voting flag(s)" if cleared else "")
                    )
                if filled:
                    typer.echo(f"{label}: {'; '.join(filled)} ({source})")
            except httpx.HTTPError as exc:
                problems.append(f"{label}: {exc}")
                unresolved += 1
        summary = (
            f"{coords_filled} coordinate(s), {names_filled} short name(s), "
            f"{addresses_filled} author-list address(es), {non_us_tagged} marked non-US "
            f"({matched} via a newly matched ROR id); {unresolved} unresolved"
        )
        if dry_run:
            db.rollback()
            typer.echo(f"DRY RUN — would fill {summary}")
        else:
            db.commit()
            typer.echo(f"Filled {summary}")
    if problems:
        typer.echo(
            "\nUnresolved (use 'Fill from ROR' on the Institutions page to review "
            "candidates, or the edit form):"
        )
        for p in problems:
            typer.echo(f"  - {p}")


# --- Demo data -------------------------------------------------------------------

# (name, short name, author-list address, latitude, longitude)
DEMO_INSTITUTIONS = [
    ("University of Springfield", "USpring", "University of Springfield, Springfield, IL 62901, USA", 39.78, -89.65),
    ("Lakeview National Laboratory", "LNL", "Lakeview National Laboratory, Lakeview, IL 60510, USA", 41.84, -88.28),
    ("Coastal State University", "CSU", "Coastal State University, Santa Rosa, CA 95401, USA", 38.44, -122.71),
    ("Midwest Institute of Technology", "MIT-W", "Midwest Institute of Technology, Des Moines, IA 50309, USA", 41.59, -93.62),
    ("Bayside University", "Bayside", "Bayside University, Gulfport, MS 39501, USA", 30.37, -89.09),
    ("Northern Plains University", "NPU", "Northern Plains University, Fargo, ND 58102, USA", 46.88, -96.79),
]

# (given, family, stage, voting, institution index, orcid)
DEMO_PEOPLE = [
    ("Maria", "Alvarez", CareerStage.faculty, True, 0, "0000-0002-0000-0001"),
    ("James", "O'Connor", CareerStage.faculty, True, 1, "0000-0002-0000-0002"),
    ("Wei", "Chen", CareerStage.postdoc, True, 1, "0000-0002-0000-0003"),
    ("Priya", "Sharma", CareerStage.faculty, True, 2, None),
    ("Sam", "Taylor", CareerStage.grad, False, 0, None),
    ("Fatima", "Hassan", CareerStage.staff, True, 1, "0000-0002-0000-0005"),
    ("Émile", "Dubois", CareerStage.postdoc, True, 3, None),
    ("Grace", "Kim", CareerStage.faculty, True, 4, "0000-0002-0000-0007"),
    ("Diego", "Martínez", CareerStage.grad, False, 2, None),
    ("Anna", "Kowalski", CareerStage.staff, True, 5, None),
    ("Ravi", "Patel", CareerStage.engineer, False, 1, None),
    ("Lucy", "Wright", CareerStage.undergrad, False, 0, None),
    ("Tomás", "Silva", CareerStage.postdoc, True, 5, "0000-0002-0000-0011"),
    ("Nina", "Volkova", CareerStage.faculty, True, 3, None),
]

# (title, conference idx, type, date, speaker idx or None, invited, status)
DEMO_EVENTS = [
    ("Future Colliders Workshop 2024", "Chicago, IL", date(2024, 9, 16), date(2024, 9, 20)),
    ("Accelerator Science Symposium 2025", "Berkeley, CA", date(2025, 3, 10), date(2025, 3, 14)),
    ("Particle Physics Frontiers 2025", "Knoxville, TN", date(2025, 10, 6), date(2025, 10, 10)),
    ("Community Summer Study 2026", "Boulder, CO", date(2026, 7, 20), date(2026, 7, 31)),
]

DEMO_TALKS = [
    ("Muon Collider Physics Overview", 0, "plenary", date(2024, 9, 17), 0, True, "given"),
    ("Cooling Channel Design Status", 0, "parallel", date(2024, 9, 18), 2, False, "given"),
    ("Detector Concepts for 10 TeV", 0, "parallel", date(2024, 9, 19), 7, False, "given"),
    ("High-Field Magnets for Muon Colliders", 1, "plenary", date(2025, 3, 11), 5, True, "given"),
    ("RF Systems for Rapid Acceleration", 1, "parallel", date(2025, 3, 12), 6, False, "given"),
    ("Beam-Induced Background Mitigation", 1, "parallel", date(2025, 3, 13), 2, True, "given"),
    ("Tracking in a High-Occupancy Environment", 2, "parallel", date(2025, 10, 7), 12, False, "given"),
    ("Calorimetry R&D Progress", 2, "parallel", date(2025, 10, 8), 3, False, "given"),
    ("US Muon Collider Program Status", 2, "plenary", date(2025, 10, 9), 1, True, "given"),
    ("Higgs Couplings at a Muon Collider", 3, "plenary", date(2026, 7, 21), 13, True, "assigned"),
    ("Neutrino Flux Opportunities", 3, "parallel", date(2026, 7, 23), 9, False, "assigned"),
    ("Machine-Detector Interface Design", 3, "parallel", date(2026, 7, 24), None, False, "nominations"),
]


@cli.command()
def seed_demo():
    """Populate the database with FICTIONAL demo data (for screenshots,
    demos, and development). Safe to run only on an empty/dev database."""
    from app.models import (
        AuthorList,
        Event,
        Nomination,
        Publication,
        PublicationPerson,
        PublicationPersonRole,
        PublicationStatus,
        PublicationType,
        Talk,
        TalkStatus,
        TalkType,
        User,
    )
    from app.services.author_list import build_snapshot

    with SessionLocal() as db:
        if db.execute(select(Person.id).limit(1)).first() is not None:
            typer.echo("Database already has people — refusing to seed demo data.")
            raise typer.Exit(1)

        insts = []
        for name, short, address, lat, lon in DEMO_INSTITUTIONS:
            inst = Institution(
                name=name, short_name=short, latex_address=address, latitude=lat, longitude=lon
            )
            db.add(inst)
            insts.append(inst)
        db.flush()

        people = []
        for i, (given, family, stage, voting, inst_idx, orcid) in enumerate(DEMO_PEOPLE):
            person = Person(
                given_name=given,
                family_name=family,
                email=f"{given}.{family}".lower()
                .replace(" ", "")
                .replace("'", "")
                .translate(str.maketrans("éíáóú", "eiaou"))
                + "@example.edu",
                orcid=orcid,
                career_stage=stage,
                status=MemberStatus.active,
                is_voting=voting,
                research_areas=(
                    "Accelerator Physics" if i % 2 else "Experimental Particle Physics"
                ),
                expertise="Muon collider R&D",
            )
            db.add(person)
            db.flush()
            # Spread joins over a few years so the growth chart has shape.
            joined = date(2023 + i % 3, 1 + i % 12, 1)
            db.add(
                Affiliation(
                    person_id=person.id,
                    institution_id=insts[inst_idx].id,
                    is_primary=True,
                    career_stage=stage,
                    start_date=joined,
                )
            )
            db.add(
                MembershipEvent(
                    person_id=person.id,
                    from_status=None,
                    to_status=MemberStatus.active.value,
                    effective_date=joined,
                )
            )
            if voting:
                db.add(AuthorPeriod(person_id=person.id, start_date=date(2024, 6, 1)))
            people.append(person)

        for name, slug, areas in [
            ("Accelerator", "accelerator", "Accelerator"),
            ("Detector", "detector", "Experimental"),
            ("Physics", "physics", "Experimental, Theory"),
            ("Community Engagement", "community", None),
        ]:
            if not db.execute(
                select(WorkingGroup).where(WorkingGroup.slug == slug)
            ).scalar_one_or_none():
                db.add(WorkingGroup(name=name, slug=slug, areas=areas))
        db.flush()

        # Leadership roles mirroring the organigram shapes (person idx, role,
        # detail, start, end).
        acc_wg = db.execute(
            select(WorkingGroup).where(WorkingGroup.slug == "accelerator")
        ).scalar_one()
        for p_idx, role, detail, start, end, wg_id in [
            (0, CollabRoleType.chair, None, date(2025, 1, 1), None, None),
            (1, CollabRoleType.vice_chair, None, date(2025, 1, 1), None, None),
            (3, CollabRoleType.representative, "Accelerator", date(2025, 1, 1), None, None),
            (7, CollabRoleType.representative, "Experimental", date(2025, 1, 1), None, None),
            (2, CollabRoleType.deputy_representative, "Experimental", date(2025, 6, 1), None, None),
            (13, CollabRoleType.representative, "Communications", date(2025, 1, 1), None, None),
            (9, CollabRoleType.area_lead, "Target", date(2025, 3, 1), None, None),
            (6, CollabRoleType.lsg_member, None, date(2024, 6, 1), None, None),
            (5, CollabRoleType.wg_coordinator, None, date(2024, 9, 1), None, acc_wg.id),
            (12, CollabRoleType.chair, None, date(2023, 1, 1), date(2024, 12, 31), None),
        ]:
            db.add(
                CollabRole(
                    person_id=people[p_idx].id,
                    role=role,
                    detail=detail,
                    working_group_id=wg_id,
                    start_date=start,
                    end_date=end,
                )
            )
        # Administrative Institutional Contact (charter role, scoped to an
        # institution) — Fatima Hassan is staff at the second institution.
        db.add(
            CollabRole(
                person_id=people[5].id,
                role=CollabRoleType.admin_contact,
                institution_id=insts[1].id,
                start_date=date(2025, 1, 1),
            )
        )

        events = []
        for name, location, start, end in DEMO_EVENTS:
            ev = Event(name=name, location=location, start_date=start, end_date=end)
            db.add(ev)
            events.append(ev)
        db.flush()

        admin_user = db.execute(select(User).limit(1)).scalar_one_or_none()
        for title, ev_idx, ttype, tdate, sp_idx, invited, status in DEMO_TALKS:
            talk = Talk(
                title=title,
                event_id=events[ev_idx].id,
                talk_type=TalkType(ttype),
                date=tdate,
                speaker_person_id=people[sp_idx].id if sp_idx is not None else None,
                status=TalkStatus(status),
                is_invited=invited,
            )
            db.add(talk)
            db.flush()
            if status == "nominations":
                for cand in (6, 10):
                    db.add(
                        Nomination(
                            talk_id=talk.id,
                            person_id=people[cand].id,
                            nominated_by_user_id=admin_user.id if admin_user else None,
                        )
                    )

        pub = Publication(
            title="Detector Performance Studies for a 10 TeV Muon Collider",
            short_code="USMCC-WHIT-2026-001",
            pub_type=PublicationType.white_paper,
            status=PublicationStatus.collab_review,
            target_journal="arXiv",
            abstract="We present simulation studies of tracking, calorimetry, and "
            "beam-induced background rejection for a detector at a 10 TeV "
            "center-of-mass muon collider. (Fictional demo entry.)",
            author_cutoff_date=date(2026, 7, 1),
        )
        db.add(pub)
        db.flush()
        db.add(
            PublicationPerson(
                publication_id=pub.id,
                person_id=people[0].id,
                role=PublicationPersonRole.contact,
            )
        )
        snapshot = build_snapshot(db, date(2026, 7, 1))
        db.add(
            AuthorList(
                publication_id=pub.id,
                cutoff_date=date(2026, 7, 1),
                generated_by_user_id=admin_user.id if admin_user else None,
                snapshot=snapshot,
            )
        )
        db.commit()
        typer.echo(
            f"Seeded demo data: {len(DEMO_PEOPLE)} people, {len(DEMO_INSTITUTIONS)} "
            f"institutions, {len(DEMO_TALKS)} talks, 1 publication with author list."
        )


@cli.command()
def list_low_res_photos(
    min_edge: int | None = typer.Option(
        None,
        help="Longest side, in pixels, below which a photo is listed "
        "(default: the upload warning threshold)",
    ),
):
    """List active members whose stored photo is too small to look sharp on
    the public People page (issue #205), smallest first and with their
    email, so the office can ask them for a better one."""
    from app.config import get_settings
    from app.services import photos as photo_service

    threshold = min_edge or photo_service.MIN_SHARP_EDGE
    photos = Path(get_settings().photos_dir)
    rows: list[tuple[int, str]] = []
    with SessionLocal() as db:
        people = db.execute(
            select(Person)
            .where(Person.photo_file.is_not(None), Person.status == MemberStatus.active)
            .order_by(Person.family_name, Person.given_name)
        ).scalars()
        for person in people:
            path = photos / person.photo_file
            if not path.is_file():
                continue
            edge = photo_service.longest_edge(path.read_bytes())
            if edge < threshold:
                listed = "listed" if person.public_listing_consent else "not listed"
                rows.append((edge, f"{person.display_name} <{person.email}>  ({listed})"))
    rows.sort()
    for edge, line in rows:
        typer.echo(f"{edge:5d}px  {line}")
    typer.echo(f"{len(rows)} photo(s) under {threshold}px on the longest side")


# --- Direct xlsx imports (match the USMCC Google-form exports) -----------------

ORCID_RE = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])")

POSITION_MAP = {
    "faculty": CareerStage.faculty,
    "postdoc": CareerStage.postdoc,
    "graduate student": CareerStage.grad,
    "undergraduate student": CareerStage.undergrad,
    "engineer": CareerStage.engineer,
    "accelerator engineer": CareerStage.engineer,
}


def _career_stage(position: str) -> CareerStage:
    p = (position or "").strip().lower()
    if p in POSITION_MAP:
        return POSITION_MAP[p]
    if "student" in p:
        return CareerStage.grad
    if "engineer" in p:
        return CareerStage.engineer
    if "scientist" in p or "researcher" in p or "physicist" in p or "staff" in p:
        return CareerStage.staff
    return CareerStage.other


def _clean_orcid(raw) -> str | None:
    if not raw:
        return None
    m = ORCID_RE.search(str(raw))
    return m.group(1) if m else None


def _split_expertise(raw: str | None) -> tuple[str | None, str | None]:
    """Split the form's Area(s) of Expertise cell into the standard research
    areas (the form's checkbox options, matched case-insensitively) and the
    leftover hand-entered values, which become free-form topics."""
    canonical = {a.lower(): a for a in RESEARCH_AREAS}
    areas: list[str] = []
    topics: list[str] = []
    for token in re.split(r"[,;]", raw or ""):
        token = token.strip()
        if not token:
            continue
        area = canonical.get(token.lower())
        if area is not None:
            if area not in areas:
                areas.append(area)
        elif token not in topics:
            topics.append(token)
    return ", ".join(areas) or None, ", ".join(topics) or None


def _percent_time(raw) -> int | None:
    """Map the form's percent-time answer to a single integer percent for
    ``usmcc_percent``. Range answers ('0-10%', '25-49%', ...) become the
    range midpoint; plain numbers are taken as-is; anything else ('Too
    unsure to estimate here', blank) becomes None."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        # A cell *displayed* as "25%" is stored by Excel as the fraction
        # 0.25, which would silently round to 0 — scale fractions (and 1.0,
        # a formatted 100%) back to percent.
        if 0 < raw <= 1:
            raw *= 100
        pct = round(raw)
        return pct if 0 <= pct <= 100 else None
    bounds = [int(n) for n in re.findall(r"\d+", str(raw)) if int(n) <= 100][:2]
    if not bounds:
        return None
    return round(sum(bounds) / len(bounds))


def _get_or_create_institution(
    db, name: str, created_names: list[str] | None = None
) -> Institution:
    """Match case-insensitively on name or short name; otherwise create a
    minimal row held inactive for office review (issue #108). is_us keeps the
    model default (True) — non-US institutions are rare here, and the office
    reviews every import-created row."""
    name = name.strip()
    inst = db.execute(
        select(Institution).where(func.lower(Institution.name) == name.lower())
    ).scalar_one_or_none()
    if inst is None:
        inst = db.execute(
            select(Institution).where(func.lower(Institution.short_name) == name.lower())
        ).scalar_one_or_none()
    if inst is None:
        inst = Institution(name=name, is_active=False)
        db.add(inst)
        db.flush()
        if created_names is not None:
            created_names.append(name)
    return inst


@cli.command()
def import_members_xlsx(
    xlsx_path: Path = typer.Argument(..., exists=True, readable=True),
    sheet: str = typer.Option("Members", help="Worksheet name"),
    authors_from_voting: bool = typer.Option(
        True, help="Open an author period for voting members (from registration date)"
    ),
    dry_run: bool = typer.Option(False, help="Parse and report, write nothing"),
):
    """Import the USMCC membership registration spreadsheet (Google-form
    export: Timestamp, voting question, First/Middle/Last Name, Primary
    Affiliation, additional affiliations, Email, ORCID, Position, ...,
    Area(s) of Expertise, percent of research time, and — when present — the
    "Public" column, whose opt-out selections carry over to
    public_listing_consent so imported accounts keep the choice they made
    on the old system (issue #173). A Position the importer can't map to a
    career stage becomes the member's professional title (if they have
    none yet), so re-running the import backfills the titles an earlier
    import dropped (issue #205)."""
    import openpyxl

    from app.routers.people import _current_institution_is_us, _voting_eligible

    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb[sheet]
    header = [str(c or "").strip() for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]

    def col_opt(label_start: str) -> int | None:
        for i, h in enumerate(header):
            if h.lower().startswith(label_start.lower()):
                return i
        return None

    def col(label_start: str) -> int:
        i = col_opt(label_start)
        if i is None:
            raise typer.BadParameter(f"Column starting with '{label_start}' not found in sheet")
        return i

    c_ts = col("Timestamp")
    c_voting = col("According to this definition")
    c_first, c_middle, c_last = col("First Name"), col("Middle Name"), col("Last Name")
    c_primary = col("Primary Affiliation")
    # The "Any additional affiliations" column is deliberately ignored:
    # secondary institutions are out of scope for now (issue #3, first pass).
    c_email, c_orcid, c_position = col("Email"), col("ORCID"), col("Position")
    c_expertise = col("Area(s) of Expertise")
    # The office-maintained "Simplified time" column is the cleaned-up version
    # of the form's percent-of-research-time question; use it when present.
    c_percent = col_opt("Simplified time")
    if c_percent is None:
        c_percent = col_opt("What percent of your research time")
    # The old system's public-listing question ('Opt out' hid the member from
    # muoncollider.us/people; anything else listed them). Optional: older
    # exports don't have it.
    c_public = col_opt("Public")

    created = updated = skipped = 0
    created_institutions: list[str] = []
    with SessionLocal() as db:
        for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            email = str(row[c_email] or "").strip().lower()
            first = str(row[c_first] or "").strip()
            last = str(row[c_last] or "").strip()
            if not (email and first and last):
                if any(row):
                    typer.echo(f"row {i}: SKIP (missing name/email)")
                    skipped += 1
                continue
            middle = str(row[c_middle] or "").strip()
            # Collapse stray double spaces inside the cells (issue #205).
            first, middle, last = (" ".join(v.split()) for v in (first, middle, last))
            given = f"{first} {middle}".strip() if middle else first
            # A blank voting answer is NOT a voting request — only an explicit
            # answer other than "non-voting" asks for the flag (issue #58).
            voting_answer = str(row[c_voting] or "").strip().lower()
            wants_voting = bool(voting_answer) and "non-voting" not in voting_answer
            orcid = _clean_orcid(row[c_orcid])
            position = " ".join(str(row[c_position] or "").split())
            stage = _career_stage(position)
            research_areas, expertise = _split_expertise(str(row[c_expertise] or ""))
            percent = _percent_time(row[c_percent]) if c_percent is not None else None
            ts = row[c_ts]
            if isinstance(ts, datetime):
                start = ts.date()
            elif isinstance(ts, date):
                start = ts
            else:
                start = date.today()
                typer.echo(
                    f"row {i}: Timestamp {ts!r} is not a date cell, using today "
                    f"({start.isoformat()}) as the registration date"
                )

            person = db.execute(select(Person).where(Person.email == email)).scalar_one_or_none()
            if person is None and orcid:
                person = db.execute(
                    select(Person).where(Person.orcid == orcid)
                ).scalar_one_or_none()
            if person is None:
                person = Person(
                    given_name=given,
                    family_name=last,
                    preferred_name=first if middle else None,
                    email=email,
                    orcid=orcid,
                    career_stage=stage,
                    status=MemberStatus.active,
                    # Stamped below, once the affiliation is in place and the
                    # charter eligibility rules can be checked.
                    is_voting=False,
                    research_areas=research_areas,
                    expertise=expertise,
                    usmcc_percent=percent,
                )
                db.add(person)
                db.flush()
                created += 1
            else:
                person.given_name, person.family_name = given, last
                person.orcid = orcid or person.orcid
                person.career_stage = stage
                person.research_areas = research_areas or person.research_areas
                person.expertise = expertise or person.expertise
                if percent is not None:
                    person.usmcc_percent = percent
                updated += 1
            # A position the form doesn't map to a career stage ("FNAL
            # emeritus", "Executive Vice President") is kept as the member's
            # professional title so the public page can show it instead of
            # "Other" (issue #205). A title the member already set wins, so a
            # re-import backfills blanks without overwriting anyone's edit.
            if stage == CareerStage.other and position and not person.professional_title:
                person.professional_title = position[:200]
            _ensure_activation_event(db, person, start)

            # Carry the old system's public-listing selection over: an
            # explicit answer decides ('Opt out' hides, anything else lists —
            # the old site showed everyone who didn't opt out), a blank cell
            # keeps the stored value (new people keep the non-published
            # default until they answer somewhere).
            if c_public is not None:
                public_answer = str(row[c_public] or "").strip()
                if public_answer:
                    person.public_listing_consent = "opt out" not in public_answer.lower()

            primary_name = str(row[c_primary] or "").strip()
            if primary_name:
                inst = _get_or_create_institution(db, primary_name, created_institutions)
                _set_primary_affiliation(db, f"row {i}", person, inst, stage, start)

            # Stamp the voting flag only now, with the affiliation in place,
            # applying the same charter rules the API enforces: active,
            # non-student, currently at a US institution. A blank answer on a
            # re-import keeps the stored flag (still subject to the rules).
            db.flush()  # session is autoflush=False; expose the new affiliation
            voting = wants_voting if voting_answer else person.is_voting
            if voting and not (
                _voting_eligible(person.status, person.career_stage)
                and _current_institution_is_us(db, person.id)
            ):
                typer.echo(
                    f"row {i}: voting flag dropped (requires an active, "
                    "non-student member at a US institution)"
                )
                voting = False
            person.is_voting = voting

            if authors_from_voting and voting:
                has_period = db.execute(
                    select(AuthorPeriod).where(
                        AuthorPeriod.person_id == person.id,
                        AuthorPeriod.end_date.is_(None),
                    )
                ).scalar_one_or_none()
                if has_period is None:
                    db.add(AuthorPeriod(person_id=person.id, start_date=start))

            # The session is autoflush=False: flush so the dedup SELECTs above
            # see this row's pending inserts when the same person appears twice
            # in one file.
            db.flush()

        if created_institutions:
            typer.echo(
                f"Created {len(created_institutions)} institution(s), held inactive "
                "for office review (fill in details and activate them):"
            )
            for name in created_institutions:
                typer.echo(f"  - {name}")
        if dry_run:
            db.rollback()
            typer.echo(f"DRY RUN — would create {created}, update {updated}, skip {skipped}")
        else:
            db.commit()
            typer.echo(f"Imported: {created} created, {updated} updated, {skipped} skipped")


@cli.command()
def import_talks_xlsx(
    xlsx_path: Path = typer.Argument(..., exists=True, readable=True),
    sheet: str = typer.Option("Assigned Talks", help="Worksheet name"),
    dry_run: bool = typer.Option(False, help="Parse and report, write nothing"),
):
    """Import the Conferences_and_Speakers spreadsheet (columns: Date,
    Conference, Topic, Name, Plenary/Parallel, Invited/Contributed, URL,
    Notes). Creates events by conference name and matches speakers to
    people by full name."""
    import openpyxl

    from app.models import Event, Talk, TalkStatus, TalkType

    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb[sheet]

    with SessionLocal() as db:
        people = db.execute(select(Person)).scalars().all()
        by_name: dict[str, Person] = {}
        for p in people:
            by_name[f"{p.given_name} {p.family_name}".lower()] = p
            first = p.given_name.split()[0] if p.given_name else ""
            by_name.setdefault(f"{first} {p.family_name}".lower(), p)
            if p.preferred_name:
                by_name.setdefault(f"{p.preferred_name} {p.family_name}".lower(), p)

        events: dict[str, Event] = {}
        created = unmatched = skipped = 0
        for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            when, conf, topic, name = row[0], row[1], row[2], row[3]
            if not (topic or name):
                continue
            title = str(topic or "(untitled)").strip()
            conf_name = str(conf or "").strip()
            talk_date = when.date() if hasattr(when, "date") else None
            plenary = "plenary" in str(row[4] or "").lower()
            invited = "invited" in str(row[5] or "").lower()
            url = str(row[6] or "").strip()
            notes = str(row[7] or "").strip()

            event = None
            if conf_name:
                if conf_name not in events:
                    existing = db.execute(
                        select(Event).where(Event.name == conf_name)
                    ).scalar_one_or_none()
                    events[conf_name] = existing or Event(name=conf_name)
                    if existing is None:
                        db.add(events[conf_name])
                        db.flush()
                event = events[conf_name]

            speaker = by_name.get(str(name or "").strip().lower())
            extra_notes = []
            if url:
                extra_notes.append(url)
            if notes:
                extra_notes.append(notes)
            if speaker is None and name:
                unmatched += 1
                extra_notes.append(f"speaker (unmatched): {name}")

            # Skip exact duplicates on re-import.
            dupe = db.execute(
                select(Talk).where(
                    Talk.title == title,
                    Talk.event_id == (event.id if event else None),
                    Talk.date == talk_date,
                )
            ).scalar_one_or_none()
            if dupe:
                skipped += 1
                continue

            db.add(
                Talk(
                    title=title,
                    event_id=event.id if event else None,
                    talk_type=TalkType.plenary if plenary else TalkType.parallel,
                    date=talk_date,
                    speaker_person_id=speaker.id if speaker else None,
                    status=TalkStatus.given if talk_date and talk_date <= date.today() else TalkStatus.assigned,
                    is_invited=invited,
                    notes="\n".join(extra_notes) or None,
                )
            )
            created += 1
            # The session is autoflush=False: flush so the duplicate SELECT
            # above sees this talk when the same row appears twice in one file.
            db.flush()

        if dry_run:
            db.rollback()
            typer.echo(
                f"DRY RUN — would create {created} talks "
                f"({unmatched} unmatched speakers, {skipped} duplicates skipped)"
            )
        else:
            db.commit()
            typer.echo(
                f"Imported {created} talks ({unmatched} speakers unmatched — "
                f"kept in notes; {skipped} duplicates skipped)"
            )


# --- Photo imports ---------------------------------------------------------------

DRIVE_ID_RE = re.compile(r"(?:id=|/d/)([-\w]{20,})")
IMAGE_EXTS = {".jpg": ".jpg", ".jpeg": ".jpg", ".png": ".png", ".webp": ".webp", ".gif": ".gif"}
CONTENT_EXTS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _fold_name(s: str) -> str:
    """Lowercase and keep only ASCII letters/digits, with accents folded to
    their base letter, so 'AaronDominguez', 'IMG_1234 - Jane Doe' and
    "Gardner-O'Kearny" all compare on the same footing."""
    decomposed = unicodedata.normalize("NFKD", s)
    return "".join(c for c in decomposed.lower() if c.isascii() and c.isalnum())


def _photos_dir() -> Path:
    from app.config import get_settings

    d = Path(get_settings().photos_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_photo(db, person: Person, content: bytes) -> None:
    """Normalize (issue #137) and store a photo. Raises
    app.services.photos.InvalidImageError on undecodable input."""
    from datetime import datetime, timezone

    from app.services import photos as photo_service

    content = photo_service.optimize(content)
    name = f"{person.id}-{int(datetime.now(timezone.utc).timestamp())}{photo_service.EXT}"
    (_photos_dir() / name).write_bytes(content)
    old = person.photo_file
    person.photo_file = name
    db.flush()
    if old and old != name and (_photos_dir() / old).is_file():
        (_photos_dir() / old).unlink()


@cli.command()
def import_photos_xlsx(
    xlsx_path: Path = typer.Argument(..., exists=True, readable=True),
    sheet: str = typer.Option("Members", help="Worksheet name"),
    overwrite: bool = typer.Option(False, help="Replace photos that already exist"),
):
    """Download the member photos linked in the registration spreadsheet's
    'Photo link' column (Google Drive links).

    NOTE: Google-Form uploads are often restricted to the form owner. Links
    that are not shared 'anyone with the link' will fail here — download
    those from your Drive and use import-photos-dir instead."""
    import httpx
    import openpyxl

    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb[sheet]
    header = [str(c or "").strip() for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    try:
        c_email = next(i for i, h in enumerate(header) if h.lower().startswith("email"))
        c_photo = next(i for i, h in enumerate(header) if h.lower().startswith("photo"))
    except StopIteration:
        raise typer.BadParameter("Email / Photo link columns not found")

    ok = skipped = failed = 0
    failures: list[str] = []
    with SessionLocal() as db, httpx.Client(follow_redirects=True, timeout=30) as client:
        for row in ws.iter_rows(min_row=2, values_only=True):
            email = str(row[c_email] or "").strip().lower()
            link = str(row[c_photo] or "").strip()
            if not (email and link):
                continue
            person = db.execute(select(Person).where(Person.email == email)).scalar_one_or_none()
            if person is None:
                failures.append(f"{email}: not in database")
                failed += 1
                continue
            if person.photo_file and not overwrite:
                skipped += 1
                continue
            m = DRIVE_ID_RE.search(link)
            url = (
                f"https://drive.google.com/uc?export=download&id={m.group(1)}"
                if m
                else link
            )
            try:
                resp = client.get(url)
                ctype = resp.headers.get("content-type", "").split(";")[0].strip()
                if resp.status_code != 200 or ctype not in CONTENT_EXTS:
                    # Large-file interstitial: retry via usercontent endpoint.
                    if m and "text/html" in ctype:
                        resp = client.get(
                            "https://drive.usercontent.google.com/download",
                            params={"id": m.group(1), "export": "download", "confirm": "t"},
                        )
                        ctype = resp.headers.get("content-type", "").split(";")[0].strip()
                if resp.status_code != 200 or ctype not in CONTENT_EXTS:
                    failures.append(
                        f"{person.given_name} {person.family_name}: got {resp.status_code} "
                        f"{ctype or 'unknown type'} (probably not shared publicly)"
                    )
                    failed += 1
                    continue
                _save_photo(db, person, resp.content)
                ok += 1
            except (httpx.HTTPError, InvalidImageError) as exc:
                failures.append(f"{person.given_name} {person.family_name}: {exc}")
                failed += 1
        db.commit()

    typer.echo(f"Photos: {ok} downloaded, {skipped} already present, {failed} failed")
    if failures:
        typer.echo("\nFailed (fix sharing, or bulk-download from Drive and run import-photos-dir):")
        for f in failures:
            typer.echo(f"  - {f}")


@cli.command()
def import_photos_dir(
    dir_path: Path = typer.Argument(..., exists=True, file_okay=False),
    overwrite: bool = typer.Option(False, help="Replace photos that already exist"),
):
    """Import photos from a directory, matching people by name in the file
    name. Matching ignores case, spacing, punctuation, and accents, so
    'IMG_1234 - Jane Doe.jpg', 'JaneDoe.jpg' and 'jane_doe.png' all work.
    Unmatched files are listed at the end."""
    ok = skipped = 0
    unmatched: list[str] = []
    with SessionLocal() as db:
        people = db.execute(select(Person)).scalars().all()
        # All name variants, longest first so "Mary Jane Smith" wins over "Jane Smith".
        variants: list[tuple[str, Person]] = []
        for p in people:
            names = {
                f"{p.given_name} {p.family_name}",
                f"{p.given_name.split()[0]} {p.family_name}" if p.given_name else "",
                f"{p.preferred_name} {p.family_name}" if p.preferred_name else "",
            }
            variants.extend((_fold_name(n), p) for n in names if n)
        variants = [(n, p) for n, p in variants if n]
        variants.sort(key=lambda v: -len(v[0]))

        for path in sorted(dir_path.iterdir()):
            ext = IMAGE_EXTS.get(path.suffix.lower())
            if not path.is_file() or ext is None:
                continue
            stem = _fold_name(path.stem)
            person = next((p for n, p in variants if n in stem), None)
            if person is None:
                unmatched.append(path.name)
                continue
            if person.photo_file and not overwrite:
                skipped += 1
                continue
            try:
                _save_photo(db, person, path.read_bytes())
            except InvalidImageError:
                unmatched.append(f"{path.name} (not a decodable image)")
                continue
            ok += 1
        db.commit()

    typer.echo(f"Photos: {ok} imported, {skipped} already present, {len(unmatched)} unmatched")
    for name in unmatched:
        typer.echo(f"  unmatched: {name}")


@cli.command()
def optimize_photos(
    redo_webp: bool = typer.Option(
        False, help="Also re-encode photos that are already .webp"
    ),
):
    """Re-encode existing member photos to the normalized format (issue #137):
    WebP, longest edge capped, metadata stripped. Photos uploaded before the
    normalization landed keep their original bytes until this runs."""
    done = skipped = failed = 0
    before_bytes = after_bytes = 0
    with SessionLocal() as db:
        people = db.execute(select(Person).where(Person.photo_file.isnot(None))).scalars().all()
        for person in people:
            path = _photos_dir() / person.photo_file
            if not path.is_file():
                typer.echo(f"  missing file for {person.given_name} {person.family_name}: {person.photo_file}")
                failed += 1
                continue
            if path.suffix == ".webp" and not redo_webp:
                skipped += 1
                continue
            original = path.read_bytes()
            try:
                _save_photo(db, person, original)
            except InvalidImageError as exc:
                typer.echo(f"  failed for {person.given_name} {person.family_name}: {exc}")
                failed += 1
                continue
            before_bytes += len(original)
            after_bytes += (_photos_dir() / person.photo_file).stat().st_size
            done += 1
        db.commit()

    typer.echo(
        f"Photos: {done} re-encoded ({before_bytes / 1e6:.1f} MB -> {after_bytes / 1e6:.1f} MB), "
        f"{skipped} already optimized, {failed} failed"
    )


if __name__ == "__main__":
    cli()
