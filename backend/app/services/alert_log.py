"""The alert history ledger behind the alerts panel (issue #215).

The panel's categories are computed live, so an alert simply vanishes once
the underlying problem is fixed — and someone who was emailed about it has
no way to tell whether a colleague handled it or the system never raised it.
This module keeps a row per alert (`AlertRecord`):

- `reconcile` runs on every panel load for the office/admin: items not yet
  on file are opened; open rows the live queries no longer produce are
  closed. A closed row is attributed to the last action that `touch`ed the
  item while it was open, else marked "cleared".
- `touch` is called by the endpoints that change a person, institution or
  account, naming the action — cheap, and only meaningful for open rows.
- `resolve` closes a specific alert on the spot, for actions that are the
  alert's purpose (approving a registration, confirming a move, dismissing
  a suggestion); with a summary it also records alerts nobody ever loaded
  the panel for.
- `raise_alert` opens a row for the one category that has no live query:
  a duplicate registration, which creates nothing else to key off.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import AlertRecord, User
from app.security import actor_id

# Live categories (AdminAlerts field name → ledger category) and who sees
# them: everything for the admin, the rest for the office.
ADMIN_ONLY = frozenset(
    {"incomplete_orcid_registration", "unlinked_account", "role_suggestion"}
)
OFFICE_CATEGORIES = frozenset(
    {
        "pending_registration",
        "duplicate_registration",
        "unreviewed_institution",
        "institution_missing_admin_contact",
        "admin_contact_away",
        "active_without_affiliation",
        "ineligible_voting_member",
        "open_author_period_not_active",
        "affiliation_change_to_review",
    }
)
ALL_CATEGORIES = ADMIN_ONLY | OFFICE_CATEGORIES
# What `reconcile` may close: duplicate registrations live only in the
# ledger and are closed by hand, never by a panel load.
LIVE_OFFICE_CATEGORIES = OFFICE_CATEGORIES - {"duplicate_registration"}
LIVE_CATEGORIES = ALL_CATEGORIES - {"duplicate_registration"}
# Resolution recorded when the panel finds an alert gone with no action on file.
CLEARED = "cleared"


@dataclass(frozen=True)
class Item:
    """One live alert as the panel shows it, with the ids it is about."""

    category: str
    key: str
    summary: str
    person_id: int | None = None
    institution_id: int | None = None
    user_id: int | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _open_rows(db: Session, categories: set[str] | frozenset[str]) -> list[AlertRecord]:
    return (
        db.execute(
            select(AlertRecord).where(
                AlertRecord.resolved_at.is_(None), AlertRecord.category.in_(categories)
            )
        )
        .scalars()
        .all()
    )


def _close(row: AlertRecord, *, at: datetime, by: int | None, resolution: str) -> None:
    row.resolved_at = at
    row.resolved_by_user_id = by
    row.resolution = resolution


def reconcile(db: Session, items: list[Item], categories: frozenset[str]) -> None:
    """Bring the ledger in line with the live alerts in `categories` (only
    those: a filtered view must not close what it did not look at). Commits."""
    live = {(i.category, i.key): i for i in items if i.category in categories}
    changed = False
    for row in _open_rows(db, categories):
        if (row.category, row.key) in live:
            del live[(row.category, row.key)]
            continue
        if row.touched_at is not None:
            _close(row, at=row.touched_at, by=row.touched_by_user_id,
                   resolution=row.touched_action or CLEARED)
        else:
            _close(row, at=_now(), by=None, resolution=CLEARED)
        changed = True
    for item in live.values():
        db.add(AlertRecord(**item.__dict__))
        changed = True
    if changed:
        db.commit()


def touch(
    db: Session,
    actor: User,
    action: str,
    *,
    person_id: int | None = None,
    institution_id: int | None = None,
    user_id: int | None = None,
) -> None:
    """Note that `actor` did `action` to the given record(s): every open alert
    about them is attributed to it if the panel next finds the alert gone.
    Flushes nothing; the caller's commit carries it."""
    if person_id is None and institution_id is None and user_id is None:
        return
    stmt = select(AlertRecord).where(AlertRecord.resolved_at.is_(None))
    conds = []
    if person_id is not None:
        conds.append(AlertRecord.person_id == person_id)
    if institution_id is not None:
        conds.append(AlertRecord.institution_id == institution_id)
    if user_id is not None:
        conds.append(AlertRecord.user_id == user_id)
    for row in db.execute(stmt.where(or_(*conds))).scalars():
        row.touched_at = _now()
        row.touched_by_user_id = actor_id(actor)
        row.touched_action = action[:200]


def resolve(
    db: Session,
    actor: User | None,
    category: str,
    key: str,
    resolution: str,
    *,
    summary: str | None = None,
    person_id: int | None = None,
    institution_id: int | None = None,
    user_id: int | None = None,
) -> None:
    """Close the open alert (category, key) as resolved by `actor` now. When
    there is none and a summary is given, record the alert as raised and
    resolved at once — the action happened before anyone loaded the panel.
    Flushes nothing; the caller's commit carries it."""
    by = actor_id(actor) if actor is not None else None
    row = db.execute(
        select(AlertRecord).where(
            AlertRecord.resolved_at.is_(None),
            AlertRecord.category == category,
            AlertRecord.key == key,
        )
    ).scalar_one_or_none()
    now = _now()
    if row is not None:
        _close(row, at=now, by=by, resolution=resolution[:200])
    elif summary is not None:
        row = AlertRecord(
            category=category,
            key=key,
            summary=summary,
            person_id=person_id,
            institution_id=institution_id,
            user_id=user_id,
        )
        _close(row, at=now, by=by, resolution=resolution[:200])
        db.add(row)


def raise_alert(db: Session, item: Item) -> AlertRecord:
    """Open an alert that no live query produces (duplicate registrations).
    A second raise while it is open returns the existing row. Flushes
    nothing; the caller's commit carries it."""
    row = db.execute(
        select(AlertRecord).where(
            AlertRecord.resolved_at.is_(None),
            AlertRecord.category == item.category,
            AlertRecord.key == item.key,
        )
    ).scalar_one_or_none()
    if row is None:
        row = AlertRecord(**item.__dict__)
        db.add(row)
    return row
