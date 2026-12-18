"""add structured pipeline job request payload

Revision ID: 7c3a92e1b540
Revises: e17ac04b6d92
Create Date: 2026-12-18
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "7c3a92e1b540"
down_revision: Union[str, Sequence[str], None] = "e17ac04b6d92"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    with op.batch_alter_table("pipeline_jobs") as batch_op:
        batch_op.add_column(sa.Column("request_payload", json_type, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pipeline_jobs") as batch_op:
        batch_op.drop_column("request_payload")
