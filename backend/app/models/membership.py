import enum
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import TimestampedBase


class CareerStage(str, enum.Enum):
    faculty = "faculty"
    staff = "staff"
    postdoc = "postdoc"
    grad = "grad"
    undergrad = "undergrad"
    engineer = "engineer"
    other = "other"


# Standard research areas — the options from the membership registration
# form's "Area(s) of Expertise" question, plus a catch-all.
# people.research_areas holds a comma-separated subset of these (normalized
# and validated in the schemas). A plain tuple rather than a DB enum so the
# multi-valued field fits one text column.
RESEARCH_AREAS = (
    "Experimental Particle Physics",
    "Theoretical Particle Physics",
    "Accelerator Physics",
    "Other",
)


class MemberStatus(str, enum.Enum):
    pending = "pending"
    active = "active"
    inactive = "inactive"
    alumni = "alumni"
    rejected = "rejected"


class CollabRoleType(str, enum.Enum):
    # Elected Leadership Council (see the organigram at muoncollider.us/contact)
    chair = "chair"
    vice_chair = "vice_chair"
    representative = "representative"  # detail: Accelerator / Experimental / Theory
    deputy_representative = "deputy_representative"
    coordinator = "coordinator"  # detail: Communications / Outreach / Inreach / …
    deputy_coordinator = "deputy_coordinator"
    # Focus-area leads under the representatives (detail: Design / Target / RF / …)
    area_lead = "area_lead"
    # Appointed / committee / scoped roles
    lsg_member = "lsg_member"  # Leadership Strategy Group
    ib_rep = "ib_rep"
    # Administrative Institutional Contact (charter): keeps the institutional
    # info of the members at their institution up to date and can verify they
    # are authorized to engage in USMCC work. Not a scientific leadership role.
    admin_contact = "admin_contact"
    wg_coordinator = "wg_coordinator"  # working group coordinator
    speakers_comm = "speakers_comm"
    pub_chair = "pub_chair"
    secretary = "secretary"
    other = "other"  # anything not covered — detail carries the full title


# Positions on the public org chart (GET /people/public/leadership, issue
# #204): every leadership position except the Administrative Institutional
# Contact, an institutional bookkeeping role rather than a collaboration
# office.
PUBLIC_POSITION_ROLES = tuple(r for r in CollabRoleType if r != CollabRoleType.admin_contact)

# Roles whose title is only meaningful with a qualifier ("Accelerator"
# Representative, "Outreach" Coordinator, …) — collab_roles.detail is
# required for these. Mirrored in frontend/src/constants.ts.
DETAIL_REQUIRED_ROLES = (
    CollabRoleType.representative,
    CollabRoleType.deputy_representative,
    CollabRoleType.coordinator,
    CollabRoleType.deputy_coordinator,
    CollabRoleType.area_lead,
    CollabRoleType.other,
)

# The Leadership Council areas a representative (or deputy) stands for
# (issue #159). collab_roles.detail for these two roles must be one of these,
# case-normalized on the way in; the other detail roles stay free text.
# Mirrored in frontend/src/constants.ts.
REPRESENTATIVE_AREAS = ("Accelerator", "Experimental", "Theory", "Communications")
AREA_CONSTRAINED_ROLES = (
    CollabRoleType.representative,
    CollabRoleType.deputy_representative,
)


