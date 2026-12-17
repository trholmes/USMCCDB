import base64
import binascii
import re
from datetime import UTC, datetime, date, timedelta
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse
from sqlalchemy import Date, case, cast, func, null, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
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
    WorkingGroupMember,
)
from app.models.membership import PUBLIC_POSITION_ROLES, RESEARCH_AREAS
from app.schemas.membership import (
    AffiliationCreate,
    AffiliationOut,
    AffiliationUpdate,
    AuthorPeriodCreate,
    AuthorPeriodOut,
    AuthorPeriodUpdate,
    InstitutionChange,
    SecondaryAffiliationAdd,
    InstitutionRef,
    LabelCount,
    LeadershipPositionPublic,
    MembershipEventOut,
    MemberStats,
    PersonRegistration,
    PersonOut,
    PersonPublic,
    PersonPublicRef,
    PersonPublicStats,
    PersonSummary,
    PhotoUploadOut,
    PersonUpdate,
    RegistrationAck,
    StatusChange,
    WorkingGroupRef,
    MonthCount,
)
from app.config import get_settings
from app.ratelimit import enforce, registration_limiter
from app.security import (
    actor_id,
    actor_of,
    clear_orcid_registration_cookie,
    get_current_user,
    get_optional_user,
    is_admin_contact_for,
    is_office,
    read_orcid_registration,
    require_admin,
    require_office,
)
from app.services import alert_log, notifications
from app.services import photos as photo_service
from app.services import website

PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_PHOTO_BYTES = 10 * 1024 * 1024
# Inline (base64) photo on the registration form; the form downsizes before
# sending, so this is generous.
MAX_REGISTRATION_PHOTO_BYTES = 3 * 1024 * 1024
PHOTO_CHUNK_BYTES = 1024 * 1024


def _photo_signature_ok(content_type: str, head: bytes) -> bool:
    # The client-declared Content-Type is not trusted; the file must open
    # with the magic bytes of the format it claims to be.
    if content_type == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    if content_type == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if content_type == "image/gif":
        return head[:6] in (b"GIF87a", b"GIF89a")
    return False

router = APIRouter(prefix="/people", tags=["membership"])

# Fields a member may edit on their own profile. orcid is NOT self-editable:
# the ORCID sign-in auto-link trusts Person.orcid, so a self-asserted iD
# would let a member capture someone else's first ORCID sign-in — iDs are
# set only by an authenticated ORCID sign-in or by the office.
SELF_EDITABLE = {
    "preferred_name",
    "email",
    "career_stage",
    "professional_title",
    "usmcc_percent",
    "research_areas",
    "expertise",
    "is_voting",
    "public_listing_consent",
    "grant_number",
    "acknowledgement_text",
}
# Charter institutional info an Administrative Institutional Contact may keep
# up to date for people currently at their institution: the position (career
# stage, with the free text behind "other") and research time.
ADMIN_CONTACT_EDITABLE = {
    "career_stage",
    "professional_title",
    "usmcc_percent",
}
# Statuses a member may set on themselves — both as the target AND as the
# current status: pending/rejected people cannot self-service at all
# (moderation states stay office-controlled).
SELF_SETTABLE_STATUSES = {MemberStatus.active, MemberStatus.inactive, MemberStatus.alumni}
# Career stages considered "students" — not eligible for voting membership.
STUDENT_STAGES = {CareerStage.undergrad, CareerStage.grad}
# Person columns that are NOT NULL in the DB; explicit JSON nulls must be
# rejected up front or they surface as a 500 at commit.
NON_NULLABLE_FIELDS = {
    "given_name",
    "family_name",
    "email",
    "career_stage",
    "is_voting",
    "advisor_approved",
    "public_listing_consent",
}


def _voting_eligible(status: MemberStatus, career_stage: CareerStage) -> bool:
    """Voting membership may be held only while active and not a student."""
    return status == MemberStatus.active and career_stage not in STUDENT_STAGES


def _current_institution_is_us(db: Session, person_id: int) -> bool:
    """Voting also requires a current primary affiliation at a US
    institution (only people currently affiliated with US institutions are
    eligible to vote)."""
    affil = _open_primary(db, person_id)
    return affil is not None and affil.institution.is_us


def _get_person(db: Session, person_id: int) -> Person:
    person = db.get(Person, person_id)
    if person is None:
        raise HTTPException(404, "Person not found")
    return person


def _require_self_or_office(user: User, person_id: int, action: str) -> None:
    if not (is_office(user) or user.person_id == person_id):
        raise HTTPException(403, f"You can only {action} your own profile")


def _validate_entered_date(entered: date, label: str) -> None:
    """Sanity-bound member-entered dates: backdating is a feature, but the
    future and the deep past are not. One day of slack covers users whose
    local calendar is ahead of UTC."""
    if entered > datetime.now(UTC).date() + timedelta(days=1):
        raise HTTPException(422, f"{label} cannot be in the future")
    if entered < date(1900, 1, 1):
        raise HTTPException(422, f"{label} is unreasonably far in the past")


def _resolve_institution_id(
    db: Session,
    institution_id: int | None,
    institution_name: str | None,
    institution_is_us: bool | None,
) -> int:
    """Return a valid institution id, creating an inactive entry from free
    text (office reviews new entries) when no id was given. The proposer must
    declare the new institution US or non-US — `is_us` gates voting
    eligibility, so it is never defaulted (issue #56)."""
    if institution_id is None:
        name = (institution_name or "").strip()
        if not name:
            raise HTTPException(422, "Provide institution_id or institution_name")
        # Free text that exactly names an existing institution (case-
        # insensitively, by name or short name) links to it instead of
        # creating a duplicate the office would have to merge (issue #105);
        # the stored row's is_us wins over the registrant's declaration.
        existing = db.execute(
            select(Institution).where(func.lower(Institution.name) == name.lower())
        ).scalar_one_or_none() or db.execute(
            select(Institution).where(func.lower(Institution.short_name) == name.lower())
        ).scalar_one_or_none()
        if existing is not None:
            return existing.id
        if institution_is_us is None:  # schema validators enforce this already
            raise HTTPException(422, "Specify whether the new institution is US-based")
        inst = Institution(
            name=name,
            is_us=institution_is_us,
            # Explicit SQL NULL: a plain None would be overridden by the
            # column's "USA" default, mislabeling a declared non-US entry.
            country="USA" if institution_is_us else null(),
            is_active=False,  # office reviews
        )
        db.add(inst)
        db.flush()
        return inst.id
    if db.get(Institution, institution_id) is None:
        raise HTTPException(404, "institution_id not found")
    return institution_id


