"""Live progress of a running job: the question being asked and the ones already answered.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("jobs", sa.Column("live", JSONB, nullable=True))


def downgrade():
    op.drop_column("jobs", "live")
