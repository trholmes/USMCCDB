from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.models import CollabRole, CollabRoleType, Person, User, WorkingGroup, WorkingGroupMember
from app.models.membership import (
    AREA_CONSTRAINED_ROLES,
    DETAIL_REQUIRED_ROLES,
    PUBLIC_POSITION_ROLES,
    REPRESENTATIVE_AREAS,
)
from app.schemas.membership import (
    CollabRoleCreate,
    CollabRoleOut,
    CollabRoleUpdate,
    PersonSummary,
    WGMemberAdd,
    WGMemberOut,
    WorkingGroupCreate,
    WorkingGroupOut,
    WorkingGroupUpdate,
)
from app.services import alert_log, notifications, website
from app.security import (
    can_manage_working_groups,
    get_current_user,
    is_wg_coordinator_of,
    is_office,
    require_admin,
    require_leadership,
)

router = APIRouter(tags=["membership"])


def _wg_out(db: Session, wg: WorkingGroup) -> WorkingGroupOut:
    count = db.execute(
        select(func.count()).select_from(WorkingGroupMember).where(
            WorkingGroupMember.working_group_id == wg.id
        )
    ).scalar_one()
    out = WorkingGroupOut.model_validate(wg)
    out.member_count = count
    return out


@router.get("/working-groups")
def list_wgs(
    db: Session = Depends(get_db), _user: User = Depends(get_current_user)
) -> list[WorkingGroupOut]:
    wgs = db.execute(select(WorkingGroup).order_by(WorkingGroup.name)).scalars().all()
    return [_wg_out(db, wg) for wg in wgs]


@router.post("/working-groups", dependencies=[Depends(require_leadership)], status_code=201)
def create_wg(body: WorkingGroupCreate, db: Session = Depends(get_db)) -> WorkingGroupOut:
    if db.execute(
        select(WorkingGroup).where(WorkingGroup.slug == body.slug)
    ).scalar_one_or_none():
        raise HTTPException(409, "slug already in use")
    wg = WorkingGroup(**body.model_dump())
    db.add(wg)
    db.commit()
    db.refresh(wg)
    return _wg_out(db, wg)