def _open_primary(db: Session, person_id: int) -> Affiliation | None:
    return db.execute(
        select(Affiliation).where(
            Affiliation.person_id == person_id,
            Affiliation.is_primary.is_(True),
            Affiliation.end_date.is_(None),
        )
    ).scalar_one_or_none()


def _close_primary(db: Session, affil: Affiliation, move_date: date) -> None:
    """Close an open primary affiliation so a new one starting on move_date
    can be opened. The old affiliation ends ON the move date (issue #67):
    date ranges are inclusive on both ends, so the person carries both
    affiliations on the transition day and an author list cut exactly on the
    move date shows both institutions. A same-day move deletes the superseded
    row instead — a correction, not a move."""
    if move_date < affil.start_date:
        raise HTTPException(
            400,
            "Start date must be on or after the current affiliation "
            f"start date ({affil.start_date.isoformat()})",
        )
    if move_date == affil.start_date:
        db.delete(affil)
        # Flush now: the unit of work runs INSERTs before DELETEs, so the
        # replacement open-primary row would otherwise trip the
        # uq_one_open_primary_affiliation index while this row still exists.
        db.flush()
    else:
        affil.end_date = move_date


def _registration_ack() -> RegistrationAck:
    """The one answer non-office registration gets, duplicate or not."""
    return RegistrationAck(
        detail="Registration received — pending review by the USMCC office."
    )


@router.post("/register", status_code=201)
def register(
    body: PersonRegistration,
    background: BackgroundTasks,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    registrant: User | None = Depends(get_optional_user),
) -> PersonSummary | RegistrationAck:
    """Public membership registration; creates a pending person record and
    notifies everyone who can approve it. After an ORCID sign-in that
    matched no record, the authenticated iD waits in a signed cookie (see
    /auth/orcid/callback): the record is created with that iD and a login
    is created alongside it — nothing exists until the form is submitted.

    Non-office callers always get the same neutral acknowledgement: a
    submission matching an existing record creates nothing and is reported
    to the office instead — distinct duplicate errors would let anonymous
    callers probe which emails belong to members (issue #62). Office/admin
    callers keep the informative 409 and the created record. The form takes
    no ORCID iD: an iD reaches a person record only through an authenticated
    ORCID sign-in or office entry, never as a self-asserted claim."""
    office_caller = registrant is not None and is_office(registrant)
    if not office_caller:
        enforce(registration_limiter(), request)

    email = body.email.lower()
    # Validate the optional photo up front so a bad one fails the request
    # before any record is created.
    photo_bytes = _decode_registration_photo(body.photo) if body.photo else None

    # An ORCID newcomer's authenticated iD (None for the plain form and for
    # office entry). The cookie is single-use: cleared whichever way this
    # ends, so a resubmission cannot create a second login.
    pending_orcid = read_orcid_registration(request) if not office_caller else None
    orcid_id = pending_orcid["orcid"] if pending_orcid else None
    if pending_orcid:
        clear_orcid_registration_cookie(response)

    clash = db.execute(select(Person).where(Person.email == email)).scalar_one_or_none()
    if clash is None and orcid_id is not None:
        # The iD reached a record (or a login) since the sign-in — the
        # office set it, or this is a resubmitted form. Same neutral answer
        # and the office hears about it.
        clash = db.execute(select(Person).where(Person.orcid == orcid_id)).scalar_one_or_none()
        if clash is None:
            login = db.execute(select(User).where(User.orcid == orcid_id)).scalar_one_or_none()
            if login is not None and login.person_id is not None:
                clash = db.get(Person, login.person_id)
    if clash is not None:
        if office_caller:
            raise HTTPException(409, "A record with this email already exists")
        notifications.queue(
            background,
            notifications.registration_duplicate(
                db, clash, f"{body.given_name} {body.family_name}", email
            ),
        )
        # Nothing was created, so nothing for the panel to query: the ledger
        # carries the alert until the office marks it handled (issue #215).
        alert_log.raise_alert(
            db,
            alert_log.Item(
                "duplicate_registration",
                f"{clash.id}:{email.lower()}",
                f"{body.given_name} {body.family_name} <{email}> matched the existing "
                f"record of {clash.display_name}",
                person_id=clash.id,
            ),
        )
        db.commit()
        return _registration_ack()

    # Students join with their advisor's blessing: the form requires the
    # confirmation, and the API refuses a student registration without it.
    if body.career_stage in STUDENT_STAGES and not body.advisor_approved:
        raise HTTPException(
            422,
            "Students must confirm that their advisor has approved them joining "
            "the USMCC.",
        )

    # Charter voting rules are checked at registration so a registrant cannot
    # self-grant voting membership (issue #51): the question stays on the
    # form, but a "yes" that the other answers forbid is rejected so the
    # registrant can fix the form.
    if body.is_voting:
        if body.career_stage in STUDENT_STAGES:
            raise HTTPException(
                422,
                "Voting membership requires a non-student member (not an "
                "undergrad or grad student) — either update your position or "
                "register as a non-voting member.",
            )
        if body.institution_id is not None:
            inst = db.get(Institution, body.institution_id)
            if inst is None:
                raise HTTPException(404, "institution_id not found")
            institution_is_us = inst.is_us
        else:
            # A free-text institution carries the registrant's own US /
            # non-US declaration (required alongside institution_name);
            # activation re-validates (see change_status).
            institution_is_us = bool((body.institution_name or "").strip()) and bool(
                body.institution_is_us
            )
        if not institution_is_us:
            raise HTTPException(
                422,
                "Voting membership requires a US institution — either enter "
                "your US institution or register as a non-voting member.",
            )

    person = Person(
        given_name=body.given_name,
        middle_name=body.middle_name,
        family_name=body.family_name,
        preferred_name=body.preferred_name,
        email=email,
        # Only ever the iD an ORCID sign-in authenticated — never typed.
        orcid=orcid_id,
        career_stage=body.career_stage,
        # The free-text position only accompanies the "other" stage.
        professional_title=(
            body.professional_title if body.career_stage == CareerStage.other else None
        ),
        usmcc_percent=body.usmcc_percent,
        status=MemberStatus.pending,
        is_voting=body.is_voting,
        advisor_approved=body.advisor_approved,
        public_listing_consent=body.public_listing_consent,
        research_areas=body.research_areas,
        expertise=body.expertise,
        notes=body.notes,
    )
    db.add(person)
    db.flush()
    db.add(MembershipEvent(person_id=person.id, from_status=None, to_status="pending"))
    if orcid_id is not None:
        # The sign-in's login, created with the record it belongs to. A
        # member login whose person is pending gets no access until the
        # registration is approved (membership_block_reason).
        login = db.execute(select(User).where(User.orcid == orcid_id)).scalar_one_or_none()
        if login is None:
            db.add(User(orcid=orcid_id, person_id=person.id, role=UserRole.member))
        else:
            login.person_id = person.id  # a parked conflict login, now resolved

    if body.institution_id is not None or (body.institution_name or "").strip():
        institution_id = _resolve_institution_id(
            db, body.institution_id, body.institution_name, body.institution_is_us
        )
        db.add(
            Affiliation(
                person_id=person.id,
                institution_id=institution_id,
                is_primary=True,
                career_stage=body.career_stage,
                start_date=datetime.now(UTC).date(),
            )
        )

    if photo_bytes is not None:
        _store_photo(person, photo_bytes)

    db.flush()  # sessions don't autoflush — the notification queries need the rows
    notifications.queue(background, notifications.registration_submitted(db, person))
    db.commit()
    db.refresh(person)
    if office_caller:
        return PersonSummary.model_validate(person)
    return _registration_ack()


