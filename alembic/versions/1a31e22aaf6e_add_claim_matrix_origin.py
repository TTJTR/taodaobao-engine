"""Persist immutable matrix provenance with a candidate claim."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "1a31e22aaf6e"
down_revision = "2e7fb99a04ce"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("claim_records", sa.Column("matrix_origin", JSONB(), nullable=True))


def downgrade():
    op.drop_column("claim_records", "matrix_origin")
