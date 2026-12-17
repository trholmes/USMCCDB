"""Alert history ledger (issue #215).

Records every alerts-panel item from when it was first seen to when it was
resolved, with who resolved it and how, so admins can check what happened
to an alert they were emailed about. Fresh installs get the table from
metadata.create_all, hence the guards.

Revision ID: 0031
Revises: 0030
"""

from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_log (
            id BIGSERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            category VARCHAR(40) NOT NULL,
            key VARCHAR(300) NOT NULL,
            summary TEXT NOT NULL,
            person_id BIGINT REFERENCES people(id) ON DELETE SET NULL,
            institution_id BIGINT REFERENCES institutions(id) ON DELETE SET NULL,
            user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
            touched_at TIMESTAMPTZ,
            touched_by_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
            touched_action VARCHAR(200),
            resolved_at TIMESTAMPTZ,
            resolved_by_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
            resolution VARCHAR(200)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_alert_log_category ON alert_log (category)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_alert_log_person_id ON alert_log (person_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_alert_log_resolved_at ON alert_log (resolved_at)")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_log_open ON alert_log (category, key) "
        "WHERE resolved_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS alert_log")
