from datetime import datetime

from pydantic import BaseModel


class PersonAlert(BaseModel):
    person_id: int
    name: str
    email: str | None = None
    # Human-readable context ("status is alumni", the institution, …).
    detail: str | None = None
    # Pending registrations: the institution the detail names.
    institution_id: int | None = None


class AffiliationChangeAlert(BaseModel):
    """A primary-institution move a member made themselves, waiting for the
    office to confirm it (needs_review on the new affiliation)."""

    affiliation_id: int
    person_id: int
    name: str
    email: str | None = None
    # "moved from X to Y, effective 2026-10-20"
    detail: str


class InstitutionAlert(BaseModel):
    institution_id: int
    name: str
    current_members: int


class AdminContactAwayAlert(BaseModel):
    """An active Administrative Institutional Contact whose current primary
    affiliation is no longer at the institution they are the contact of —
    the role needs re-assignment (end it; the missing-contact alert then
    prompts for a replacement)."""

    person_id: int
    name: str
    email: str | None = None
    institution_id: int
    institution: str
    # Where they are instead: "now at X" or "no current affiliation".
    detail: str


class AccountAlert(BaseModel):
    user_id: int
    login: str


class RoleSuggestionAlert(BaseModel):
    """An account whose role disagrees with the leadership positions its
    person currently holds (issue #167). Nothing is applied automatically —
    the admin decides."""

    user_id: int
    login: str
    person_id: int
    name: str
    current_role: str
    suggested_role: str
    # The positions behind the suggestion ("Accelerator Representative"), or
    # why a demotion is suggested ("Chair ended 2026-06-30").
    detail: str


class RoleSuggestionDismiss(BaseModel):
    """Reject one suggestion as currently shown; it comes back if the
    person's positions (and so the detail) change."""

    user_id: int
    suggested_role: str
    detail: str


class DuplicateRegistrationAlert(BaseModel):
    """A public registration that matched an existing record, so nothing
    was created (issue #215): the office was emailed and follows up by hand,
    then marks the alert handled. Kept in the alert ledger, not computed."""

    alert_id: int
    # The existing record the submission matched (null once deleted).
    person_id: int | None
    summary: str
    submitted_at: datetime


class AlertResolve(BaseModel):
    """Close a ledger-only alert by hand, with an optional note on what was done."""

    note: str | None = None


class AlertHistoryEntry(BaseModel):
    """One resolved alert from the ledger (issue #215): what the panel showed,
    when it appeared and went, and who did what to make it go — or "cleared"
    when it vanished with no recorded action (the condition stopped holding,
    e.g. after an import)."""

    id: int
    category: str
    summary: str
    person_id: int | None
    institution_id: int | None
    user_id: int | None
    opened_at: datetime
    resolved_at: datetime
    resolved_by: str | None
    resolution: str


class AdminAlerts(BaseModel):
    """Everything the alerts panel nags about, scoped to what the caller can
    act on; `total` feeds the badge in the navigation."""

    # What the caller sees: "admin" (everything), "office" (membership and
    # institutions), "admin_contact" (pending registrations at the
    # institutions they are the administrative contact of), or "none".
    scope: str
    pending_registrations: list[PersonAlert]
    duplicate_registrations: list[DuplicateRegistrationAlert]
    unreviewed_institutions: list[InstitutionAlert]
    institutions_missing_admin_contact: list[InstitutionAlert]
    admin_contacts_away: list[AdminContactAwayAlert]
    # Leftover stubs from ORCID sign-ins that never submitted the form
    # (admin): discard, or link the sign-in to the member's real record.
    incomplete_orcid_registrations: list[PersonAlert]
    unlinked_accounts: list[AccountAlert]
    role_suggestions: list[RoleSuggestionAlert]
    active_without_affiliation: list[PersonAlert]
    ineligible_voting_members: list[PersonAlert]
    open_author_periods_not_active: list[PersonAlert]
    affiliation_changes_to_review: list[AffiliationChangeAlert]
    migrations_pending: bool
    total: int
