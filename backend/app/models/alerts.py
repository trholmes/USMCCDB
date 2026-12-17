from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import TimestampedBase


class AlertRecord(TimestampedBase):
    """One alert's life, for the history behind the alerts panel (issue
    #215). The panel's categories are live queries; this ledger records when
    each item was first seen there (`created_at`), when it stopped showing
    (`resolved_at`), who did the thing that made it go away and what that
    was. Rows are written by `app.services.alert_log`: the panel reconciles
    the live set against the open rows on every load, and the endpoints
    whose actions resolve alerts attribute them. Only `duplicate_registration`
    lives here alone — a duplicate submission creates nothing else, so its
    alert stays open until the office marks it handled."""

    __tablename__ = "alert_log"
    __table_args__ = (
        Index(
            "uq_alert_log_open",
            "category",
            "key",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    category: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    # Identifies the item within its category (a person id, "user:role:detail", …).
    key: Mapped[str] = mapped_column(String(300), nullable=False)
    # What the panel showed, kept verbatim: the record it was about may be gone.
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    person_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="SET NULL"), index=True
    )
    institution_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("institutions.id", ondelete="SET NULL")
    )
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    # Latest action that touched the item while the alert was open, for
    # attribution when the panel next finds it gone.
    touched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    touched_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    touched_action: Mapped[str | None] = mapped_column(String(200))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    resolved_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    # "registration approved", "dismissed", "cleared" (gone with no action recorded).
    resolution: Mapped[str | None] = mapped_column(String(200))