class Person(TimestampedBase):
    __tablename__ = "people"
    __table_args__ = (
        Index("ix_people_name", "family_name", "given_name"),
        Index("ix_people_status", "status"),
        CheckConstraint(
            "usmcc_percent IS NULL OR (usmcc_percent BETWEEN 0 AND 100)",
            name="usmcc_percent_range",
        ),
    )

    given_name: Mapped[str] = mapped_column(String(120), nullable=False)
    middle_name: Mapped[str | None] = mapped_column(String(120))
    family_name: Mapped[str] = mapped_column(String(120), nullable=False)
    preferred_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    orcid: Mapped[str | None] = mapped_column(String(19), unique=True)
    career_stage: Mapped[CareerStage] = mapped_column(
        Enum(CareerStage, name="career_stage"), default=CareerStage.other, nullable=False
    )
    # The position in the member's own words when career_stage is `other`
    # ("Scientist Emeritus"); null for every other stage (the API clears it).
    # Shown wherever the career stage is, including the public People page.
    professional_title: Mapped[str | None] = mapped_column(String(200))
    # Percent of research time devoted to the USMCC (0–100); charter
    # institutional info kept up to date by the member and their
    # institution's Administrative Institutional Contact.
    usmcc_percent: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[MemberStatus] = mapped_column(
        Enum(MemberStatus, name="member_status"), default=MemberStatus.pending, nullable=False
    )
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Voting member per the USMCC charter (PhD-holding physicist at a US
    # institution, actively contributing).
    is_voting: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # A student registrant confirmed that their advisor approved them
    # joining the USMCC (required on the registration form for grad and
    # undergrad students; recorded for the office, not re-checked later).
    advisor_approved: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Permission to list the member's name and photo on the public
    # muoncollider.us/people page — and to name them as the speaker on the
    # database's public talks page (issue #175). Asked at registration (the form defaults
    # to listed; the API default stays False so an omitted answer never
    # publishes anyone), self-editable.
    public_listing_consent: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    # Comma-separated subset of RESEARCH_AREAS (accelerator/experiment/…).
    research_areas: Mapped[str | None] = mapped_column(Text)
    # Free-form comma-separated topics the member is focused on.
    expertise: Mapped[str | None] = mapped_column(Text)
    # Personal funding acknowledgement (issue #127): one or more grant
    # numbers (comma-separated) seed a default text the member can then edit
    # freely; the text is appended to the suggested acknowledgment of
    # publications they are attached to.
    grant_number: Mapped[str | None] = mapped_column(String(500))
    acknowledgement_text: Mapped[str | None] = mapped_column(Text)
    # Filename (relative to the photos volume) of the member's photo.
    photo_file: Mapped[str | None] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)

    user = relationship("User", back_populates="person", uselist=False)
    affiliations = relationship(
        "Affiliation", back_populates="person", cascade="all, delete-orphan",
        order_by="Affiliation.start_date",
    )
    author_periods = relationship(
        "AuthorPeriod", back_populates="person", cascade="all, delete-orphan",
        order_by="AuthorPeriod.start_date",
    )
    collab_roles = relationship(
        "CollabRole", back_populates="person", cascade="all, delete-orphan"
    )
    wg_memberships = relationship(
        "WorkingGroupMember", back_populates="person", cascade="all, delete-orphan"
    )

    @property
    def display_name(self) -> str:
        # preferred_name substitutes for the given name only ("Tova" for
        # "Tova R.") — the family name always stays. Same rule as the
        # directory and leadership listings in the frontend.
        return f"{self.preferred_name or self.given_name} {self.family_name}"


class Institution(TimestampedBase):
    __tablename__ = "institutions"

    name: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    short_name: Mapped[str | None] = mapped_column(String(80), unique=True)
    # ROR id (https://ror.org) — stable external identifier, bare form
    # (e.g. "05gvnxz63"); normalized/validated in the schema layer.
    ror_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    country: Mapped[str | None] = mapped_column(String(80), default="USA")
    # US-based institution — only people whose current primary affiliation is
    # at a US institution are eligible for voting membership.
    is_us: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    latex_address: Mapped[str | None] = mapped_column(Text)  # as printed on author lists
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # WGS84 coordinates for the institutions map (issue #112); typically
    # filled from the ROR record.
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)

    affiliations = relationship("Affiliation", back_populates="institution")


