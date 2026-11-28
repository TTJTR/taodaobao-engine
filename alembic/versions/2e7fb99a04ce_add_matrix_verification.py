"""Add versioned response matrix verification.

Revision ID: 2e7fb99a04ce
Revises: d14f6a7b8c90
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "2e7fb99a04ce"
down_revision = "d14f6a7b8c90"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("response_matrix_items", sa.Column("verification", JSONB(), nullable=True))


def downgrade():
    op.drop_column("response_matrix_items", "verification")