# Declared before any /{person_id} route so "public" is never parsed as an id.
@router.get("/public")
def list_people_public(db: Session = Depends(get_db)) -> list[PersonPublic]:
    """Unauthenticated: the active members who consented to public listing,
    for the muoncollider.us/people page (issue #173). Name, career stage,
    research areas, current primary institution, ORCID iD and whether the
    public photo endpoint has a photo — never email, voting flag, status or
    anything else internal."""
    stmt = (
        select(Person)
        .options(selectinload(Person.affiliations).selectinload(Affiliation.institution))
        .where(
            Person.status == MemberStatus.active,
            Person.public_listing_consent.is_(True),
        )
        .order_by(Person.family_name, Person.given_name)
    )
    out = []
    for p in db.execute(stmt).scalars().unique().all():
        primary = next(
            (a for a in p.affiliations if a.is_primary and a.end_date is None), None
        )
        inst = primary.institution if primary is not None else None
        out.append(
            PersonPublic(
                id=p.id,
                name=p.display_name,
                career_stage=p.career_stage,
                professional_title=p.professional_title,
                research_areas=p.research_areas,
                institution=inst.name if inst is not None else None,
                institution_short=(inst.short_name or inst.name) if inst is not None else None,
                orcid=p.orcid,
                has_photo=bool(p.photo_file),
            )
        )
    return out


def _public_ref(p: Person) -> PersonPublicRef:
    primary = next((a for a in p.affiliations if a.is_primary and a.end_date is None), None)
    inst = primary.institution if primary is not None else None
    return PersonPublicRef(
        id=p.id,
        name=p.display_name,
        institution=inst.name if inst is not None else None,
        institution_short=(inst.short_name or inst.name) if inst is not None else None,
        # The photo endpoint serves only with public-listing consent.
        has_photo=bool(p.photo_file and p.public_listing_consent),
    )


@router.get("/public/leadership")
def list_leadership_public(db: Session = Depends(get_db)) -> list[LeadershipPositionPublic]:
    """Unauthenticated: the collaboration's current leadership positions and
    their holders, for the muoncollider.us org chart (issue #204). Holding a
    collaboration office is public record, so every active member in a
    current position is listed by name and institution; their photo is
    served by GET /people/public/{id}/photo only with their public-listing
    consent (has_photo says whether it will be). Administrative
    Institutional Contacts are not an office and are left out. Ordered by
    role (chair first), then qualifier, then holder's name."""
    today = date.today()
    stmt = (
        select(CollabRole)
        .join(Person, Person.id == CollabRole.person_id)
        .options(
            selectinload(CollabRole.person)
            .selectinload(Person.affiliations)
            .selectinload(Affiliation.institution),
            selectinload(CollabRole.working_group),
            selectinload(CollabRole.institution),
        )
        .where(
            Person.status == MemberStatus.active,
            CollabRole.role.in_(PUBLIC_POSITION_ROLES),
            CollabRole.start_date <= today,
            or_(CollabRole.end_date.is_(None), CollabRole.end_date >= today),
        )
    )
    rank = {r: i for i, r in enumerate(CollabRoleType)}
    roles = sorted(
        db.execute(stmt).scalars().unique().all(),
        key=lambda r: (
            rank[r.role],
            r.detail or "",
            r.working_group.name if r.working_group else "",
            r.person.family_name,
            r.person.given_name,
        ),
    )
    return [
        LeadershipPositionPublic(
            id=r.id,
            role=r.role,
            detail=r.detail,
            title=r.title,
            working_group=r.working_group.name if r.working_group else None,
            working_group_slug=r.working_group.slug if r.working_group else None,
            institution=r.institution.name if r.institution else None,
            start_date=r.start_date,
            end_date=r.end_date,
            person=_public_ref(r.person),
        )
        for r in roles
    ]


@router.get("/public/stats")
def public_member_stats(db: Session = Depends(get_db)) -> PersonPublicStats:
    """Unauthenticated, anonymous aggregates over ALL active members for the
    public page's membership charts. Unlike the /public listing, this counts
    members who opted out of public listing too — the consent covers their
    name and photo, not their presence in a headcount."""
    rows = db.execute(
        select(Person.career_stage, Person.research_areas).where(
            Person.status == MemberStatus.active
        )
    ).all()
    by_stage: dict[str, int] = {}
    by_area: dict[str, int] = {}
    for stage, areas_raw in rows:
        by_stage[stage.value] = by_stage.get(stage.value, 0) + 1
        areas = [a.strip() for a in (areas_raw or "").split(",") if a.strip()]
        if len(areas) > 1:
            by_area["Multiple"] = by_area.get("Multiple", 0) + 1
        elif areas:
            by_area[areas[0]] = by_area.get(areas[0], 0) + 1
    return PersonPublicStats(
        total=len(rows), by_career_stage=by_stage, by_research_area=by_area
    )


@router.get("/public/{person_id}/photo")
def get_photo_public(person_id: int, db: Session = Depends(get_db)) -> FileResponse:
    """Unauthenticated member photo for the public people page. The photo is
    covered by the same public-listing consent as the name, so it is served
    only while the person is active and consenting — plain 404 otherwise, so
    the response never reveals whether the id exists."""
    person = db.get(Person, person_id)
    if (
        person is None
        or person.status != MemberStatus.active
        or not person.public_listing_consent
        or not person.photo_file
    ):
        raise HTTPException(404, "No photo")
    # Only as large as the website's cards render it (issue #205).
    path = photo_service.public_variant(Path(get_settings().photos_dir), person.photo_file)
    if path is None:
        raise HTTPException(404, "No photo")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})