class Affiliation(TimestampedBase):
    __tablename__ = "affiliations"
    __table_args__ = (
        # At most one open (end_date IS NULL) primary affiliation per person.
        Index(
            "uq_one_open_primary_affiliation",
            "person_id",
            unique=True,
            postgresql_where=text("is_primary AND end_date IS NULL"),
        ),
    )

    person_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    institution_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Career stage held while at this institution (last known, for the open
    # affiliation); nullable for rows predating this field or unknown history.
    career_stage: Mapped[CareerStage | None] = mapped_column(
        Enum(CareerStage, name="career_stage")
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    # Set when a member moved institutions themselves; the office (told by
    # email) confirms the change from the Alerts page, which clears it.
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    person = relationship("Person", back_populates="affiliations")
    institution = relationship("Institution", back_populates="affiliations")


class WorkingGroup(TimestampedBase):
    __tablename__ = "working_groups"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Leadership Council areas the group falls under: a comma-separated subset
    # of REPRESENTATIVE_AREAS (normalized and validated in the schemas), NULL
    # for none — same single-text-column pattern as people.research_areas.
    areas: Mapped[str | None] = mapped_column(Text)

    members = relationship(
        "WorkingGroupMember", back_populates="working_group", cascade="all, delete-orphan"
    )


class WorkingGroupMember(TimestampedBase):
    __tablename__ = "working_group_members"
    __table_args__ = (UniqueConstraint("working_group_id", "person_id", name="uq_wg_person"),)

    working_group_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("working_groups.id", ondelete="CASCADE"), nullable=False
    )
    person_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    working_group = relationship("WorkingGroup", back_populates="members")
    person = relationship("Person", back_populates="wg_memberships")


class CollabRole(TimestampedBase):
    __tablename__ = "collab_roles"
    __table_args__ = (
        CheckConstraint(
            "(role != 'wg_coordinator') OR (working_group_id IS NOT NULL)",
            name="wg_coordinator_requires_wg",
        ),
        CheckConstraint(
            "(role != 'ib_rep') OR (institution_id IS NOT NULL)",
            name="ib_rep_requires_institution",
        ),
        CheckConstraint(
            "(role::text != 'admin_contact') OR (institution_id IS NOT NULL)",
            name="admin_contact_requires_institution",
        ),
        CheckConstraint(
            "(role::text NOT IN ('representative', 'deputy_representative', "
            "'coordinator', 'deputy_coordinator', 'area_lead', 'other')) "
            "OR (detail IS NOT NULL)",
            name="detail_required_roles",
        ),
    )

    person_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[CollabRoleType] = mapped_column(
        Enum(CollabRoleType, name="collab_role"), nullable=False
    )
    # Qualifier for generic role types: the representative/coordinator area
    # ("Accelerator", "Outreach"), the focus area for leads ("Target", "RF"),
    # or the full title for `other`.
    detail: Mapped[str | None] = mapped_column(String(200))
    working_group_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("working_groups.id", ondelete="CASCADE")
    )
    institution_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("institutions.id", ondelete="CASCADE")
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)

    person = relationship("Person", back_populates="collab_roles")
    working_group = relationship("WorkingGroup")
    institution = relationship("Institution")

    @property
    def title(self) -> str:
        """Printed title of the position ("Accelerator Representative",
        "Deputy Outreach Coordinator", "Target Lead"); mirrors
        collabRoleLabel in frontend/src/constants.ts."""
        return position_title(self.role, self.detail)


# Printed titles of the positions whose qualifier lands in the title, and of
# the fixed ones. Mirrors COLLAB_ROLES in frontend/src/constants.ts.
POSITION_TEMPLATES = {
    CollabRoleType.representative: "{detail} Representative",
    CollabRoleType.deputy_representative: "Deputy {detail} Representative",
    CollabRoleType.coordinator: "{detail} Coordinator",
    CollabRoleType.deputy_coordinator: "Deputy {detail} Coordinator",
    CollabRoleType.area_lead: "{detail} Lead",
    CollabRoleType.other: "{detail}",
}
POSITION_LABELS = {
    CollabRoleType.chair: "Chair",
    CollabRoleType.vice_chair: "Vice Chair",
    CollabRoleType.lsg_member: "Leadership Strategy Group",
    CollabRoleType.ib_rep: "Institutional Board Representative",
    CollabRoleType.admin_contact: "Administrative Institutional Contact",
    CollabRoleType.wg_coordinator: "Working Group Coordinator",
    CollabRoleType.speakers_comm: "Speakers Committee",
    CollabRoleType.pub_chair: "Publications Committee Chair",
    CollabRoleType.secretary: "Secretary",
}


def position_title(role: CollabRoleType, detail: str | None) -> str:
    template = POSITION_TEMPLATES.get(role)
    if template and detail:
        return template.format(detail=detail)
    return POSITION_LABELS.get(role, detail or role.value)


class MembershipEvent(TimestampedBase):
    """Append-only audit of membership status transitions."""

    __tablename__ = "membership_events"

    person_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    # Date the transition takes effect (as entered by the member/office);
    # may be back- or future-dated relative to created_at.
    effective_date: Mapped[date | None] = mapped_column(Date)
    actor_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    note: Mapped[str | None] = mapped_column(Text)


class AuthorPeriod(TimestampedBase):
    """Authorship eligibility period — distinct from membership status."""

    __tablename__ = "author_periods"
    __table_args__ = (
        # Forbid overlapping eligibility periods per person (btree_gist ext).
        ExcludeConstraint(
            (text("person_id"), "="),
            (text("daterange(start_date, end_date, '[]')"), "&&"),
            using="gist",
            name="no_overlapping_author_periods",
        ),
    )

    person_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    signing_name: Mapped[str | None] = mapped_column(String(200))  # override for author lists

    person = relationship("Person", back_populates="author_periods")