@router.patch("/working-groups/{wg_id}", dependencies=[Depends(require_leadership)])
def update_wg(wg_id: int, body: WorkingGroupUpdate, db: Session = Depends(get_db)) -> WorkingGroupOut:
    wg = db.get(WorkingGroup, wg_id)
    if wg is None:
        raise HTTPException(404, "Working group not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(wg, field, value)
    db.commit()
    db.refresh(wg)
    return _wg_out(db, wg)


@router.delete("/working-groups/{wg_id}", dependencies=[Depends(require_admin)], status_code=204)
def delete_wg(wg_id: int, db: Session = Depends(get_db)) -> None:
    """Remove a working group entirely. Memberships and coordinator roles go with
    it (FK cascade); talks and publications tagged with it keep the row but
    lose the tag (SET NULL)."""
    wg = db.get(WorkingGroup, wg_id)
    if wg is None:
        raise HTTPException(404, "Working group not found")
    db.delete(wg)
    db.commit()


@router.get("/working-groups/{wg_id}/members")
def list_wg_members(
    wg_id: int, db: Session = Depends(get_db), _user: User = Depends(get_current_user)
) -> list[WGMemberOut]:
    wg = db.get(WorkingGroup, wg_id)
    if wg is None:
        raise HTTPException(404, "Working group not found")
    people = (
        db.execute(
            select(Person)
            .join(WorkingGroupMember, WorkingGroupMember.person_id == Person.id)
            .where(WorkingGroupMember.working_group_id == wg_id)
            .order_by(Person.family_name)
        )
        .scalars()
        .all()
    )
    today = date.today()
    # Active coordinator terms; keep each person's latest end date (an open
    # term, end_date None, wins over any dated one).
    coordinator_until: dict[int, date | None] = {}
    for person_id, end_date in db.execute(
        select(CollabRole.person_id, CollabRole.end_date).where(
            CollabRole.working_group_id == wg_id,
            CollabRole.role == CollabRoleType.wg_coordinator,
            CollabRole.start_date <= today,
            (CollabRole.end_date.is_(None)) | (CollabRole.end_date >= today),
        )
    ).all():
        prev = coordinator_until.get(person_id, today)
        if person_id not in coordinator_until or (
            prev is not None and (end_date is None or end_date > prev)
        ):
            coordinator_until[person_id] = end_date
    out = []
    for p in people:
        m = WGMemberOut.model_validate(p)
        m.is_coordinator = p.id in coordinator_until
        m.coordinator_until = coordinator_until.get(p.id)
        out.append(m)
    return out


@router.post("/working-groups/{wg_id}/members", status_code=201)
def add_wg_member(
    wg_id: int,
    body: WGMemberAdd,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PersonSummary:
    wg = db.get(WorkingGroup, wg_id)
    if wg is None:
        raise HTTPException(404, "Working group not found")
    person = db.get(Person, body.person_id)
    if person is None:
        raise HTTPException(404, "Person not found")
    # Members may join a WG themselves; adding others needs coordinator /
    # leadership / office.
    if body.person_id != user.person_id and not (
        can_manage_working_groups(user) or is_wg_coordinator_of(db, user, wg_id)
    ):
        raise HTTPException(403, "Only coordinators or the office can add other people")
    exists = db.execute(
        select(WorkingGroupMember).where(
            WorkingGroupMember.working_group_id == wg_id,
            WorkingGroupMember.person_id == body.person_id,
        )
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(409, "Already a member of this working group")
    db.add(WorkingGroupMember(working_group_id=wg_id, person_id=body.person_id))
    db.commit()
    return PersonSummary.model_validate(person)


@router.delete("/working-groups/{wg_id}/members/{person_id}", status_code=204)
def remove_wg_member(
    wg_id: int,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    if person_id != user.person_id and not (
        can_manage_working_groups(user) or is_wg_coordinator_of(db, user, wg_id)
    ):
        raise HTTPException(403, "Only coordinators or the office can remove other people")
    membership = db.execute(
        select(WorkingGroupMember).where(
            WorkingGroupMember.working_group_id == wg_id,
            WorkingGroupMember.person_id == person_id,
        )
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(404, "Not a member of this working group")
    db.delete(membership)
    db.commit()


# --- Collaboration roles (office; leadership for coordinators) ----------------


def _require_collab_role_editor(user: User, role: CollabRoleType) -> None:
    """Office manages every position. Leadership accounts (representatives
    and deputies, issue #167) may name and end working-group coordinators —
    part of setting up a working group — but not other positions: coordinators
    grant no access beyond the group, whereas e.g. an administrative contact
    can edit members and approve registrations."""
    if is_office(user):
        return
    if can_manage_working_groups(user) and role == CollabRoleType.wg_coordinator:
        return
    raise HTTPException(403, "Insufficient permissions")


def _is_current(role: CollabRole, today: date) -> bool:
    return role.start_date <= today and (role.end_date is None or role.end_date >= today)


def _poke_website_if_shown(background: BackgroundTasks, role: CollabRole, shown: bool) -> None:
    """The public leadership feed (issue #204) changed only if the position
    is one the org chart shows and is — or just was — current; anything
    else (administrative contacts, long-ended terms) rebuilds nothing."""
    if role.role in PUBLIC_POSITION_ROLES and shown:
        website.queue(background)


@router.get("/collab-roles")
def list_collab_roles(
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
    person_id: int | None = None,
    institution_id: int | None = None,
    role: CollabRoleType | None = None,
) -> list[CollabRoleOut]:
    stmt = (
        select(CollabRole)
        .options(
            selectinload(CollabRole.person),
            selectinload(CollabRole.working_group),
            selectinload(CollabRole.institution),
        )
        .order_by(CollabRole.start_date.desc(), CollabRole.id.desc())
    )
    if person_id is not None:
        stmt = stmt.where(CollabRole.person_id == person_id)
    if institution_id is not None:
        stmt = stmt.where(CollabRole.institution_id == institution_id)
    if role is not None:
        stmt = stmt.where(CollabRole.role == role)
    roles = db.execute(stmt).scalars().all()
    return [CollabRoleOut.model_validate(r) for r in roles]


def _normalize_area(role: CollabRoleType, detail: str | None) -> str | None:
    """Representatives and deputies stand for one of the fixed Leadership
    Council areas (issue #159): accept any capitalization of a known area
    and reject anything else. Other roles keep their free-text detail."""
    if role not in AREA_CONSTRAINED_ROLES or detail is None:
        return detail
    canonical = {a.lower(): a for a in REPRESENTATIVE_AREAS}
    area = canonical.get(detail.strip().lower())
    if area is None:
        raise HTTPException(
            422,
            f"{role.value} area must be one of: {', '.join(REPRESENTATIVE_AREAS)}",
        )
    return area


@router.post("/collab-roles", status_code=201)
def create_collab_role(
    body: CollabRoleCreate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CollabRoleOut:
    _require_collab_role_editor(user, body.role)
    person = db.get(Person, body.person_id)
    if person is None:
        raise HTTPException(404, "Person not found")
    if body.role.value == "wg_coordinator" and body.working_group_id is None:
        raise HTTPException(422, "wg_coordinator role requires working_group_id")
    if body.role.value in ("ib_rep", "admin_contact") and body.institution_id is None:
        raise HTTPException(422, f"{body.role.value} role requires institution_id")
    if body.role in DETAIL_REQUIRED_ROLES and body.detail is None:
        raise HTTPException(422, f"{body.role.value} role requires detail")
    data = body.model_dump()
    data["detail"] = _normalize_area(body.role, body.detail)
    role = CollabRole(**data)
    db.add(role)
    if role.role == CollabRoleType.wg_coordinator:
        wg = db.get(WorkingGroup, role.working_group_id)
        if wg is None:
            raise HTTPException(404, "Working group not found")
        if role.end_date is None or role.end_date >= date.today():
            # A coordinator belongs to their group: add the membership row if
            # the person isn't in it yet (they stay a plain member when the
            # term ends). Recording an already-ended term adds nothing.
            member = db.execute(
                select(WorkingGroupMember).where(
                    WorkingGroupMember.working_group_id == wg.id,
                    WorkingGroupMember.person_id == person.id,
                )
            ).scalar_one_or_none()
            if member is None:
                db.add(WorkingGroupMember(working_group_id=wg.id, person_id=person.id))
            notifications.queue(
                background, notifications.wg_coordinator_changed(db, person, wg, "added", user)
            )
    alert_log.touch(db, user, f"position added: {role.title}", person_id=person.id,
                    institution_id=role.institution_id)
    db.commit()
    db.refresh(role)
    _poke_website_if_shown(background, role, _is_current(role, date.today()))
    return CollabRoleOut.model_validate(role)


@router.patch("/collab-roles/{role_id}")
def update_collab_role(
    role_id: int,
    body: CollabRoleUpdate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CollabRoleOut:
    role = db.get(CollabRole, role_id)
    if role is None:
        raise HTTPException(404, "Role not found")
    _require_collab_role_editor(user, role.role)
    updates = body.model_dump(exclude_unset=True)
    if (
        role.role in DETAIL_REQUIRED_ROLES
        and updates.get("detail", role.detail) is None
    ):
        raise HTTPException(422, f"{role.role.value} role requires detail")
    if "detail" in updates:
        updates["detail"] = _normalize_area(role.role, updates["detail"])
    today = date.today()
    was_open = role.end_date is None or role.end_date >= today
    was_shown = _is_current(role, today)
    for field, value in updates.items():
        setattr(role, field, value)
    # Closing a coordinator's term (end date set to today or earlier) tells the
    # leadership and the person, like a removal (issue #166).
    now_open = role.end_date is None or role.end_date >= today
    if role.role == CollabRoleType.wg_coordinator and was_open and not now_open:
        notifications.queue(
            background,
            notifications.wg_coordinator_changed(
                db, role.person, role.working_group, "term ended", user
            ),
        )
    alert_log.touch(db, user, f"position edited: {role.title}", person_id=role.person_id,
                    institution_id=role.institution_id)
    db.commit()
    db.refresh(role)
    _poke_website_if_shown(background, role, was_shown or _is_current(role, today))
    return CollabRoleOut.model_validate(role)


@router.delete("/collab-roles/{role_id}", status_code=204)
def delete_collab_role(
    role_id: int,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    role = db.get(CollabRole, role_id)
    if role is None:
        raise HTTPException(404, "Role not found")
    _require_collab_role_editor(user, role.role)
    if role.role == CollabRoleType.wg_coordinator and (
        role.end_date is None or role.end_date >= date.today()
    ):
        notifications.queue(
            background,
            notifications.wg_coordinator_changed(db, role.person, role.working_group, "removed", user),
        )
    shown = _is_current(role, date.today())
    alert_log.touch(db, user, f"position deleted: {role.title}", person_id=role.person_id,
                    institution_id=role.institution_id)
    db.delete(role)
    db.commit()
    _poke_website_if_shown(background, role, shown)
