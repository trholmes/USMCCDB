"""Alerts: everything that currently needs someone's attention, in one
place, scoped to what the caller can act on — the admin sees everything, the
office the membership and institution items, an Administrative Institutional
Contact the pending registrations at their institution. Each category is a
live query, so an alert disappears the moment the underlying problem is
fixed; the alert ledger (`app.services.alert_log`, issue #215) records
when each one appeared and went and who made it go, for the history at the
bottom of the panel. Duplicate registrations are the one category that is
only in the ledger: the submission creates nothing to query."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import (
    Affiliation,
    AlertRecord,
    AuthorPeriod,
    CollabRole,
    CollabRoleType,
    Institution,
    MemberStatus,
    Person,
    RoleSuggestionDismissal,
    User,
    UserRole,
)
from app.models.auth import ROLE_RANK
from app.routers.people import STUDENT_STAGES
from app.routers.site import migration_state
from app.schemas.alerts import (
    AccountAlert,
    AdminAlerts,
    AdminContactAwayAlert,
    AffiliationChangeAlert,
    AlertHistoryEntry,
    AlertResolve,
    DuplicateRegistrationAlert,
    InstitutionAlert,
    PersonAlert,
    RoleSuggestionAlert,
    RoleSuggestionDismiss,
)
from app.security import (
    actor_id,
    admin_contact_institution_ids,
    get_current_user,
    is_office,
    require_admin,
)
from app.services import alert_log
from app.services.alert_log import Item
from app.services.notifications import PLACEHOLDER_DOMAIN

router = APIRouter(prefix="/alerts", tags=["site"])

# A person's current institution: the one open primary affiliation.
OPEN_PRIMARY = (Affiliation.is_primary.is_(True), Affiliation.end_date.is_(None))


def _person_alert(p: Person, detail: str | None = None) -> PersonAlert:
    return PersonAlert(person_id=p.id, name=p.display_name, email=p.email, detail=detail)


def _pending_registrations(
    db: Session, institution_ids: set[int] | None = None
) -> list[PersonAlert]:
    """Pending registrations — all of them, or only those currently at the
    given institutions (an admin contact's own)."""
    stmt = select(Person).where(
        Person.status == MemberStatus.pending,
        Person.email.not_like(f"%{PLACEHOLDER_DOMAIN}"),
    )
    if institution_ids is not None:
        stmt = stmt.join(Affiliation, Affiliation.person_id == Person.id).where(
            *OPEN_PRIMARY, Affiliation.institution_id.in_(institution_ids)
        )
    people = db.execute(stmt.order_by(Person.created_at)).scalars().unique().all()
    institution_of = {
        pid: (iid, name)
        for pid, iid, name in db.execute(
            select(Affiliation.person_id, Institution.id, Institution.name)
            .join(Institution, Institution.id == Affiliation.institution_id)
            .where(*OPEN_PRIMARY, Affiliation.person_id.in_([p.id for p in people]))
        ).all()
    }
    out = []
    for p in people:
        iid, name = institution_of.get(p.id, (None, None))
        alert = _person_alert(p, name)
        alert.institution_id = iid
        out.append(alert)
    return out


def _duplicate_registrations(db: Session) -> list[DuplicateRegistrationAlert]:
    """Open duplicate-registration alerts from the ledger: the office marks
    each handled once they have followed up."""
    rows = (
        db.execute(
            select(AlertRecord)
            .where(
                AlertRecord.category == "duplicate_registration",
                AlertRecord.resolved_at.is_(None),
            )
            .order_by(AlertRecord.created_at)
        )
        .scalars()
        .all()
    )
    return [
        DuplicateRegistrationAlert(
            alert_id=r.id, person_id=r.person_id, summary=r.summary, submitted_at=r.created_at
        )
        for r in rows
    ]


def _incomplete_orcid_registrations(db: Session) -> list[PersonAlert]:
    """Records an ORCID sign-in provisioned before the registration form was
    ever submitted (an earlier design: the sign-in created the person on the
    spot, so closing the form left this stub plus its login behind). Nothing
    creates them any more; the ones that exist are discarded — or, when the
    sign-in belongs to an existing member, linked from Admin → Accounts."""
    people = (
        db.execute(
            select(Person)
            .where(Person.email.like(f"%{PLACEHOLDER_DOMAIN}"))
            .order_by(Person.created_at)
        )
        .scalars()
        .all()
    )
    return [
        _person_alert(p, f"ORCID iD {p.orcid}" if p.orcid else "ORCID sign-in") for p in people
    ]


def _current_member_counts(db: Session) -> dict[int, int]:
    """Current people per institution: open primary affiliations of active
    members and pending registrants."""
    return dict(
        db.execute(
            select(Affiliation.institution_id, func.count())
            .join(Person, Person.id == Affiliation.person_id)
            .where(
                *OPEN_PRIMARY,
                Person.status.in_((MemberStatus.pending, MemberStatus.active)),
            )
            .group_by(Affiliation.institution_id)
        ).all()
    )


def _institutions_with_members(
    db: Session, member_counts: dict[int, int], active: bool
) -> list[Institution]:
    return (
        db.execute(
            select(Institution)
            .where(
                Institution.id.in_(member_counts.keys()),
                Institution.is_active.is_(active),
            )
            .order_by(Institution.name)
        )
        .scalars()
        .all()
    )


def _institution_alert(i: Institution, member_counts: dict[int, int]) -> InstitutionAlert:
    return InstitutionAlert(
        institution_id=i.id, name=i.name, current_members=member_counts[i.id]
    )


def _unreviewed_institutions(
    db: Session, member_counts: dict[int, int]
) -> list[InstitutionAlert]:
    """Inactive institutions that have people: free-text registrations create
    inactive entries for the office to review (activate, complete, or merge
    into an existing institution)."""
    return [
        _institution_alert(i, member_counts)
        for i in _institutions_with_members(db, member_counts, active=False)
    ]


def _institutions_missing_admin_contact(
    db: Session, member_counts: dict[int, int], today
) -> list[InstitutionAlert]:
    """Active institutions that currently have members (or pending
    registrants — their approval is exactly what the contact is for) but no
    active Administrative Institutional Contact."""
    covered = set(
        db.execute(
            select(CollabRole.institution_id).where(
                CollabRole.role == CollabRoleType.admin_contact,
                CollabRole.start_date <= today,
                (CollabRole.end_date.is_(None)) | (CollabRole.end_date >= today),
            )
        ).scalars()
    )
    return [
        _institution_alert(i, member_counts)
        for i in _institutions_with_members(db, member_counts, active=True)
        if i.id not in covered
    ]


def _admin_contacts_away(db: Session, today) -> list[AdminContactAwayAlert]:
    """Active Administrative Institutional Contacts whose current primary
    affiliation is no longer at the institution they are the contact of —
    they moved away (or have no current affiliation at all), so the role
    needs re-assigning. Clears when the admin_contact role is ended (the
    missing-contact alert then asks for a replacement) or the person
    returns."""
    rows = db.execute(
        select(CollabRole, Person, Institution)
        .join(Person, Person.id == CollabRole.person_id)
        .join(Institution, Institution.id == CollabRole.institution_id)
        .where(
            CollabRole.role == CollabRoleType.admin_contact,
            CollabRole.start_date <= today,
            (CollabRole.end_date.is_(None)) | (CollabRole.end_date >= today),
        )
        .order_by(Institution.name, Person.family_name, Person.given_name)
    ).all()
    current_institution = dict(
        db.execute(
            select(Affiliation.person_id, Institution)
            .join(Institution, Institution.id == Affiliation.institution_id)
            .where(*OPEN_PRIMARY, Affiliation.person_id.in_([p.id for _, p, _ in rows]))
        ).all()
    )
    out = []
    for _, person, institution in rows:
        at = current_institution.get(person.id)
        if at is not None and at.id == institution.id:
            continue
        out.append(
            AdminContactAwayAlert(
                person_id=person.id,
                name=person.display_name,
                email=person.email,
                institution_id=institution.id,
                institution=institution.name,
                detail=f"now at {at.name}" if at else "no current affiliation",
            )
        )
    return out


def _unlinked_accounts(db: Session) -> list[AccountAlert]:
    """Active member-role sign-ins with no person record: someone signed in
    (typically via ORCID) but was never connected to the directory. Local
    admin/office service accounts are legitimately unlinked."""
    users = (
        db.execute(
            select(User)
            .where(
                User.is_active.is_(True),
                User.person_id.is_(None),
                User.role == UserRole.member,
            )
            .order_by(User.id)
        )
        .scalars()
        .all()
    )
    return [
        AccountAlert(user_id=u.id, login=u.username or u.orcid or f"#{u.id}") for u in users
    ]


# Leadership positions that come with database permissions (issue #167) and
# the account role each one calls for. Positions never grant the role by
# themselves — an admin applies (or declines) the suggestion.
ROLE_FOR_POSITION = {
    CollabRoleType.chair: UserRole.admin,
    CollabRoleType.vice_chair: UserRole.admin,
    CollabRoleType.representative: UserRole.leadership,
    CollabRoleType.deputy_representative: UserRole.leadership,
    CollabRoleType.speakers_comm: UserRole.speakers_committee,
}
# Roles that exist only because of such a position: an account still holding
# one is flagged for demotion as soon as no active position warrants it, even
# with no position history. Admin and office accounts are also given for
# other reasons (site administration, the collaboration office), so they are
# flagged only once a position they held — an ex-chair — has ended; the admin
# can apply or dismiss the suggestion.
POSITION_ONLY_ROLES = (UserRole.leadership, UserRole.speakers_committee)


def _position_title(role: CollabRole) -> str:
    return role.title


def _role_suggestions(db: Session, today) -> list[RoleSuggestionAlert]:
    """Accounts whose role is below what an active leadership position calls
    for (a representative signed in but is still a plain member), and
    elevated roles whose position has ended. Only people who have a sign-in
    are listed — the suggestion is about the account, and there is nothing
    to apply before their first login. Suggestions an admin dismissed (same
    account, role and detail) are left out."""
    positions = (
        db.execute(
            select(CollabRole, User)
            .join(User, User.person_id == CollabRole.person_id)
            .where(
                User.is_active.is_(True),
                CollabRole.role.in_(ROLE_FOR_POSITION.keys()),
                CollabRole.start_date <= today,
                (CollabRole.end_date.is_(None)) | (CollabRole.end_date >= today),
            )
            .order_by(CollabRole.start_date, CollabRole.id)
        )
        .all()
    )
    active_by_user: dict[int, tuple[User, list[CollabRole]]] = {}
    for position, user in positions:
        active_by_user.setdefault(user.id, (user, []))[1].append(position)

    out: list[RoleSuggestionAlert] = []

    def suggest(user: User, suggested: UserRole, detail: str) -> None:
        person = db.get(Person, user.person_id)
        out.append(
            RoleSuggestionAlert(
                user_id=user.id,
                login=user.username or user.orcid or f"#{user.id}",
                person_id=user.person_id,
                name=person.display_name if person else f"#{user.person_id}",
                current_role=user.role.value,
                suggested_role=suggested.value,
                detail=detail,
            )
        )

    def last_ended_position(user: User) -> CollabRole | None:
        return db.execute(
            select(CollabRole)
            .where(
                CollabRole.person_id == user.person_id,
                CollabRole.role.in_(ROLE_FOR_POSITION.keys()),
                CollabRole.end_date.isnot(None),
                CollabRole.end_date < today,
            )
            .order_by(CollabRole.end_date.desc(), CollabRole.id.desc())
            .limit(1)
        ).scalar_one_or_none()

    for user, held in active_by_user.values():
        warranted = max((ROLE_FOR_POSITION[p.role] for p in held), key=ROLE_RANK.__getitem__)
        titles = ", ".join(_position_title(p) for p in held)
        if ROLE_RANK[warranted] > ROLE_RANK[user.role]:
            suggest(user, warranted, titles)
        elif ROLE_RANK[warranted] < ROLE_RANK[user.role] and (
            user.role in POSITION_ONLY_ROLES or last_ended_position(user) is not None
        ):
            # Still holds a lesser position — e.g. the ex-chair who stays on
            # the speakers committee.
            suggest(user, warranted, f"current position: {titles}")

    # Elevated roles with no active qualifying position at all.
    stale = (
        db.execute(
            select(User)
            .where(
                User.is_active.is_(True),
                User.role != UserRole.member,
                User.person_id.isnot(None),
                User.id.notin_(active_by_user.keys()),
            )
            .order_by(User.id)
        )
        .scalars()
        .all()
    )
    for user in stale:
        last = last_ended_position(user)
        if last is not None:
            detail = f"{_position_title(last)} ended {last.end_date.isoformat()}"
        elif user.role in POSITION_ONLY_ROLES:
            detail = "no active leadership position"
        else:
            continue  # admin / office without position history: not ours to judge
        suggest(user, UserRole.member, detail)

    dismissed = set(
        db.execute(
            select(
                RoleSuggestionDismissal.user_id,
                RoleSuggestionDismissal.suggested_role,
                RoleSuggestionDismissal.detail,
            )
        ).all()
    )
    return [s for s in out if (s.user_id, s.suggested_role, s.detail) not in dismissed]


@router.post("/role-suggestions/dismiss", status_code=204)
def dismiss_role_suggestion(
    body: RoleSuggestionDismiss,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
) -> None:
    """Reject a role suggestion: the account keeps its role and this exact
    suggestion stops showing. A change in the person's positions changes the
    detail text and raises it again."""
    if db.get(User, body.user_id) is None:
        raise HTTPException(404, "User not found")
    exists = db.execute(
        select(RoleSuggestionDismissal.id).where(
            RoleSuggestionDismissal.user_id == body.user_id,
            RoleSuggestionDismissal.suggested_role == body.suggested_role,
            RoleSuggestionDismissal.detail == body.detail,
        )
    ).first()
    if exists is None:
        db.add(
            RoleSuggestionDismissal(
                user_id=body.user_id,
                suggested_role=body.suggested_role,
                detail=body.detail[:500],
                dismissed_by_user_id=actor_id(actor),
            )
        )
        alert_log.resolve(
            db,
            actor,
            "role_suggestion",
            f"{body.user_id}:{body.suggested_role}:{body.detail}",
            "suggestion dismissed",
        )
        db.commit()


def _active_without_affiliation(db: Session) -> list[PersonAlert]:
    """Active members with no current primary affiliation — invisible to
    author lists, voting eligibility, and their institution's admin contact."""
    has_open_primary = (
        select(Affiliation.id).where(Affiliation.person_id == Person.id, *OPEN_PRIMARY).exists()
    )
    people = (
        db.execute(
            select(Person)
            .where(Person.status == MemberStatus.active, ~has_open_primary)
            .order_by(Person.family_name, Person.given_name)
        )
        .scalars()
        .all()
    )
    return [_person_alert(p) for p in people]


def _ineligible_voting_members(db: Session) -> list[PersonAlert]:
    """Voting flags that have drifted out of eligibility (active, non-student,
    currently at a US institution). The rule is enforced when the involved
    fields change, but bulk imports or an institution's is_us flip can leave
    stale flags behind."""
    at_us_institution = set(
        db.execute(
            select(Affiliation.person_id)
            .join(Institution, Institution.id == Affiliation.institution_id)
            .where(*OPEN_PRIMARY, Institution.is_us.is_(True))
        ).scalars()
    )
    out = []
    for p in (
        db.execute(
            select(Person)
            .where(Person.is_voting.is_(True))
            .order_by(Person.family_name, Person.given_name)
        )
        .scalars()
        .all()
    ):
        reasons = []
        if p.status != MemberStatus.active:
            reasons.append(f"status is {p.status.value}")
        if p.career_stage in STUDENT_STAGES:
            reasons.append(f"career stage is {p.career_stage.value}")
        if p.id not in at_us_institution:
            reasons.append("not currently at a US institution")
        if reasons:
            out.append(_person_alert(p, "; ".join(reasons)))
    return out


def _affiliation_changes_to_review(db: Session) -> list[AffiliationChangeAlert]:
    """Primary-institution moves members made themselves, applied immediately
    but flagged for the office to confirm ("Confirm" clears the flag)."""
    rows = db.execute(
        select(Affiliation, Person)
        .join(Person, Affiliation.person_id == Person.id)
        .where(Affiliation.needs_review.is_(True))
        .order_by(Affiliation.created_at.desc())
    ).all()
    out = []
    for affil, person in rows:
        # The affiliation the move closed: inclusive ranges, so it ends on the
        # move date (a same-day move deletes it instead — then there is none).
        prev = db.execute(
            select(Institution.name)
            .join(Affiliation, Affiliation.institution_id == Institution.id)
            .where(
                Affiliation.person_id == person.id,
                Affiliation.is_primary.is_(True),
                Affiliation.end_date == affil.start_date,
                Affiliation.id != affil.id,
            )
        ).scalar_one_or_none()
        detail = (
            f"moved from {prev} to {affil.institution.name}"
            if prev
            else f"moved to {affil.institution.name}"
        ) + f", effective {affil.start_date}"
        out.append(
            AffiliationChangeAlert(
                affiliation_id=affil.id,
                person_id=person.id,
                name=person.display_name,
                email=person.email,
                detail=detail,
            )
        )
    return out


@router.post("/affiliation-changes/{affiliation_id}/reviewed", status_code=204)
def confirm_affiliation_change(
    affiliation_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
) -> None:
    """Confirm a member-made institution move: clears the review flag so the
    alert goes away. The affiliation itself is untouched — corrections go
    through the profile page's affiliation editing."""
    if not is_office(actor):
        raise HTTPException(403, "Only the office confirms affiliation changes")
    affil = db.get(Affiliation, affiliation_id)
    if affil is None:
        raise HTTPException(404, "Affiliation not found")
    if affil.needs_review:
        affil.needs_review = False
        person = db.get(Person, affil.person_id)
        alert_log.resolve(
            db,
            actor,
            "affiliation_change_to_review",
            str(affil.id),
            "change confirmed",
            summary=f"{person.display_name} — moved to {affil.institution.name}",
            person_id=affil.person_id,
            institution_id=affil.institution_id,
        )
        db.commit()


def _open_author_periods_not_active(db: Session) -> list[PersonAlert]:
    """Open-ended authorship for people who are no longer active members.
    Authorship legitimately outlives membership for a while, but only with an
    end date — an open period keeps them on every future author list."""
    people = (
        db.execute(
            select(Person)
            .join(AuthorPeriod, AuthorPeriod.person_id == Person.id)
            .where(AuthorPeriod.end_date.is_(None), Person.status != MemberStatus.active)
            .distinct()
            .order_by(Person.family_name, Person.given_name)
        )
        .scalars()
        .all()
    )
    return [_person_alert(p, f"status is {p.status.value}") for p in people]


@router.get("")
def admin_alerts(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> AdminAlerts:
    """What needs the caller's attention. Admins get every category; the
    office the membership and institution ones (accounts, role suggestions
    and migrations are the admin's); anyone else only the pending
    registrations at institutions they are the Administrative Institutional
    Contact of — which they can approve or reject — and an empty panel
    otherwise."""
    today = datetime.now(UTC).date()
    admin = user.role == UserRole.admin
    office = is_office(user)
    contact_for = set() if office else admin_contact_institution_ids(db, user)
    scope = "admin" if admin else "office" if office else "admin_contact" if contact_for else "none"
    migrations_pending = migration_state(db)[2] if admin else False
    member_counts = _current_member_counts(db) if office else {}
    alerts = AdminAlerts(
        scope=scope,
        pending_registrations=(
            _pending_registrations(db)
            if office
            else _pending_registrations(db, contact_for) if contact_for else []
        ),
        duplicate_registrations=_duplicate_registrations(db) if office else [],
        unreviewed_institutions=_unreviewed_institutions(db, member_counts) if office else [],
        institutions_missing_admin_contact=(
            _institutions_missing_admin_contact(db, member_counts, today) if office else []
        ),
        admin_contacts_away=_admin_contacts_away(db, today) if office else [],
        incomplete_orcid_registrations=_incomplete_orcid_registrations(db) if admin else [],
        unlinked_accounts=_unlinked_accounts(db) if admin else [],
        role_suggestions=_role_suggestions(db, today) if admin else [],
        active_without_affiliation=_active_without_affiliation(db) if office else [],
        ineligible_voting_members=_ineligible_voting_members(db) if office else [],
        open_author_periods_not_active=_open_author_periods_not_active(db) if office else [],
        affiliation_changes_to_review=_affiliation_changes_to_review(db) if office else [],
        migrations_pending=migrations_pending,
        total=0,
    )
    alerts.total = (
        len(alerts.pending_registrations)
        + len(alerts.duplicate_registrations)
        + len(alerts.unreviewed_institutions)
        + len(alerts.institutions_missing_admin_contact)
        + len(alerts.admin_contacts_away)
        + len(alerts.incomplete_orcid_registrations)
        + len(alerts.unlinked_accounts)
        + len(alerts.role_suggestions)
        + len(alerts.active_without_affiliation)
        + len(alerts.ineligible_voting_members)
        + len(alerts.open_author_periods_not_active)
        + len(alerts.affiliation_changes_to_review)
        + (1 if alerts.migrations_pending else 0)
    )
    if office:
        # The panel was computed in full (for the admin) or for every office
        # category: bring the ledger in line, so what just vanished gets its
        # resolution recorded (issue #215). A contact's filtered view is not
        # enough to tell what is gone, so it reconciles nothing.
        alert_log.reconcile(
            db,
            _ledger_items(alerts),
            alert_log.LIVE_CATEGORIES if admin else alert_log.LIVE_OFFICE_CATEGORIES,
        )
    return alerts


def _ledger_items(alerts: AdminAlerts) -> list[Item]:
    """The live alerts as ledger items: a stable key per item within its
    category, a one-line summary kept verbatim, and the ids it is about."""
    items: list[Item] = []
    for p in alerts.pending_registrations:
        items.append(
            Item(
                "pending_registration",
                str(p.person_id),
                _with_detail(f"{p.name} <{p.email}>" if p.email else p.name, p.detail),
                person_id=p.person_id,
                institution_id=p.institution_id,
            )
        )
    for i in alerts.unreviewed_institutions:
        items.append(Item("unreviewed_institution", str(i.institution_id), i.name,
                          institution_id=i.institution_id))
    for i in alerts.institutions_missing_admin_contact:
        items.append(Item("institution_missing_admin_contact", str(i.institution_id), i.name,
                          institution_id=i.institution_id))
    for c in alerts.admin_contacts_away:
        items.append(
            Item(
                "admin_contact_away",
                f"{c.person_id}:{c.institution_id}",
                f"{c.name} — contact for {c.institution}, {c.detail}",
                person_id=c.person_id,
                institution_id=c.institution_id,
            )
        )
    for p in alerts.incomplete_orcid_registrations:
        items.append(Item("incomplete_orcid_registration", str(p.person_id),
                          _with_detail(p.name, p.detail), person_id=p.person_id))
    for u in alerts.unlinked_accounts:
        items.append(Item("unlinked_account", str(u.user_id), u.login, user_id=u.user_id))
    for s in alerts.role_suggestions:
        items.append(
            Item(
                "role_suggestion",
                f"{s.user_id}:{s.suggested_role}:{s.detail}",
                f"{s.name} ({s.login}): {s.current_role} → {s.suggested_role} — {s.detail}",
                person_id=s.person_id,
                user_id=s.user_id,
            )
        )
    for category, rows in (
        ("active_without_affiliation", alerts.active_without_affiliation),
        ("ineligible_voting_member", alerts.ineligible_voting_members),
        ("open_author_period_not_active", alerts.open_author_periods_not_active),
    ):
        for p in rows:
            items.append(Item(category, str(p.person_id), _with_detail(p.name, p.detail),
                              person_id=p.person_id))
    for a in alerts.affiliation_changes_to_review:
        items.append(Item("affiliation_change_to_review", str(a.affiliation_id),
                          f"{a.name} — {a.detail}", person_id=a.person_id))
    return items


def _with_detail(text: str, detail: str | None) -> str:
    return f"{text} — {detail}" if detail else text


@router.post("/{alert_id}/resolve", status_code=204)
def resolve_alert(
    alert_id: int,
    body: AlertResolve,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
) -> None:
    """Mark a duplicate-registration alert handled (the office followed up
    by hand — there is nothing in the database to fix). Other categories
    clear themselves when their problem is fixed and cannot be closed by
    hand: they would only come back."""
    if not is_office(actor):
        raise HTTPException(403, "Only the office resolves alerts")
    row = db.get(AlertRecord, alert_id)
    if row is None or row.resolved_at is not None:
        raise HTTPException(404, "Open alert not found")
    if row.category != "duplicate_registration":
        raise HTTPException(409, "This alert clears itself once the underlying issue is fixed")
    note = (body.note or "").strip()
    alert_log.resolve(
        db, actor, row.category, row.key, f"marked handled: {note}" if note else "marked handled"
    )
    db.commit()


@router.get("/history")
def alert_history(
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[AlertHistoryEntry]:
    """Resolved alerts, newest first, scoped like the panel: everything for
    the admin, the office categories for the office, and for an
    Administrative Institutional Contact the registrations decided at their
    institutions."""
    admin = user.role == UserRole.admin
    office = is_office(user)
    stmt = select(AlertRecord).where(AlertRecord.resolved_at.isnot(None))
    if admin:
        pass
    elif office:
        stmt = stmt.where(AlertRecord.category.in_(alert_log.OFFICE_CATEGORIES))
    else:
        contact_for = admin_contact_institution_ids(db, user)
        if not contact_for:
            raise HTTPException(403, "No alerts to see")
        stmt = stmt.where(
            AlertRecord.category == "pending_registration",
            AlertRecord.institution_id.in_(contact_for),
        )
    rows = (
        db.execute(
            stmt.order_by(AlertRecord.resolved_at.desc(), AlertRecord.id.desc())
            .offset(max(offset, 0))
            .limit(max(1, min(limit, 500)))
        )
        .scalars()
        .all()
    )
    actor_ids = {r.resolved_by_user_id for r in rows if r.resolved_by_user_id is not None}
    names: dict[int, str] = {}
    if actor_ids:
        for u, p in db.execute(
            select(User, Person)
            .outerjoin(Person, Person.id == User.person_id)
            .where(User.id.in_(actor_ids))
        ).all():
            names[u.id] = p.display_name if p else (u.username or u.orcid or f"#{u.id}")
    return [
        AlertHistoryEntry(
            id=r.id,
            category=r.category,
            summary=r.summary,
            person_id=r.person_id,
            institution_id=r.institution_id,
            user_id=r.user_id,
            opened_at=r.created_at,
            resolved_at=r.resolved_at,
            resolved_by=names.get(r.resolved_by_user_id) if r.resolved_by_user_id else None,
            resolution=r.resolution or alert_log.CLEARED,
        )
        for r in rows
    ]