@router.get("")
def list_people(
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
    status: MemberStatus | None = None,
    career_stage: CareerStage | None = None,
    institution_id: int | None = None,
    former: bool = Query(
        default=False,
        description="with institution_id: list past members (every affiliation "
        "there ended) instead of current ones, with their latest period there",
    ),
    working_group_id: int | None = None,
    research_area: str | None = Query(default=None, description="standard research area name"),
    is_voting: bool | None = None,
    q: str | None = Query(default=None, description="name/email search"),
) -> list[PersonSummary]:
    stmt = (
        select(Person)
        .options(selectinload(Person.affiliations).selectinload(Affiliation.institution))
        .order_by(Person.family_name, Person.given_name)
    )
    if status is not None:
        stmt = stmt.where(Person.status == status)
    if career_stage is not None:
        stmt = stmt.where(Person.career_stage == career_stage)
    if research_area is not None:
        # research_areas holds a comma-separated subset of RESEARCH_AREAS
        # (normalized on write); match the canonical name case-insensitively.
        canonical = {a.lower(): a for a in RESEARCH_AREAS}.get(research_area.strip().lower())
        if canonical is None:
            raise HTTPException(
                422, f"Unknown research area; allowed: {', '.join(RESEARCH_AREAS)}"
            )
        stmt = stmt.where(Person.research_areas.ilike(f"%{canonical}%"))
    if is_voting is not None:
        stmt = stmt.where(Person.is_voting.is_(is_voting))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                Person.given_name.ilike(like),
                Person.family_name.ilike(like),
                Person.preferred_name.ilike(like),
                Person.email.ilike(like),
            )
        )
    if institution_id is not None:
        if former:
            # Past members: at least one ended affiliation there and no open
            # one (someone still there with a second, closed row isn't past).
            ended_here = (
                select(Affiliation.id)
                .where(
                    Affiliation.person_id == Person.id,
                    Affiliation.institution_id == institution_id,
                    Affiliation.end_date.isnot(None),
                )
                .exists()
            )
            open_here = (
                select(Affiliation.id)
                .where(
                    Affiliation.person_id == Person.id,
                    Affiliation.institution_id == institution_id,
                    Affiliation.end_date.is_(None),
                )
                .exists()
            )
            stmt = stmt.where(ended_here, ~open_here)
        else:
            stmt = stmt.join(Affiliation).where(
                Affiliation.institution_id == institution_id,
                Affiliation.end_date.is_(None),
            )
    if working_group_id is not None:
        stmt = stmt.join(WorkingGroupMember).where(
            WorkingGroupMember.working_group_id == working_group_id
        )
    people = db.execute(stmt).scalars().unique().all()
    out = []
    for p in people:
        row = PersonSummary.model_validate(p)
        primary = next(
            (a for a in p.affiliations if a.is_primary and a.end_date is None), None
        )
        if primary is not None:
            row.primary_institution = InstitutionRef.model_validate(primary.institution)
        if institution_id is not None and former:
            last = max(
                (a for a in p.affiliations if a.institution_id == institution_id and a.end_date),
                key=lambda a: a.end_date,
            )
            row.affiliation_start, row.affiliation_end = last.start_date, last.end_date
        out.append(row)
    return out


