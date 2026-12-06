"""Drop people.department.

The department was never shown anywhere a member or the office would see it
once the profile form stopped asking for it; the position (career stage,
with free text behind "other") is the only position information kept.
Fresh installs never had the column after this change, hence the guard.

Revision ID: 0030
Revises: 0029
"""

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE people DROP COLUMN IF EXISTS department")


def downgrade() -> None:
    op.execute("ALTER TABLE people ADD COLUMN IF NOT EXISTS department VARCHAR(200)")