@router.get("/{person_id}")
def get_person(
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PersonOut:
    person = db.execute(
        select(Person)
        .options(
            selectinload(Person.affiliations).selectinload(Affiliation.institution),
            selectinload(Person.author_periods),
            selectinload(Person.wg_memberships).selectinload(WorkingGroupMember.working_group),
        )
        .where(Person.id == person_id)
    ).scalar_one_or_none()
    if person is None:
        raise HTTPException(404, "Person not found")
    out = PersonOut.model_validate(person)
    if not is_office(user):
        # Notes are office-internal annotations (same policy as membership-
        # event notes in list_events) — hidden from members, including the
        # person themselves.
        out.notes = None
    out.working_groups = sorted(
        (WorkingGroupRef.model_validate(m.working_group) for m in person.wg_memberships),
        key=lambda w: w.name.lower(),
    )
    return out


@router.patch("/{person_id}")
def update_person(
    person_id: int,
    body: PersonUpdate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PersonOut:
    person = _get_person(db, person_id)
    changes = body.model_dump(exclude_unset=True)
    # Explicit nulls on NOT NULL columns would only fail at commit (500).
    for field in NON_NULLABLE_FIELDS & set(changes):
        if changes[field] is None:
            raise HTTPException(422, f"{field} cannot be null")
    if not is_office(user):
        if user.person_id == person_id:
            illegal = set(changes) - SELF_EDITABLE
            if illegal:
                raise HTTPException(403, f"Members cannot edit: {', '.join(sorted(illegal))}")
        elif is_admin_contact_for(db, user, person_id):
            # Administrative Institutional Contacts keep the charter
            # institutional info of the people at their institution current.
            illegal = set(changes) - ADMIN_CONTACT_EDITABLE
            if illegal:
                raise HTTPException(
                    403,
                    "Administrative contacts may only update: "
                    f"{', '.join(sorted(ADMIN_CONTACT_EDITABLE))}",
                )
        else:
            raise HTTPException(403, "You can only edit your own profile")
    # Voting requires an active, non-student member — for every actor, but
    # only checked when the request touches the fields involved, so unrelated
    # edits are never blocked by pre-existing state.
    if "is_voting" in changes or "career_stage" in changes:
        resulting_voting = changes.get("is_voting", person.is_voting)
        resulting_stage = changes.get("career_stage", person.career_stage)
        if resulting_voting and not _voting_eligible(person.status, resulting_stage):
            raise HTTPException(
                422,
                "Voting membership requires an active, non-student member "
                "(not undergrad or grad student).",
            )
        # The US-institution requirement is checked only when the flag itself
        # is being set, so a stage edit is never blocked by affiliation state.
        if "is_voting" in changes and resulting_voting and not _current_institution_is_us(
            db, person_id
        ):
            raise HTTPException(
                422,
                "Voting membership requires a current primary affiliation "
                "with a US institution.",
            )
    if "email" in changes:
        existing = db.execute(
            select(Person).where(Person.email == changes["email"], Person.id != person_id)
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(409, "Email already in use")
    if changes.get("orcid"):
        existing = db.execute(
            select(Person).where(Person.orcid == changes["orcid"], Person.id != person_id)
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(409, "ORCID iD already in use")
    for field, value in changes.items():
        setattr(person, field, value)
    # The free-text position belongs to the "other" stage only: picking a
    # listed stage drops it, so it never lingers behind the picker.
    if person.career_stage != CareerStage.other:
        person.professional_title = None
    # The open primary affiliation records the stage held at the current
    # institution — keep it in step with the profile.
    if "career_stage" in changes:
        open_primary = _open_primary(db, person_id)
        if open_primary is not None:
            open_primary.career_stage = person.career_stage
    alert_log.touch(
        db,
        user,
        "profile edited: " + ", ".join(sorted(changes)) if changes else "profile edited",
        person_id=person_id,
    )
    db.commit()
    website.queue(background)
    return get_person(person_id, db, user)


@router.post("/{person_id}/status")
def change_status(
    person_id: int,
    body: StatusChange,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
) -> PersonSummary:
    person = _get_person(db, person_id)
    if not is_office(actor):
        if actor.person_id != person_id:
            # An Administrative Institutional Contact may decide pending
            # registrations of people at their institution (approve/reject).
            contact_decides = (
                person.status == MemberStatus.pending
                and body.status in (MemberStatus.active, MemberStatus.rejected)
                and is_admin_contact_for(db, actor, person_id)
            )
            if not contact_decides:
                raise HTTPException(403, "You can only change your own status")
        else:
            # Both directions are restricted: members can neither set a
            # moderation state nor leave one (no self-approval/reinstatement).
            if body.status not in SELF_SETTABLE_STATUSES:
                allowed = ", ".join(sorted(s.value for s in SELF_SETTABLE_STATUSES))
                raise HTTPException(403, f"Members may only set their status to: {allowed}")
            if person.status not in SELF_SETTABLE_STATUSES:
                raise HTTPException(
                    403, f"Your status is {person.status.value}; only the office can change it"
                )
    if body.status == person.status:
        raise HTTPException(400, f"Person is already {person.status.value}")
    effective = body.effective_date or datetime.now(UTC).date()
    _validate_entered_date(effective, "effective_date")
    db.add(
        MembershipEvent(
            person_id=person.id,
            from_status=person.status.value,
            to_status=body.status.value,
            effective_date=effective,
            actor_user_id=actor_id(actor),
            note=body.note,
        )
    )
    from_status = person.status
    person.status = body.status
    person.status_changed_at = datetime.now(UTC)
    # The alert history (issue #215): a decision on a pending registration
    # closes its alert on the spot, naming who decided; any other change is
    # noted on whatever alerts are open about the person.
    if from_status == MemberStatus.pending:
        decided = {MemberStatus.active: "registration approved",
                   MemberStatus.rejected: "registration rejected"}
        alert_log.resolve(
            db,
            actor,
            "pending_registration",
            str(person.id),
            decided.get(body.status, f"status set to {body.status.value}"),
            summary=f"{person.display_name} <{person.email}>",
            person_id=person.id,
        )
    else:
        alert_log.touch(db, actor, f"status set to {body.status.value}", person_id=person.id)
    # Voting membership can't be held while not active — keep the invariant
    # no matter who performs the transition.
    if body.status != MemberStatus.active:
        person.is_voting = False
    elif person.is_voting and not (
        _voting_eligible(body.status, person.career_stage)
        and _current_institution_is_us(db, person.id)
    ):
        # A transition TO active re-validates the charter rules: a voting
        # flag requested at registration (or gone stale while away) is
        # dropped rather than granted unchecked (issue #51).
        person.is_voting = False
    # Tell the person (issue #166): the pending decisions have their own
    # messages; any other office-made change gets the generic one, and a
    # member's own change tells nobody — an admin viewing the site as the
    # member is not the member, so that change is announced like any other.
    if from_status == MemberStatus.pending and body.status == MemberStatus.active:
        notifications.queue(background, notifications.registration_approved(db, person, actor))
    elif from_status == MemberStatus.pending and body.status == MemberStatus.rejected:
        notifications.queue(background, notifications.registration_rejected(db, person, actor))
    elif actor_of(actor).person_id != person.id:
        notifications.queue(
            background,
            notifications.membership_status_changed(
                db, person, from_status.value, body.status.value, actor
            ),
        )
    db.commit()
    db.refresh(person)
    website.queue(background)
    return PersonSummary.model_validate(person)


@router.get("/{person_id}/events")
def list_events(
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[MembershipEventOut]:
    _get_person(db, person_id)
    _require_self_or_office(user, person_id, "view membership history for")
    events = (
        db.execute(
            select(MembershipEvent)
            .where(MembershipEvent.person_id == person_id)
            .order_by(MembershipEvent.created_at)
        )
        .scalars()
        .all()
    )
    out = [MembershipEventOut.model_validate(e) for e in events]
    if not is_office(user):
        # Notes and actor identities are office-internal annotations
        # (rejection reasons etc.) — members see only the transitions.
        for row in out:
            row.note = None
            row.actor_user_id = None
    return out


# --- Photos ---------------------------------------------------------------------


@router.get("/{person_id}/photo")
def get_photo(
    person_id: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> FileResponse:
    person = _get_person(db, person_id)
    if not person.photo_file:
        raise HTTPException(404, "No photo")
    path = Path(get_settings().photos_dir) / person.photo_file
    if not path.is_file():
        raise HTTPException(404, "Photo file missing")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


@router.post("/{person_id}/photo", status_code=201)
async def upload_photo(
    person_id: int,
    file: UploadFile,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PhotoUploadOut:
    person = _get_person(db, person_id)
    _require_self_or_office(user, person_id, "upload a photo for")
    if (file.content_type or "") not in PHOTO_TYPES:
        raise HTTPException(422, f"Unsupported type; use one of {sorted(PHOTO_TYPES)}")
    # Read in chunks so an oversized body is aborted at the limit instead of
    # being buffered whole first.
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(PHOTO_CHUNK_BYTES):
        size += len(chunk)
        if size > MAX_PHOTO_BYTES:
            raise HTTPException(413, "Photo too large (max 10 MB)")
        chunks.append(chunk)
    content = b"".join(chunks)
    if not _photo_signature_ok(file.content_type or "", content[:16]):
        raise HTTPException(422, "File content does not match the declared image type")
    stored = _store_photo(person, content)
    db.commit()
    db.refresh(person)
    website.queue(background)
    out = PhotoUploadOut.model_validate(person)
    edge = photo_service.longest_edge(stored)
    if edge < photo_service.MIN_SHARP_EDGE:
        out.warning = (
            f"This photo is only {edge}px on its longest side and will look "
            f"blurry on the public People page; a photo of at least "
            f"{photo_service.MIN_SHARP_EDGE}px is recommended."
        )
    return out


def _store_photo(person: Person, content: bytes) -> bytes:
    """Normalize and write a person's photo, replacing any previous file.
    Sets person.photo_file and returns the stored bytes; the caller commits."""
    # Normalize on the way in: uniform format, bounded size, metadata (incl.
    # EXIF GPS) stripped (issue #137).
    try:
        content = photo_service.optimize(content)
    except photo_service.InvalidImageError:
        raise HTTPException(422, "File could not be decoded as an image")
    photos = Path(get_settings().photos_dir)
    photos.mkdir(parents=True, exist_ok=True)
    # Fixed name per person, timestamped (ms) to bust caches on replacement.
    old = person.photo_file
    name = f"{person.id}-{int(datetime.now(UTC).timestamp() * 1000)}{photo_service.EXT}"
    (photos / name).write_bytes(content)
    person.photo_file = name
    if old and old != name:
        photo_service.remove(photos, old)
    return content


def _decode_registration_photo(data_url: str) -> bytes:
    """The registration form sends its optional photo inline as a data URL
    (issue #165): a form registrant has no session afterwards, and the
    endpoint's neutral acknowledgement carries no person id to upload
    against. Same type and magic-byte checks as the upload endpoint."""
    match = re.fullmatch(r"data:(image/[a-z]+);base64,([A-Za-z0-9+/=\s]+)", data_url.strip())
    if match is None:
        raise HTTPException(422, "photo must be a base64 data URL of an image")
    content_type, payload = match.group(1), match.group(2)
    if content_type not in PHOTO_TYPES:
        raise HTTPException(422, f"Unsupported photo type; use one of {sorted(PHOTO_TYPES)}")
    try:
        content = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "photo is not valid base64")
    if len(content) > MAX_REGISTRATION_PHOTO_BYTES:
        raise HTTPException(413, "Photo too large (max 3 MB)")
    if not _photo_signature_ok(content_type, content[:16]):
        raise HTTPException(422, "Photo content does not match the declared image type")
    return content


@router.delete("/{person_id}", status_code=204)
def delete_person(
    person_id: int,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
) -> None:
    """Admin-only: delete a person record outright — a spam or duplicate
    registration, or a record that should not exist at all — rather than
    rejecting it. Works at any status; the UI confirms first.

    Everything owned by the record goes with it (affiliations, author
    periods, membership events, working-group memberships, collaboration
    positions, publication/talk nominations, the photo). Talks they gave and
    emails sent to them keep a null reference. A member-role login linked to
    the record existed only for this membership and is deleted too; an
    office/admin/leadership login is kept and merely unlinked."""
    person = _get_person(db, person_id)
    if actor_of(actor).person_id == person_id:
        raise HTTPException(400, "You cannot delete your own record")
    login = db.execute(select(User).where(User.person_id == person_id)).scalar_one_or_none()
    if login is not None and login.role == UserRole.member:
        db.delete(login)
    if person.photo_file:
        photo_service.remove(Path(get_settings().photos_dir), person.photo_file)
    alert_log.touch(db, actor, "record deleted", person_id=person_id)
    for category in ("pending_registration", "incomplete_orcid_registration"):
        alert_log.resolve(db, actor, category, str(person_id), "record deleted")
    db.delete(person)  # FKs cascade / SET NULL, incl. users.person_id
    db.commit()
    website.queue(background)


@router.delete("/{person_id}/photo", status_code=204)
def delete_photo(
    person_id: int,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    person = _get_person(db, person_id)
    _require_self_or_office(user, person_id, "remove the photo of")
    if person.photo_file:
        photo_service.remove(Path(get_settings().photos_dir), person.photo_file)
        person.photo_file = None
        db.commit()
        website.queue(background)


# --- Institution move (self-service or office) --------------------------------


@router.post("/{person_id}/institution", status_code=201)
def change_institution(
    person_id: int,
    body: InstitutionChange,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> AffiliationOut:
    """Move a person to a new primary institution as of a date, preserving
    history: the current open primary affiliation is closed on that date and
    a new open primary is opened. Optionally updates the
    person's career stage along with the move; either way the stage taken up
    at the new institution is stamped on the new affiliation. Available to
    the person themselves or office."""
    person = _get_person(db, person_id)
    _require_self_or_office(user, person_id, "change the institution of")
    _validate_entered_date(body.start_date, "start_date")

    if body.career_stage is not None and body.career_stage != person.career_stage:
        # Same eligibility rule as a profile edit: a voting member cannot
        # become a student while keeping the flag.
        if person.is_voting and not _voting_eligible(person.status, body.career_stage):
            raise HTTPException(
                422,
                "Voting membership requires an active, non-student member "
                "(not undergrad or grad student). Update your voting status first.",
            )
        person.career_stage = body.career_stage

    institution_id = _resolve_institution_id(
        db, body.institution_id, body.institution_name, body.institution_is_us
    )

    # A voting member cannot move to a non-US institution while keeping the
    # flag (same shape as the career-stage rule above).
    if person.is_voting and not db.get(Institution, institution_id).is_us:
        raise HTTPException(
            422,
            "Voting membership requires a US institution. "
            "Update your voting status first.",
        )

    open_primary = _open_primary(db, person_id)
    old_institution = open_primary.institution if open_primary is not None else None
    if open_primary is not None:
        if open_primary.institution_id == institution_id:
            raise HTTPException(400, "That is already your current institution")
        _close_primary(db, open_primary, body.start_date)

    # A member's own move is applied immediately but flagged for the office
    # to confirm (Alerts page + email below); an office-made move needs no
    # second pair of eyes.
    self_service = not is_office(user)
    affil = Affiliation(
        person_id=person_id,
        institution_id=institution_id,
        is_primary=True,
        career_stage=person.career_stage,
        start_date=body.start_date,
        end_date=None,
        needs_review=self_service,
    )
    db.add(affil)
    alert_log.touch(db, user, "institution changed", person_id=person_id)
    db.commit()
    db.refresh(affil)
    if self_service:
        notifications.queue(
            background,
            notifications.institution_changed(
                db,
                person,
                old_institution,
                db.get(Institution, institution_id),
                body.start_date,
                user,
            ),
        )
    website.queue(background)
    return AffiliationOut.model_validate(affil)


@router.post("/{person_id}/secondary-affiliation", status_code=201)
def add_secondary_affiliation(
    person_id: int,
    body: SecondaryAffiliationAdd,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> AffiliationOut:
    """Add one additional, non-primary affiliation alongside the primary
    (issue #3), self-service or office. Same institution semantics as a
    primary move: free text creates an inactive entry the office reviews.
    At most one secondary affiliation may be open at a time; the office
    ends/edits/deletes it through the affiliation endpoints like any other
    row. Secondary affiliations never affect voting eligibility, which is
    tied to the primary institution."""
    _get_person(db, person_id)
    _require_self_or_office(user, person_id, "add a secondary affiliation for")
    _validate_entered_date(body.start_date, "start_date")
    institution_id = _resolve_institution_id(
        db, body.institution_id, body.institution_name, body.institution_is_us
    )
    open_primary = _open_primary(db, person_id)
    if open_primary is not None and open_primary.institution_id == institution_id:
        raise HTTPException(400, "That is already the person's primary institution")
    open_secondary = db.execute(
        select(Affiliation).where(
            Affiliation.person_id == person_id,
            Affiliation.is_primary.is_(False),
            Affiliation.end_date.is_(None),
        )
    ).scalar_one_or_none()
    if open_secondary is not None:
        raise HTTPException(
            409,
            "Person already has an open secondary affiliation — "
            "ask the office to end or correct it first",
        )
    affil = Affiliation(
        person_id=person_id,
        institution_id=institution_id,
        is_primary=False,
        career_stage=None,
        start_date=body.start_date,
        end_date=None,
    )
    db.add(affil)
    alert_log.touch(db, user, "secondary affiliation added", person_id=person_id)
    db.commit()
    db.refresh(affil)
    return AffiliationOut.model_validate(affil)


# --- Affiliations (office) ----------------------------------------------------


@router.post("/{person_id}/affiliations", status_code=201)
def add_affiliation(
    person_id: int,
    body: AffiliationCreate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_office),
) -> AffiliationOut:
    person = _get_person(db, person_id)
    institution = db.get(Institution, body.institution_id)
    if institution is None:
        raise HTTPException(404, "institution_id not found")
    if body.is_primary and body.end_date is None:
        # The new open primary is where the person currently is — a voting
        # member cannot be placed at a non-US institution (same rule as the
        # self-service move).
        if person.is_voting and not institution.is_us:
            raise HTTPException(
                422,
                "Voting membership requires a US institution. "
                "Update the voting status first.",
            )
        # Close any currently-open primary affiliation (same fencepost rules
        # as the self-service institution move).
        open_primary = _open_primary(db, person_id)
        if open_primary:
            _close_primary(db, open_primary, body.start_date)
    affil = Affiliation(person_id=person_id, **body.model_dump())
    db.add(affil)
    alert_log.touch(db, actor, "affiliation added", person_id=person_id)
    db.commit()
    db.refresh(affil)
    return AffiliationOut.model_validate(affil)


@router.patch("/{person_id}/affiliations/{affiliation_id}")
def update_affiliation(
    person_id: int,
    affiliation_id: int,
    body: AffiliationUpdate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_office),
) -> AffiliationOut:
    affil = db.get(Affiliation, affiliation_id)
    if affil is None or affil.person_id != person_id:
        raise HTTPException(404, "Affiliation not found")
    person = _get_person(db, person_id)
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(affil, field, value)
    # An office edit is a review: correcting a member-made move must also
    # clear it from the Alerts page, not leave it waiting for a confirmation.
    affil.needs_review = False
    # The schema catches an inverted range when both bounds are sent; a
    # partial update must also be checked against the stored other bound —
    # an inverted range matches no cutoff date and silently drops the person
    # from author lists (issue #61).
    if affil.end_date is not None and affil.end_date < affil.start_date:
        raise HTTPException(422, "end_date must be on or after start_date")
    try:
        # Flush before re-checking eligibility (session is autoflush=False);
        # this is also where an edit that opens a second primary trips
        # uq_one_open_primary_affiliation.
        db.flush()
        # An edit that closes or re-points the open primary can end voting
        # eligibility — clear the flag, like a status change or an is_us
        # reclassification does (issue #57).
        if person.is_voting and not _current_institution_is_us(db, person_id):
            person.is_voting = False
        alert_log.touch(db, actor, "affiliation edited", person_id=person_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Person already has an open primary affiliation")
    db.refresh(affil)
    return AffiliationOut.model_validate(affil)


@router.delete("/{person_id}/affiliations/{affiliation_id}", status_code=204)
def delete_affiliation(
    person_id: int,
    affiliation_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(require_office),
) -> None:
    affil = db.get(Affiliation, affiliation_id)
    if affil is None or affil.person_id != person_id:
        raise HTTPException(404, "Affiliation not found")
    person = _get_person(db, person_id)
    db.delete(affil)
    db.flush()  # session is autoflush=False; make the removal visible below
    # Removing the open primary can end voting eligibility — clear the flag,
    # like a status change or an is_us reclassification does (issue #57).
    if person.is_voting and not _current_institution_is_us(db, person_id):
        person.is_voting = False
    alert_log.touch(db, actor, "affiliation deleted", person_id=person_id)
    db.commit()


# --- Author periods (office) ----------------------------------------------------


def _commit_author_period(db: Session) -> None:
    """Commit, mapping only the overlap EXCLUDE constraint to a 409 — any
    other database error is a bug and must surface, not masquerade as an
    overlap (issue #61)."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "no_overlapping_author_periods" in str(exc.orig):
            raise HTTPException(409, "Overlapping author period for this person")
        raise


@router.get("/{person_id}/author-periods")
def list_author_periods(
    person_id: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> list[AuthorPeriodOut]:
    _get_person(db, person_id)
    periods = (
        db.execute(
            select(AuthorPeriod)
            .where(AuthorPeriod.person_id == person_id)
            .order_by(AuthorPeriod.start_date)
        )
        .scalars()
        .all()
    )
    return [AuthorPeriodOut.model_validate(p) for p in periods]


@router.post("/{person_id}/author-periods", status_code=201)
def add_author_period(
    person_id: int,
    body: AuthorPeriodCreate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_office),
) -> AuthorPeriodOut:
    _get_person(db, person_id)
    period = AuthorPeriod(person_id=person_id, **body.model_dump())
    db.add(period)
    alert_log.touch(db, actor, "author period added", person_id=person_id)
    _commit_author_period(db)
    db.refresh(period)
    return AuthorPeriodOut.model_validate(period)


@router.patch(
    "/{person_id}/author-periods/{period_id}"
)
def update_author_period(
    person_id: int,
    period_id: int,
    body: AuthorPeriodUpdate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_office),
) -> AuthorPeriodOut:
    period = db.get(AuthorPeriod, period_id)
    if period is None or period.person_id != person_id:
        raise HTTPException(404, "Author period not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(period, field, value)
    alert_log.touch(db, actor, "author period edited", person_id=person_id)
    # Same merged-row check as affiliation updates: a partial update can
    # invert the range against the stored other bound (issue #61).
    if period.end_date is not None and period.end_date < period.start_date:
        raise HTTPException(422, "end_date must be on or after start_date")
    _commit_author_period(db)
    db.refresh(period)
    return AuthorPeriodOut.model_validate(period)


@router.delete("/{person_id}/author-periods/{period_id}", status_code=204)
def delete_author_period(
    person_id: int,
    period_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(require_office),
) -> None:
    period = db.get(AuthorPeriod, period_id)
    if period is None or period.person_id != person_id:
        raise HTTPException(404, "Author period not found")
    alert_log.touch(db, actor, "author period deleted", person_id=person_id)
    db.delete(period)
    db.commit()


# --- Membership statistics ------------------------------------------------------

# Separate router: stats live under /stats/* (like /stats/talks), outside the
# /people prefix.
stats_router = APIRouter(tags=["membership"])


@stats_router.get("/stats/members")
def member_stats(
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> MemberStats:
    """Aggregate membership statistics: headline counts, breakdowns of the
    active membership, and collaboration growth over time."""
    active = Person.status == MemberStatus.active

    status_counts: dict[MemberStatus, int] = dict(
        db.execute(select(Person.status, func.count()).group_by(Person.status)).all()
    )
    stage_counts: dict[CareerStage, int] = dict(
        db.execute(
            select(Person.career_stage, func.count()).where(active).group_by(Person.career_stage)
        ).all()
    )

    # research_areas holds a comma-separated subset of RESEARCH_AREAS
    # (normalized on write), so a substring match per canonical name is exact.
    by_research_area = []
    for area in RESEARCH_AREAS:
        n = db.scalar(
            select(func.count())
            .select_from(Person)
            .where(active, Person.research_areas.ilike(f"%{area}%"))
        )
        if n:
            by_research_area.append(LabelCount(label=area, count=n))

    current_primary = (Affiliation.is_primary.is_(True), Affiliation.end_date.is_(None))
    us_active = db.scalar(
        select(func.count())
        .select_from(Affiliation)
        .join(Person, Person.id == Affiliation.person_id)
        .join(Institution, Institution.id == Affiliation.institution_id)
        .where(active, *current_primary, Institution.is_us.is_(True))
    )
    institutions_with_active = db.scalar(
        select(func.count(func.distinct(Affiliation.institution_id)))
        .select_from(Affiliation)
        .join(Person, Person.id == Affiliation.person_id)
        .where(active, *current_primary)
    )
    voting = db.scalar(
        select(func.count()).select_from(Person).where(active, Person.is_voting.is_(True))
    )

    # Effort on the USMCC: usmcc_percent is optional, so aggregate only over
    # the active members who reported it (count/avg/sum all skip NULLs).
    usmcc_reporting, usmcc_avg, usmcc_sum = db.execute(
        select(
            func.count(Person.usmcc_percent),
            func.avg(Person.usmcc_percent),
            func.sum(Person.usmcc_percent),
        ).where(active)
    ).one()

    # Distribution of the reported percentages, bucketed to match the ranges
    # the registration form offers ('0-10%', '10-24%', '25-49%', '50-100%');
    # the importer stores range midpoints, so each answer lands in its bucket.
    pct_buckets = [("<10%", 10), ("10-24%", 25), ("25-49%", 50), ("50-100%", 101)]
    bucket = case(
        *[(Person.usmcc_percent < upper, label) for label, upper in pct_buckets]
    ).label("bucket")
    bucket_counts = dict(
        db.execute(
            select(bucket, func.count())
            .where(active, Person.usmcc_percent.is_not(None))
            .group_by(bucket)
        ).all()
    )
    by_usmcc_percent = [
        LabelCount(label=label, count=bucket_counts.get(label, 0)) for label, _ in pct_buckets
    ]

    # Growth: each person's first transition to active, bucketed by month
    # (effective_date as entered, falling back to the recorded timestamp).
    first_active = (
        select(
            MembershipEvent.person_id,
            func.min(
                func.coalesce(
                    MembershipEvent.effective_date, cast(MembershipEvent.created_at, Date)
                )
            ).label("joined"),
        )
        .where(MembershipEvent.to_status == MemberStatus.active.value)
        .group_by(MembershipEvent.person_id)
        .subquery()
    )
    month = func.to_char(first_active.c.joined, "YYYY-MM").label("month")
    month_counts = dict(
        db.execute(select(month, func.count()).group_by(month).order_by(month)).all()
    )
    # Per-area breakdown of the same joins. research_areas is a normalized
    # comma-separated subset of RESEARCH_AREAS, so split in Python (row counts
    # are one per distinct (month, areas-string) pair — small).
    area_month_counts: dict[str, dict[str, int]] = {}
    for mo, areas_str, n in db.execute(
        select(month, Person.research_areas, func.count())
        .select_from(first_active)
        .join(Person, Person.id == first_active.c.person_id)
        .group_by(month, Person.research_areas)
    ).all():
        for area in (areas_str or "").split(","):
            area = area.strip()
            if area:
                bucket = area_month_counts.setdefault(mo, {})
                bucket[area] = bucket.get(area, 0) + n
    # Fill the gaps so the chart gets a continuous month axis.
    new_members_by_month = []
    if month_counts:
        y, m = map(int, min(month_counts).split("-"))
        last = max(month_counts)
        while True:
            key = f"{y:04d}-{m:02d}"
            new_members_by_month.append(
                MonthCount(
                    month=key,
                    count=month_counts.get(key, 0),
                    areas=area_month_counts.get(key, {}),
                )
            )
            if key == last:
                break
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    return MemberStats(
        total_people=sum(status_counts.values()),
        active=status_counts.get(MemberStatus.active, 0),
        voting=voting or 0,
        us_active=us_active or 0,
        institutions_with_active=institutions_with_active or 0,
        by_status=[
            LabelCount(label=s.value, count=status_counts[s])
            for s in MemberStatus
            if s in status_counts
        ],
        by_career_stage=[
            LabelCount(label=s.value, count=stage_counts[s])
            for s in CareerStage
            if s in stage_counts
        ],
        by_research_area=by_research_area,
        new_members_by_month=new_members_by_month,
        usmcc_reporting=usmcc_reporting or 0,
        avg_usmcc_percent=float(usmcc_avg) if usmcc_avg is not None else None,
        by_usmcc_percent=by_usmcc_percent,
        usmcc_fte=(usmcc_sum or 0) / 100,
    )
